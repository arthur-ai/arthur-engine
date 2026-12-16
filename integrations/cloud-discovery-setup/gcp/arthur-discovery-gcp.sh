#!/usr/bin/env bash
# Grants a service account what an Arthur Google Cloud discovery connection reads with, at
# the scope the connection names: an organization, folders, or projects.
#
# Only Google's predefined viewer roles are granted, so there is no role of ours to keep up
# to date. Every grant is an add, never a replacement, and running the script again changes
# nothing that is already in place. --dry-run prints the gcloud commands instead.
#
# Bash 3.2 or newer, so the macOS default runs it; Cloud Shell has gcloud signed in already.
set -euo pipefail

usage() {
  cat <<'EOF'
Usage:
  arthur-discovery-gcp.sh SCOPE IDENTITY [options]

Scope (one of):
  --organization ID        The organization's number. Every active project under it is read.
  --folders ID[,ID...]     Folder numbers. Every active project under each is read.
  --projects ID[,ID...]    Project IDs (not numbers).

Identity (one of):
  --service-account EMAIL  An existing service account, such as the engine's workload identity.
  --create-service-account PROJECT
                           Create arthur-discovery@PROJECT.iam.gserviceaccount.com (or the
                           --name given) if it does not exist yet, and use it.

Options:
  --name NAME              The account to create. Default: arthur-discovery.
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

scope_kind="" scope_ids="" sa_email="" sa_project="" sa_name="arthur-discovery"
services="vertex,compute,containers" audit_logs=false key_file="" dry_run=false sa_home=""

set_scope() {
  [ -z "$scope_kind" ] || die "name one scope: --organization, --folders or --projects"
  scope_kind=$1 scope_ids=$2
}

while [ $# -gt 0 ]; do
  case "$1" in
    --organization) [ $# -ge 2 ] || die "$1 needs a value"; set_scope organization "$2"; shift 2 ;;
    --folders) [ $# -ge 2 ] || die "$1 needs a value"; set_scope folder "$2"; shift 2 ;;
    --projects) [ $# -ge 2 ] || die "$1 needs a value"; set_scope project "$2"; shift 2 ;;
    --service-account) [ $# -ge 2 ] || die "$1 needs a value"; sa_email=$2; shift 2 ;;
    --create-service-account) [ $# -ge 2 ] || die "$1 needs a value"; sa_project=$2; shift 2 ;;
    --name) [ $# -ge 2 ] || die "$1 needs a value"; sa_name=$2; shift 2 ;;
    --services) [ $# -ge 2 ] || die "$1 needs a value"; services=$2; shift 2 ;;
    --audit-log-callers) audit_logs=true; shift ;;
    --service-account-project) [ $# -ge 2 ] || die "$1 needs a value"; sa_home=$2; shift 2 ;;
    --create-key) [ $# -ge 2 ] || die "$1 needs a value"; key_file=$2; shift 2 ;;
    --dry-run) dry_run=true; shift ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; die "unknown argument: $1" ;;
  esac
done

[ -n "$scope_kind" ] || { usage >&2; die "name a scope: --organization, --folders or --projects"; }
if [ -n "$sa_email" ] && [ -n "$sa_project" ]; then
  die "give --service-account or --create-service-account, not both"
fi
[ -n "$sa_email" ] || [ -n "$sa_project" ] || die "give --service-account or --create-service-account"

# The values are checked before any reach gcloud, so a typo fails here, not halfway through.
ids=$(echo "$scope_ids" | tr ',' ' ')
[ -n "${ids// /}" ] || die "the scope names no IDs"
for id in $ids; do
  case "$scope_kind" in
    organization|folder)
      [[ "$id" =~ ^[0-9]+$ ]] || die "$scope_kind IDs are numbers: $id" ;;
    project)
      [[ "$id" =~ ^[a-z][a-z0-9-]{4,28}[a-z0-9]$ ]] || die "not a project ID (use the ID, not the number): $id" ;;
  esac
done
if [ "$scope_kind" = organization ] && [ "$(echo "$ids" | wc -w)" -ne 1 ]; then
  die "--organization takes one ID"
fi
[[ "$sa_name" =~ ^[a-z][a-z0-9-]{4,28}[a-z0-9]$ ]] || die "not a service account name: $sa_name"
if [ -n "$sa_project" ]; then
  [[ "$sa_project" =~ ^[a-z][a-z0-9-]{4,28}[a-z0-9]$ ]] || die "not a project ID: $sa_project"
  sa_email="$sa_name@$sa_project.iam.gserviceaccount.com"
else
  # Created accounts, and Google's Compute Engine and App Engine default accounts.
  [[ "$sa_email" =~ ^[^@[:space:]]+@([a-z][a-z0-9-]+\.iam|developer|appspot)\.gserviceaccount\.com$ ]] ||
    die "not a service account email: $sa_email"
fi
# Cloud Asset Inventory charges its quota to the service account's own project, which no
# override changes, so the API is enabled there. The email names it: PROJECT_ID in
# NAME@PROJECT_ID.iam and PROJECT_ID@appspot, the project number in NUMBER-compute@developer.
named=""
case "$sa_email" in
  *.iam.gserviceaccount.com) named=${sa_email#*@}; named=${named%%.iam.gserviceaccount.com} ;;
  *@appspot.gserviceaccount.com) named=${sa_email%@*} ;;
  *-compute@developer.gserviceaccount.com) named=${sa_email%-compute@*} ;;
esac
if [ -n "$sa_home" ] && [ -n "$named" ]; then
  die "$sa_email belongs to $named: --service-account-project is only for an email that names no project"
fi
sa_home=${sa_home:-$named}

# The roles each service's scan needs; the field help in Arthur names the same ones.
roles=""
add_role() { case " $roles " in *" $1 "*) ;; *) roles="$roles $1" ;; esac; }
for service in $(echo "$services" | tr ',' ' '); do
  case "$service" in
    vertex)
      add_role roles/aiplatform.viewer
      # Finds the regions that hold Agent Engines with Cloud Asset Inventory. Without it each
      # project is listed in us-central1 only, and engines elsewhere are missed.
      add_role roles/cloudasset.viewer ;;
    compute) add_role roles/compute.viewer ;;
    # container.viewer covers the Kubernetes reads inside each GKE cluster too, not Secrets.
    containers) add_role roles/run.viewer; add_role roles/container.viewer ;;
    *) die "unknown service: $service (vertex, compute or containers)" ;;
  esac
done
[ -n "$roles" ] || die "--services names none"
# Under an organization or folder the scan lists the projects there and turns the project
# numbers Cloud Asset Inventory returns into IDs.
if [ "$scope_kind" != project ]; then add_role roles/browser; fi
if $audit_logs; then add_role roles/logging.privateLogViewer; fi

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

if [ -n "$sa_project" ]; then
  if ! $dry_run && gcloud iam service-accounts describe "$sa_email" --project "$sa_project" --format=none 2>/dev/null; then
    echo "Using the existing $sa_email"
  else
    run gcloud iam service-accounts create "$sa_name" --project "$sa_project" \
      --display-name "Arthur discovery" \
      --description "Reads the services an Arthur discovery connection scans"
  fi
fi

# Enabling an API that is already on changes nothing.
case " $roles " in
  *" roles/cloudasset.viewer "*)
    [ -n "$sa_home" ] || die "$sa_email names no project: give --service-account-project"
    run gcloud services enable cloudasset.googleapis.com --project "$sa_home" ;;
esac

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
  [ ! -e "$key_file" ] || die "$key_file exists already; not overwriting it"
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
