#!/usr/bin/env bash
# Runs the setup scripts against stand-in gcloud and aws commands that record every call, and
# checks the calls made. No cloud account is touched.
set -euo pipefail
here=$(cd "$(dirname "$0")/.." && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
mkdir "$work/bin"
log="$work/calls"

# gcloud: signed in; describe finds no service account unless the test made one; every other
# call succeeds.
cat >"$work/bin/gcloud" <<'EOF'
#!/usr/bin/env bash
echo "gcloud $*" >>"$CALLS"
case "$*" in
  "config get-value account") echo "admin@example.com" ;;
  "iam service-accounts describe"*) [ -f "$SA_EXISTS" ] || exit 1 ;;
  "iam service-accounts keys create"*) echo '{"type":"service_account"}' >"$5" ;;
  # The first grant after a create, refused while IAM catches up, if the test asks for it.
  *add-iam-policy-binding*) if [ -f "$FLAKY" ]; then rm "$FLAKY"; exit 1; fi ;;
esac
exit 0
EOF
# aws: two clusters in us-east-1, one of them on the aws-auth ConfigMap only. The access entry
# is missing, there, or refused to read, as $EKS_ENTRY says.
cat >"$work/bin/aws" <<'EOF'
#!/usr/bin/env bash
echo "aws $*" >>"$CALLS"
case "$*" in
  "eks list-clusters"*) echo "prod legacy" ;;
  "eks describe-cluster"*"--name legacy"*) echo CONFIG_MAP ;;
  "eks describe-cluster"*) echo API_AND_CONFIG_MAP ;;
  "eks describe-access-entry"*)
    case "${EKS_ENTRY:-missing}" in
      exists) ;;
      denied) echo "An error occurred (AccessDeniedException) when calling the DescribeAccessEntry operation" >&2; exit 254 ;;
      *) echo "An error occurred (ResourceNotFoundException) when calling the DescribeAccessEntry operation" >&2; exit 254 ;;
    esac ;;
esac
exit 0
EOF
# sleep: recorded, not slept, so the retry test takes no time.
cat >"$work/bin/sleep" <<'EOF'
#!/bin/sh
echo "sleep $*" >>"$CALLS"
EOF
chmod +x "$work/bin/gcloud" "$work/bin/aws" "$work/bin/sleep"
export PATH="$work/bin:$PATH" CALLS="$log" FLAKY="$work/flaky" SA_EXISTS="$work/sa-exists"

fail() { echo "FAIL: $*" >&2; echo "--- calls:" >&2; cat "$log" >&2; exit 1; }
expect() { grep -qF -- "$1" "$log" || fail "no call: $1"; }
refuse() { ! grep -qF -- "$1" "$log" || fail "unexpected call: $1"; }
count() { local n; n=$(grep -cF -- "$1" "$log" || true); [ "$n" = "$2" ] || fail "$2 calls expected, $n made: $1"; }

echo "== GCP, organization scope, new account with a key"
: >"$log"
"$here/gcp/arthur-discovery-gcp.sh" --organization 123456789012 \
  --create-service-account host-project-1 --create-key "$work/key.json" >/dev/null
expect "gcloud organizations get-iam-policy 123456789012"
expect "gcloud iam service-accounts create arthur-discovery --project host-project-1"
expect "gcloud services enable cloudasset.googleapis.com --project host-project-1"
expect "gcloud services enable cloudresourcemanager.googleapis.com --project host-project-1"
for role in aiplatform.viewer cloudasset.viewer compute.viewer run.viewer container.viewer browser; do
  expect "organizations add-iam-policy-binding 123456789012 --member serviceAccount:arthur-discovery@host-project-1.iam.gserviceaccount.com --role roles/$role --condition=None"
done
count "add-iam-policy-binding" 6
refuse "roles/logging.privateLogViewer"
[ -f "$work/key.json" ] || fail "no key written"
[ "$(stat -c %a "$work/key.json" 2>/dev/null || stat -f %Lp "$work/key.json")" = 600 ] || fail "key not mode 600"

echo "== GCP, run again: the account exists, so it is used, not created"
: >"$log"; touch "$work/sa-exists"
out=$("$here/gcp/arthur-discovery-gcp.sh" --organization 123456789012 --create-service-account host-project-1)
rm "$work/sa-exists"
expect "gcloud iam service-accounts describe arthur-discovery@host-project-1.iam.gserviceaccount.com --project host-project-1"
refuse "service-accounts create"
grep -qF "Using the existing arthur-discovery@host-project-1.iam.gserviceaccount.com" <<<"$out" ||
  fail "the existing account was not reported"
count "add-iam-policy-binding" 6

