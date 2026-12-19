#!/usr/bin/env bash
# Grants a service account what an Arthur Google Cloud discovery connection reads with, at
# the scope the connection names: an organization, folders, or projects.
#
# Only Google's predefined viewer roles are granted, so there is no role of ours to keep up
# to date. Every grant is an add, never a replacement, and running the script again changes
# nothing that is already in place. --dry-run prints the gcloud commands instead.
#
# The roles come from roles.txt beside this script, which the Terraform module reads too, so
# run it from a checkout of this folder. Bash 3.2 or newer, so the macOS default runs it;
# Cloud Shell has gcloud signed in already.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)

usage() {
  cat <<'EOF'
Usage:
  arthur-discovery-gcp.sh SCOPE IDENTITY [options]

Scope (one of):
  --organization ID        The organization's number. Every active project under it is read.
  --folders ID[,ID...]     Folder numbers. Every active project under each is read.
  --projects ID[,ID...]    Project IDs (not numbers), domain-scoped ones included.

Identity (one of):
  --service-account EMAIL  An existing service account, such as the engine's workload identity.
  --create-service-account PROJECT
                           Create arthur-discovery@PROJECT.iam.gserviceaccount.com (or the
                           --name given) if it does not exist yet, and use it.

Options:
  --name NAME              The account to create. Default: arthur-discovery. Only with
                           --create-service-account.
  --services LIST          Comma-separated: vertex, compute, containers. Default: all three.
  --audit-log-callers      Also grant roles/logging.privateLogViewer, so Vertex and Cloud Run
                           and GKE can find workloads that call Vertex AI models. Data Access
                           audit logs for aiplatform.googleapis.com must be on as well; this
                           script does not change logging settings.
  --service-account-project PROJECT
                           The project the account belongs to, where the Cloud Asset API is
                           enabled. Only for an account whose email names no project.
  --create-key FILE        Write a JSON key for the account to FILE, for the connection's
                           Service account key field. Skip it when the engine reads with its
                           own workload identity.
  --dry-run                Print the gcloud commands and change nothing.
  -h, --help               Show this help.
EOF
}

die() { echo "arthur-discovery-gcp: $*" >&2; exit 1; }
# Called with the parser's "$@": the flag, then its value.
value() { [ $# -ge 2 ] || die "$1 needs a value"; }

# create_in_project is where --create-service-account makes the account; home_project is the
# project the account belongs to, where the APIs it calls through are enabled.
scope_kind="" scope_ids="" sa_email="" create_in_project="" sa_name="arthur-discovery" name_given=false
services="vertex,compute,containers" audit_logs=false key_file="" dry_run=false home_project=""

set_scope() {
  [ -z "$scope_kind" ] || die "name one scope: --organization, --folders or --projects"
  scope_kind=$1 scope_ids=$2
}

while [ $# -gt 0 ]; do
  case "$1" in
    --organization) value "$@"; set_scope organization "$2"; shift 2 ;;
    --folders) value "$@"; set_scope folder "$2"; shift 2 ;;
    --projects) value "$@"; set_scope project "$2"; shift 2 ;;
    --service-account) value "$@"; sa_email=$2; shift 2 ;;
    --create-service-account) value "$@"; create_in_project=$2; shift 2 ;;
    --name) value "$@"; sa_name=$2; name_given=true; shift 2 ;;
    --services) value "$@"; services=$2; shift 2 ;;
    --audit-log-callers) audit_logs=true; shift ;;
    --service-account-project) value "$@"; home_project=$2; shift 2 ;;
    --create-key) value "$@"; key_file=$2; shift 2 ;;
    --dry-run) dry_run=true; shift ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; die "unknown argument: $1" ;;
  esac
done

[ -n "$scope_kind" ] || { usage >&2; die "name a scope: --organization, --folders or --projects"; }
if [ -n "$sa_email" ] && [ -n "$create_in_project" ]; then
  die "give --service-account or --create-service-account, not both"
fi
[ -n "$sa_email" ] || [ -n "$create_in_project" ] || die "give --service-account or --create-service-account"
if $name_given && [ -z "$create_in_project" ]; then
  die "--name names the account --create-service-account makes; --service-account names its own"
