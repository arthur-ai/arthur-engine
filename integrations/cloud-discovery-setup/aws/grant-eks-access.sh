#!/usr/bin/env bash
# Lets Arthur's discovery role read the workloads inside each EKS cluster: an access entry for
# the role with AmazonEKSViewPolicy at cluster scope. IAM alone does not reach inside a
# cluster, and EKS answers 401 to a principal with no entry, so without this a cluster's
# workloads are a denied scope in the scan.
#
# View reads workloads, not Secrets. Running the script again changes nothing already in
# place. --dry-run prints the aws commands instead. Bash 3.2 or newer.
set -euo pipefail

usage() {
  cat <<'EOF'
Usage:
  grant-eks-access.sh --role-arn ARN --regions REGION[,REGION...] [options]

  --role-arn ARN         The role the connection assumes: arthur-discovery.cfn.yaml's RoleArn.
  --regions LIST         Comma-separated regions, the same as the connection's.
  --clusters LIST        Only these clusters, by name. Default: every cluster in each region.
  --profile NAME         The AWS CLI profile to run as.
  --dry-run              Print the aws commands and change nothing.
  -h, --help             Show this help.

The caller needs eks:ListClusters, eks:DescribeCluster, eks:CreateAccessEntry,
eks:DescribeAccessEntry and eks:AssociateAccessPolicy.
EOF
}

die() { echo "grant-eks-access: $*" >&2; exit 1; }
# Called with the parser's "$@": the flag, then its value.
value() { [ $# -ge 2 ] || die "$1 needs a value"; }

role_arn="" regions="" clusters="" dry_run=false profile_args=()
while [ $# -gt 0 ]; do
  case "$1" in
    --role-arn) value "$@"; role_arn=$2; shift 2 ;;
    --regions) value "$@"; regions=$2; shift 2 ;;
    --clusters) value "$@"; clusters=$2; shift 2 ;;
    --profile) value "$@"; profile_args=(--profile "$2"); shift 2 ;;
    --dry-run) dry_run=true; shift ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; die "unknown argument: $1" ;;
  esac
done

[[ "$role_arn" =~ ^arn:(aws[a-z-]*):iam::[0-9]{12}:role/.+$ ]] || die "--role-arn is a role ARN: ${role_arn:-missing}"
partition=${BASH_REMATCH[1]}
[ -n "$regions" ] || die "--regions is required"
for region in $(echo "$regions" | tr ',' ' '); do
  [[ "$region" =~ ^[a-z]{2}(-[a-z]+)+-[0-9]$ ]] || die "not a region: $region"
done
policy_arn="arn:$partition:eks::aws:cluster-access-policy/AmazonEKSViewPolicy"

command -v aws >/dev/null 2>&1 || die "the AWS CLI is not installed"

aws_() { aws ${profile_args[@]+"${profile_args[@]}"} "$@"; }
run() {
  if $dry_run; then
    printf '+ aws'; printf ' %q' ${profile_args[@]+"${profile_args[@]}"} "$@"; printf '\n'
  else
    aws_ "$@" >/dev/null
  fi
}

granted=0 skipped=0
for region in $(echo "$regions" | tr ',' ' '); do
  if [ -n "$clusters" ]; then
    names=$(echo "$clusters" | tr ',' ' ')
  else
    names=$(aws_ eks list-clusters --region "$region" --query 'clusters[]' --output text)
  fi
  for cluster in $names; do
    mode=$(aws_ eks describe-cluster --region "$region" --name "$cluster" \
      --query 'cluster.accessConfig.authenticationMode' --output text)
    if [ "$mode" = CONFIG_MAP ]; then
      # Access entries need API or API_AND_CONFIG_MAP. Changing the mode is the cluster
      # owner's decision, so this script leaves it.
      echo "$region/$cluster: skipped, it authenticates with the aws-auth ConfigMap only."
      echo "  Map $role_arn in aws-auth to a group bound to the view ClusterRole, or switch the"
      echo "  cluster to API_AND_CONFIG_MAP and run this script again."
      skipped=$((skipped + 1))
      continue
    fi
    # Only a missing entry is created. Any other refusal, access denied included, stops here:
    # creating an entry that is there fails anyway, and less clearly.
    if err=$(aws_ eks describe-access-entry --region "$region" --cluster-name "$cluster" \
      --principal-arn "$role_arn" --output text 2>&1 >/dev/null); then
      echo "$region/$cluster: access entry exists"
    elif [[ "$err" == *ResourceNotFoundException* ]]; then
      run eks create-access-entry --region "$region" --cluster-name "$cluster" \
        --principal-arn "$role_arn" --type STANDARD --output text
      $dry_run || echo "$region/$cluster: access entry created"
    else
      die "cannot read the access entries of $region/$cluster: $err"
    fi
    # Associating a policy that is already associated changes nothing.
    run eks associate-access-policy --region "$region" --cluster-name "$cluster" \
      --principal-arn "$role_arn" --policy-arn "$policy_arn" \
      --access-scope type=cluster --output text
    $dry_run || echo "$region/$cluster: AmazonEKSViewPolicy at cluster scope"
    granted=$((granted + 1))
  done
done

echo
if $dry_run; then
  echo "Dry run: $granted cluster(s) would be granted, $skipped skipped. Nothing was changed."
else
  echo "$granted cluster(s) granted, $skipped skipped."
fi
echo "The engine must also reach each cluster's API endpoint: a private endpoint it is outside"
echo "of is a denied scope in the scan."
