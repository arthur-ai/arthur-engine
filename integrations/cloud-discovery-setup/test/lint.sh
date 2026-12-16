#!/usr/bin/env bash
# Lints the setup scripts, the CloudFormation template and the Terraform module. Needs uv and,
# for Terraform, either terraform or docker.
set -euo pipefail
cd "$(dirname "$0")/.."

echo "== shellcheck"
uvx --from shellcheck-py==0.12.0.1 shellcheck --shell=bash gcp/*.sh aws/*.sh test/*.sh

echo "== cfn-lint"
uvx cfn-lint==1.58.0 aws/*.cfn.yaml

echo "== terraform"
tf_dir=$(mktemp -d)
trap 'rm -rf "$tf_dir"' EXIT
cp gcp/terraform/*.tf "$tf_dir/"
if command -v terraform >/dev/null 2>&1; then
  terraform -chdir="$tf_dir" fmt -check -diff
  terraform -chdir="$tf_dir" init -backend=false -input=false >/dev/null
  terraform -chdir="$tf_dir" validate
else
  tf() { docker run --rm -u "$(id -u):$(id -g)" -e HOME=/tmp -v "$tf_dir:/m" -w /m hashicorp/terraform:1.9 "$@"; }
  tf fmt -check -diff
  tf init -backend=false -input=false >/dev/null
  tf validate
fi
# THE GRANTS MATCH WHAT THE CONNECTORS CALL. The ML Engine's standalone doc lists each
# connector's actions and roles beside its code, so a connector that starts calling something
# new, or stops, fails here until the template, the script and the module follow.
echo "== parity with ml-engine/docs/standalone-discovery.md"
python3 - <<'PY'
import re, sys
doc = open("../../ml-engine/docs/standalone-discovery.md").read()
def section(name):
    return re.search(rf"^#### `{name}`.*?(?=^#### )", doc, re.M | re.S).group(0)

# AWS: organizations and sts are the source credential's own, not this role's; the trust
# policy's sts:AssumeRole is not a grant.
want = set()
for name in ["aws_ec2", "aws_bedrock", "aws_containers"]:
    want |= set(re.findall(r"`([a-z0-9-]+:[A-Z][A-Za-z]+)`", section(name)))
want -= {"organizations:ListAccounts", "sts:AssumeRole"}
tpl = open("aws/arthur-discovery.cfn.yaml").read()
# The role trusts one user or role, never an account: an account ARN trusts every identity in it.
pattern = re.search(r"^  ArthurPrincipalArn:\n(?:    .*\n)*?    AllowedPattern: \"(.+)\"$", tpl, re.M).group(1)
for arn, ok in [("arn:aws:iam::123456789012:user/arthur", True), ("arn:aws:iam::123456789012:role/engine", True),
                ("arn:aws-us-gov:iam::123456789012:role/engine", True), ("arn:aws:iam::123456789012:root", False),
                ("123456789012", False)]:
    if bool(re.fullmatch(pattern, arn)) != ok:
        sys.exit(f"FAIL: ArthurPrincipalArn {'refuses' if ok else 'accepts'} {arn}")
granted = set(re.findall(r"^\s+(?:- |Action: )([a-z0-9-]+:[A-Z][A-Za-z]+)$", tpl, re.M)) - {"sts:AssumeRole"}
if granted != want:
    sys.exit(f"FAIL: the template lacks {sorted(want - granted)} and grants {sorted(granted - want)} beyond the doc")

# GCP: each service's roles, and roles/browser for organization and folder scopes.
services = {"vertex": "gcp_vertex", "compute": "gcp_compute_engine", "containers": "gcp_containers"}
want = set()
for name in services.values():
    want |= set(re.findall(r"roles/[a-zA-Z.]*[a-zA-Z]", section(name)))
# The script's roles are the ones its dry run grants, not the ones its text names.
import subprocess
run = subprocess.run(["gcp/arthur-discovery-gcp.sh", "--organization", "1", "--dry-run",
                      "--service-account", "a@lint-proj-1.iam.gserviceaccount.com",
                      "--audit-log-callers"], capture_output=True, text=True, check=True)
found = {"gcp/arthur-discovery-gcp.sh": set(re.findall(r"--role (roles/\S+)", run.stdout)),
         "gcp/terraform/main.tf": set(re.findall(r'"(roles/[a-zA-Z.]*[a-zA-Z])"', open("gcp/terraform/main.tf").read()))}
for path, roles in found.items():
    if roles != want:
        sys.exit(f"FAIL: {path} lacks {sorted(want - roles)} and grants {sorted(roles - want)} beyond the doc")
print("template, script and module grant what the doc lists")
PY
echo "lint passed"