fi

# The values are checked before any reach gcloud, so a typo fails here, not halfway through.
# A project ID, as the engine's GCP_PROJECT_ID reads one: domain-scoped (example.com:my-app)
# or not.
project_re='^([a-z0-9.-]+:)?[a-z][a-z0-9-]{4,28}[a-z0-9]$'
ids=$(echo "$scope_ids" | tr ',' ' ')
[ -n "${ids// /}" ] || die "the scope names no IDs"
for id in $ids; do
  case "$scope_kind" in
    organization|folder)
      [[ "$id" =~ ^[0-9]+$ ]] || die "$scope_kind IDs are numbers: $id" ;;
    project)
      [[ "$id" =~ $project_re ]] || die "not a project ID (use the ID, not the number): $id" ;;
  esac
done
if [ "$scope_kind" = organization ] && [ "$(echo "$ids" | wc -w)" -ne 1 ]; then
  die "--organization takes one ID"
fi
[[ "$sa_name" =~ ^[a-z][a-z0-9-]{4,28}[a-z0-9]$ ]] || die "not a service account name: $sa_name"
if [ -n "$create_in_project" ]; then
  [[ "$create_in_project" =~ $project_re ]] || die "not a project ID: $create_in_project"
  # A domain-scoped project's accounts are NAME@PROJECT.DOMAIN.iam.gserviceaccount.com.
  case "$create_in_project" in
    *:*) sa_email="$sa_name@${create_in_project#*:}.${create_in_project%%:*}.iam.gserviceaccount.com" ;;
    *) sa_email="$sa_name@$create_in_project.iam.gserviceaccount.com" ;;
  esac
else
  # Created accounts, and Google's Compute Engine and App Engine default accounts.
  [[ "$sa_email" =~ ^[^@[:space:]]+@([a-z][a-z0-9.-]+\.iam|developer|appspot)\.gserviceaccount\.com$ ]] ||
    die "not a service account email: $sa_email"
fi
if [ -n "$home_project" ]; then
  [[ "$home_project" =~ $project_re|^[0-9]+$ ]] || die "not a project ID or number: $home_project"
fi
# Cloud Asset Inventory and Resource Manager charge their calls to the service account's own
# project, which no override changes, so their APIs are enabled there. The email names it:
# PROJECT_ID in NAME@PROJECT_ID.iam (NAME@PROJECT.DOMAIN.iam for a domain-scoped project) and
# PROJECT_ID@appspot, the project number in NUMBER-compute@developer.
named=""
case "$sa_email" in
  *.iam.gserviceaccount.com)
    named=${sa_email#*@}; named=${named%%.iam.gserviceaccount.com}
    # Project IDs hold no dots, so one here is a domain-scoped project's.
    case "$named" in *.*) named="${named#*.}:${named%%.*}" ;; esac ;;
  *@appspot.gserviceaccount.com) named=${sa_email%@*} ;;
  *-compute@developer.gserviceaccount.com) named=${sa_email%-compute@*} ;;
esac
if [ -n "$home_project" ] && [ -n "$named" ]; then
  die "$sa_email belongs to $named: --service-account-project is only for an email that names no project"
fi
home_project=${home_project:-$named}
if [ -n "$key_file" ] && [ -e "$key_file" ]; then
  die "$key_file exists already; not overwriting it"
fi

# The grants that apply: the services scanned, then the scope's and the options'.
[ -r "$here/roles.txt" ] || die "roles.txt is not beside this script: run it from a checkout of its folder"
applies=" "
for service in $(echo "$services" | tr ',' ' '); do
  case "$service" in
    vertex|compute|containers) applies="$applies$service " ;;
    *) die "unknown service: $service (vertex, compute or containers)" ;;
  esac
done
[ "$applies" != " " ] || die "--services names none"
if [ "$scope_kind" != project ]; then applies="${applies}hierarchy "; fi
if $audit_logs; then applies="${applies}audit-log-callers "; fi
roles=""
while read -r when role _; do
  case "$when" in ''|'#'*) continue ;; esac
  case "$applies" in *" $when "*) ;; *) continue ;; esac
  case " $roles " in *" $role "*) ;; *) roles="$roles $role" ;; esac