echo "== GCP, a grant refused once is tried again"
: >"$log"; touch "$work/flaky"
"$here/gcp/arthur-discovery-gcp.sh" --projects prod-apps-1 --create-service-account host-project-1 \
  --services compute >/dev/null
count "add-iam-policy-binding prod-apps-1" 2
count "sleep 10" 1

echo "== GCP, two projects, existing account, Compute Engine only, audit-log callers"
: >"$log"
"$here/gcp/arthur-discovery-gcp.sh" --projects prod-apps-1,data-platform-2 \
  --service-account engine@infra-proj-9.iam.gserviceaccount.com \
  --services compute --audit-log-callers >/dev/null
for p in prod-apps-1 data-platform-2; do
  expect "projects add-iam-policy-binding $p --member serviceAccount:engine@infra-proj-9.iam.gserviceaccount.com --role roles/compute.viewer"
  expect "projects add-iam-policy-binding $p --member serviceAccount:engine@infra-proj-9.iam.gserviceaccount.com --role roles/logging.privateLogViewer"
done
count "add-iam-policy-binding" 4
refuse "roles/browser"
refuse "service-accounts create"
refuse "services enable"

echo "== GCP, domain-scoped projects and accounts"
out=$("$here/gcp/arthur-discovery-gcp.sh" --projects example.com:data-app --dry-run \
  --create-service-account example.com:infra-app)
grep -qF "+ gcloud projects add-iam-policy-binding example.com:data-app --member serviceAccount:arthur-discovery@infra-app.example.com.iam.gserviceaccount.com" <<<"$out" ||
  fail "a domain-scoped project or account was not used"
out=$("$here/gcp/arthur-discovery-gcp.sh" --organization 123456789012 --dry-run \
  --service-account engine@infra-app.example.com.iam.gserviceaccount.com)
grep -qF "+ gcloud services enable cloudresourcemanager.googleapis.com --project example.com:infra-app" <<<"$out" ||
  fail "a domain-scoped account's project was not read from its email"

echo "== GCP, folders, dry run changes nothing"
: >"$log"
out=$("$here/gcp/arthur-discovery-gcp.sh" --folders 111111111111,222222222222 \
  --service-account engine@infra-proj-9.iam.gserviceaccount.com --dry-run)
refuse "add-iam-policy-binding"
[ ! -s "$log" ] || fail "a dry run called gcloud, so it would need it installed"
grep -qF "+ gcloud resource-manager folders add-iam-policy-binding 222222222222" <<<"$out" ||
  fail "dry run did not print the folder grant"

echo "== GCP, Google's default service accounts, the API enabled in their own project"
: >"$log"
out=$("$here/gcp/arthur-discovery-gcp.sh" --projects prod-apps-1 --dry-run \
  --service-account 123456789012-compute@developer.gserviceaccount.com)
grep -qF "+ gcloud services enable cloudasset.googleapis.com --project 123456789012" <<<"$out" ||
  fail "the Compute Engine default account's project number was not used"
out=$("$here/gcp/arthur-discovery-gcp.sh" --projects prod-apps-1 --dry-run \
  --service-account legacy-app-1@appspot.gserviceaccount.com)
grep -qF "+ gcloud services enable cloudasset.googleapis.com --project legacy-app-1" <<<"$out" ||
  fail "the App Engine default account's project was not used"
out=$("$here/gcp/arthur-discovery-gcp.sh" --projects prod-apps-1 --dry-run --service-account-project 987654321 \
  --service-account odd-name@developer.gserviceaccount.com)
grep -qF "+ gcloud services enable cloudasset.googleapis.com --project 987654321" <<<"$out" ||
  fail "--service-account-project was not used"
# Cloud Asset bills the account's own project, so no other can be named.
if "$here/gcp/arthur-discovery-gcp.sh" --projects prod-apps-1 --dry-run --service-account-project billing-proj-1 \
  --service-account engine@infra-proj-9.iam.gserviceaccount.com >/dev/null 2>&1; then
  fail "--service-account-project was accepted for an email that names its project"
fi
if "$here/gcp/arthur-discovery-gcp.sh" --projects prod-apps-1 --dry-run \
  --service-account odd-name@developer.gserviceaccount.com >/dev/null 2>&1; then
  fail "an email naming no project was accepted without --service-account-project"
fi
# Compute Engine on named projects needs no API, so no project either; under an organization
# it needs Resource Manager, so it does.
"$here/gcp/arthur-discovery-gcp.sh" --projects prod-apps-1 --dry-run --services compute \
  --service-account odd-name@developer.gserviceaccount.com >/dev/null ||
  fail "Compute Engine on named projects asked for the account's project"
