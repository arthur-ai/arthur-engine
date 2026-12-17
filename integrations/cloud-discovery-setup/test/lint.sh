#!/usr/bin/env bash
# Lints the setup scripts, the CloudFormation template and the Terraform module, and runs the
# module's tests. Needs uv and, for Terraform, either terraform (1.7 or newer) or docker.
set -euo pipefail
cd "$(dirname "$0")/.."

echo "== shellcheck"
uvx --from shellcheck-py==0.12.0.1 shellcheck --shell=bash gcp/*.sh aws/*.sh test/*.sh

echo "== cfn-lint"
uvx cfn-lint==1.58.0 aws/*.cfn.yaml

echo "== terraform"
# The module reads ../roles.txt, so gcp/ is copied whole.
tf_dir=$(mktemp -d)
trap 'rm -rf "$tf_dir"' EXIT
cp -R gcp "$tf_dir/"
if command -v terraform >/dev/null 2>&1; then
  tf() { terraform -chdir="$tf_dir/gcp/terraform" "$@"; }
else
  tf() { docker run --rm -u "$(id -u):$(id -g)" -e HOME=/tmp -v "$tf_dir/gcp:/m" -w /m/terraform hashicorp/terraform:1.9 "$@"; }
fi
tf fmt -recursive -check -diff
tf init -backend=false -input=false >/dev/null
tf validate
tf test
# THE GRANTS MATCH WHAT THE CONNECTORS CALL, SERVICE BY SERVICE. The ML Engine's standalone doc
# lists each connector's actions and roles beside its code, so a connector that starts calling
# something new, or stops, fails here until the template, roles.txt and the script follow. Each
# service is compared on its own: one service's policy holding an action does not cover another
# that can be deployed without it.
echo "== parity with ml-engine/docs/standalone-discovery.md"
python3 - <<'PY'
import re, subprocess, sys
doc = open("../../ml-engine/docs/standalone-discovery.md").read()
def section(name):
    return re.search(rf"^#### `{name}`.*?(?=^#### )", doc, re.M | re.S).group(0)
fails = []

# AWS. organizations:ListAccounts and sts:AssumeRole are the source credential's own (EC2's
# accounts mode), not this role's. CloudTrail is its own policy, granted with Bedrock or
# Containers, so it counts toward each.
tpl = open("aws/arthur-discovery.cfn.yaml").read()
def policy(name):
    block = re.search(rf"^  {name}:\n(?:(?:    .*)?\n)*", tpl, re.M).group(0)
    return set(re.findall(r"^\s+(?:- |Action: )([a-z0-9-]+:[A-Z][A-Za-z]+)$", block, re.M))
trail = policy("CloudTrailPolicy")
for vendor, granted in [("aws_ec2", policy("Ec2Policy")),
                        ("aws_bedrock", policy("BedrockPolicy") | trail),
                        ("aws_containers", policy("ContainersPolicy") | trail)]:
    want = set(re.findall(r"`([a-z0-9-]+:[A-Z][A-Za-z]+)`", section(vendor))) - {"organizations:ListAccounts", "sts:AssumeRole"}
    if granted != want:
        fails.append(f"{vendor}: the template lacks {sorted(want - granted)} and grants {sorted(granted - want)} beyond the doc")
# The role trusts one user or role, never an account: an account ARN trusts every identity in it.
pattern = re.search(r"^  ArthurPrincipalArn:\n(?:    .*\n)*?    AllowedPattern: \"(.+)\"$", tpl, re.M).group(1)
for arn, ok in [("arn:aws:iam::123456789012:user/arthur", True), ("arn:aws:iam::123456789012:role/engine", True),
                ("arn:aws-us-gov:iam::123456789012:role/engine", True), ("arn:aws:iam::123456789012:root", False),
                ("123456789012", False)]:
    if bool(re.fullmatch(pattern, arn)) != ok:
        fails.append(f"ArthurPrincipalArn {'refuses' if ok else 'accepts'} {arn}")

# GCP. A service's doc section lists its own roles, roles/browser for organization and folder
# scopes, and roles/logging.privateLogViewer where it reads audit logs.
txt = {}
for line in open("gcp/roles.txt"):
    if line.strip() and not line.startswith("#"):
        when, role = line.split()[:2]
        txt.setdefault(when, set()).add(role)
documented = set()
for service, vendor in [("vertex", "gcp_vertex"), ("compute", "gcp_compute_engine"), ("containers", "gcp_containers")]:
    want = set(re.findall(r"roles/[a-zA-Z.]*[a-zA-Z]", section(vendor)))
    documented |= want
    must = txt.get(service, set()) | txt["hierarchy"]
    may = must | txt["audit-log-callers"]
    if not must <= want or not want <= may:
        fails.append(f"{vendor}: roles.txt lacks {sorted(want - may)} and grants {sorted(must - want)} beyond the doc")
    # The script grants what roles.txt says, read the way it reads it.
    run = subprocess.run(["gcp/arthur-discovery-gcp.sh", "--organization", "1", "--dry-run", "--services", service,
                          "--service-account", "a@lint-proj-1.iam.gserviceaccount.com"],
                         capture_output=True, text=True, check=True)
    if set(re.findall(r"--role (roles/\S+)", run.stdout)) != must:
        fails.append(f"{service}: the script's dry run does not grant {sorted(must)}")
for when, roles in txt.items():
    if roles - documented:
        fails.append(f"roles.txt grants {sorted(roles - documented)} ({when}), which no connector's doc names")

if fails:
    sys.exit("FAIL:\n  " + "\n  ".join(fails))
print("the template, roles.txt and the script grant what the doc lists, service by service")
PY
echo "lint passed"