done <"$here/roles.txt"

# The APIs the scan calls through that bill the account's own project: Cloud Asset Inventory
# for Vertex AI, and Resource Manager to list the projects under an organization or folder.
apis=""
case "$applies" in *" vertex "*) apis="cloudasset.googleapis.com" ;; esac
if [ "$scope_kind" != project ]; then apis="$apis cloudresourcemanager.googleapis.com"; fi
if [ -n "$apis" ] && [ -z "$home_project" ]; then
  die "$sa_email names no project: give --service-account-project, where$apis will be enabled"
fi

run() {
  if $dry_run; then
    printf '+'; printf ' %q' "$@"; printf '\n'
  else
    "$@"
  fi
}

if ! $dry_run; then
  command -v gcloud >/dev/null 2>&1 || die "gcloud is not installed: https://cloud.google.com/sdk/docs/install"
  account=$(gcloud config get-value account 2>/dev/null || true)
  [ -n "$account" ] || die "gcloud is not signed in: run gcloud auth login"
  echo "Granting as $account"
fi

case "$scope_kind" in
  organization) scope_cmd=(gcloud organizations) ;;
  folder) scope_cmd=(gcloud resource-manager folders) ;;
  project) scope_cmd=(gcloud projects) ;;
esac

# Reading each policy first fails fast, before any grant, when the caller cannot change it.
if ! $dry_run; then
  for id in $ids; do
    "${scope_cmd[@]}" get-iam-policy "$id" --format=none ||
      die "cannot read the IAM policy of $scope_kind $id. Granting roles there needs
  organization: roles/resourcemanager.organizationAdmin or roles/iam.securityAdmin
  folder: roles/resourcemanager.folderIamAdmin
  project: roles/resourcemanager.projectIamAdmin or roles/owner"
  done
fi

if [ -n "$create_in_project" ]; then
  if ! $dry_run && gcloud iam service-accounts describe "$sa_email" --project "$create_in_project" --format=none 2>/dev/null; then
    echo "Using the existing $sa_email"
  else
    run gcloud iam service-accounts create "$sa_name" --project "$create_in_project" \
      --display-name "Arthur discovery" \
      --description "Reads the services an Arthur discovery connection scans"
  fi
fi

# Enabling an API that is already on changes nothing.
for api in $apis; do run gcloud services enable "$api" --project "$home_project"; done

# A service account just created can take a few seconds to be visible to IAM, and a binding
# to it is refused until then, so each grant is tried a few times.
grant() {
  local tries=0
  until run "${scope_cmd[@]}" add-iam-policy-binding "$1" \
    --member "serviceAccount:$sa_email" --role "$2" --condition=None --format=none --quiet; do
    tries=$((tries + 1))
    [ "$tries" -lt 5 ] || die "could not grant $2 on $scope_kind $1"
    echo "Retrying $2 on $scope_kind $1 in 10s"
    sleep 10
  done
}
for id in $ids; do
  for role in $roles; do grant "$id" "$role"; done
done

if [ -n "$key_file" ]; then
  if ! run gcloud iam service-accounts keys create "$key_file" --iam-account "$sa_email"; then
    die "no key was created. If the organization policy iam.disableServiceAccountKeyCreation
is on, leave the key empty in Arthur and let the engine read with its own workload identity,
running this script again with --service-account set to that identity."
  fi
  $dry_run || chmod 600 "$key_file"
fi

echo
echo "Done. In Arthur, add a Google Cloud connection with:"
case "$scope_kind" in
  organization) echo "  Organization ID: $scope_ids" ;;
  folder) echo "  Folder ids: $scope_ids" ;;
  project) echo "  Project ids: $scope_ids" ;;
esac
if [ -n "$key_file" ]; then
  echo "  Service account key: the contents of $key_file (then delete the file)"
else
  echo "  Service account key: empty, if the engine reads as $sa_email; otherwise a key for it"
fi
echo "Roles granted to $sa_email:$roles"
if $audit_logs; then
  echo "Turn on Data Access audit logs for aiplatform.googleapis.com for callers to be found."
fi
