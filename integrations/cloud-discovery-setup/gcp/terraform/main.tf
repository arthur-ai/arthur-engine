# Grants a service account what an Arthur Google Cloud discovery connection reads with, at
# the scope the connection names. The same grants as ../arthur-discovery-gcp.sh.
#
# Only Google's predefined viewer roles, each added as a member binding, so nothing else on
# the scope's IAM policy is touched.

terraform {
  required_version = ">= 1.9" # validations that read other variables
  required_providers {
    google = {
      source  = "hashicorp/google"
      version = ">= 5.0"
    }
  }
}

locals {
  service_roles = {
    vertex = [
      "roles/aiplatform.viewer",
      # Finds the regions that hold Agent Engines; without it each project is listed in
      # us-central1 only.
      "roles/cloudasset.viewer",
    ]
    compute = ["roles/compute.viewer"]
    # container.viewer covers the Kubernetes reads inside each GKE cluster too, not Secrets.
    containers = ["roles/run.viewer", "roles/container.viewer"]
  }

  roles = toset(concat(
    flatten([for service in var.services : local.service_roles[service]]),
    var.scope_type == "project" ? [] : ["roles/browser"],
    var.audit_log_callers ? ["roles/logging.privateLogViewer"] : [],
  ))

  email  = var.create_service_account_in_project != null ? google_service_account.discovery[0].email : var.service_account_email
  member = "serviceAccount:${local.email}"

  grants = { for pair in setproduct(var.scope_ids, local.roles) : "${pair[0]}/${pair[1]}" => {
    id   = pair[0]
    role = pair[1]
  } }

  # Cloud Asset Inventory charges its quota to the service account's own project, so the API
  # is enabled there. The email names it: PROJECT_ID in NAME@PROJECT_ID.iam and
  # PROJECT_ID@appspot, the project number in NUMBER-compute@developer (Compute Engine's default
  # account). service_account_project is only for an email that names none.
  email_local  = split("@", local.email)[0]
  email_domain = split("@", local.email)[1]
  named_project = (
    endswith(local.email_domain, ".iam.gserviceaccount.com") ? trimsuffix(local.email_domain, ".iam.gserviceaccount.com") :
    local.email_domain == "appspot.gserviceaccount.com" ? local.email_local :
    local.email_domain == "developer.gserviceaccount.com" && endswith(local.email_local, "-compute") ? trimsuffix(local.email_local, "-compute") :
    null
  )
  home_project = coalesce(local.named_project, var.service_account_project)
}

resource "google_service_account" "discovery" {
  count        = var.create_service_account_in_project != null ? 1 : 0
  project      = var.create_service_account_in_project
  account_id   = var.service_account_name
  display_name = "Arthur discovery"
  description  = "Reads the services an Arthur discovery connection scans"
}

resource "google_organization_iam_member" "discovery" {
  for_each = var.scope_type == "organization" ? local.grants : {}
  org_id   = each.value.id
  role     = each.value.role
  member   = local.member
}

resource "google_folder_iam_member" "discovery" {
  for_each = var.scope_type == "folder" ? local.grants : {}
  folder   = "folders/${each.value.id}"
  role     = each.value.role
  member   = local.member
}

resource "google_project_iam_member" "discovery" {
  for_each = var.scope_type == "project" ? local.grants : {}
  project  = each.value.id
  role     = each.value.role
  member   = local.member
}

resource "google_project_service" "cloudasset" {
  count = contains(var.services, "vertex") ? 1 : 0
  lifecycle {
    precondition {
      condition     = local.named_project == null || var.service_account_project == null
      error_message = "service_account_project is only for a service account whose email names no project."
    }
  }
  project            = local.home_project
  service            = "cloudasset.googleapis.com"
  disable_on_destroy = false
}