if "$here/gcp/arthur-discovery-gcp.sh" --organization 123456789012 --dry-run --services compute \
  --service-account odd-name@developer.gserviceaccount.com >/dev/null 2>&1; then
  fail "an organization scope was accepted with no project to enable Resource Manager in"
fi

echo "== GCP, bad input is refused before any call"
: >"$log"
for args in "--organization 1,2 --service-account a@b-proj-1.iam.gserviceaccount.com" \
            "--projects 123456 --service-account a@b-proj-1.iam.gserviceaccount.com" \
            "--organization 1 --service-account someone@example.com" \
            "--projects prod-apps-1" \
            "--projects prod-apps-1 --service-account a@b-proj-1.iam.gserviceaccount.com --services gke" \
            "--projects prod-apps-1 --service-account a@b-proj-1.iam.gserviceaccount.com --name other-name" \
            "--projects prod-apps-1 --create-service-account b-proj-1 --create-key $here/README.md"; do
  # shellcheck disable=SC2086
  if "$here/gcp/arthur-discovery-gcp.sh" $args >/dev/null 2>&1; then fail "accepted: $args"; fi
done
[ ! -s "$log" ] || fail "bad input reached gcloud"

echo "== AWS EKS, every cluster in a region"
: >"$log"
out=$("$here/aws/grant-eks-access.sh" --role-arn arn:aws:iam::123456789012:role/arthur-ai-discovery \
  --regions us-east-1)
expect "aws eks create-access-entry --region us-east-1 --cluster-name prod --principal-arn arn:aws:iam::123456789012:role/arthur-ai-discovery --type STANDARD"
expect "aws eks associate-access-policy --region us-east-1 --cluster-name prod --principal-arn arn:aws:iam::123456789012:role/arthur-ai-discovery --policy-arn arn:aws:eks::aws:cluster-access-policy/AmazonEKSViewPolicy --access-scope type=cluster"
refuse "--cluster-name legacy --principal-arn"
grep -qF "us-east-1/legacy: skipped" <<<"$out" || fail "the ConfigMap cluster was not reported"
grep -qF "1 cluster(s) granted, 1 skipped." <<<"$out" || fail "wrong summary"

echo "== AWS EKS, run again: the entry exists, so only the policy is associated"
: >"$log"
out=$(EKS_ENTRY=exists "$here/aws/grant-eks-access.sh" --role-arn arn:aws:iam::123456789012:role/arthur-ai-discovery \
  --regions us-east-1 --clusters prod)
refuse "create-access-entry"
expect "aws eks associate-access-policy --region us-east-1 --cluster-name prod"
grep -qF "us-east-1/prod: access entry exists" <<<"$out" || fail "the existing entry was not reported"

echo "== AWS EKS, a refused read stops, rather than creating an entry"
: >"$log"
if err=$(EKS_ENTRY=denied "$here/aws/grant-eks-access.sh" --role-arn arn:aws:iam::123456789012:role/arthur-ai-discovery \
  --regions us-east-1 --clusters prod 2>&1); then
  fail "a refused DescribeAccessEntry was taken for a missing entry"
fi
grep -qF "AccessDeniedException" <<<"$err" || fail "the refusal was not shown"
refuse "create-access-entry"
refuse "associate-access-policy"

echo "== AWS EKS, GovCloud partition and a named cluster, dry run"
: >"$log"
out=$("$here/aws/grant-eks-access.sh" --role-arn arn:aws-us-gov:iam::123456789012:role/arthur-ai-discovery \
  --regions us-gov-west-1 --clusters prod --dry-run)
refuse "create-access-entry"
refuse "eks list-clusters"
grep -qF "arn:aws-us-gov:eks::aws:cluster-access-policy/AmazonEKSViewPolicy" <<<"$out" ||
  fail "the policy ARN is not in the role's partition"
! grep -qE "access entry created|at cluster scope" <<<"$out" || fail "a dry run reported a change"
grep -qF "Dry run: 1 cluster(s) would be granted, 0 skipped. Nothing was changed." <<<"$out" ||
  fail "a dry run's summary did not say nothing changed"

echo "== AWS EKS, bad input is refused before any call"
: >"$log"
for args in "--role-arn arn:aws:iam::123456789012:user/me --regions us-east-1" \
            "--role-arn arn:aws:iam::123456789012:role/r" \
            "--role-arn arn:aws:iam::123456789012:role/r --regions useast1"; do
  # shellcheck disable=SC2086
  if "$here/aws/grant-eks-access.sh" $args >/dev/null 2>&1; then fail "accepted: $args"; fi
done
[ ! -s "$log" ] || fail "bad input reached aws"

echo "all script checks passed"
