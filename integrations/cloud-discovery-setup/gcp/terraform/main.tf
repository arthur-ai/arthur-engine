# Grants a service account what an Arthur Google Cloud discovery connection reads with, at
# the scope the connection names. The same grants as ../arthur-discovery-gcp.sh: both read
# ../roles.txt, so a source other than a checkout of this repository (a git URL is one) must
# carry the gcp/ folder whole.
#
# Only Google's predefined viewer roles, each added as a member binding, so nothing else on
# the scope's IAM policy is touched.

terraform {
  required_version = ">= 1.9" # validations that read other variables
  required_providers {
    google = {
      source  = "hashicorp/google"
      version = ">= 5.0, < 9"
    }
  }
}

locals {
  # Each line of roles.txt that is not a comment: when the grant applies, then the role.
  role_lines = [
    for line in split("\n", file("${path.module}/../roles.txt")) : regexall("\\S+", line)
    if trimspace(line) != "" && !startswith(trimspace(line), "#")
  ]
  applies = concat(
    tolist(var.services),
    var.scope_type == "project" ? [] : ["hierarchy"],
    var.audit_log_callers ? ["audit-log-callers"] : [],
  )
  roles = toset([for line in local.role_lines : line[1] if contains(local.applies, line[0])])

  email  = var.create_service_account_in_project != null ? google_service_account.discovery[0].email : var.service_account_email
  member = "serviceAccount:${local.email}"

  grants = { for pair in setproduct(var.scope_ids, local.roles) : "${pair[0]}/${pair[1]}" => {
    id   = pair[0]
    role = pair[1]
  } }

  # Cloud Asset Inventory and Resource Manager charge their calls to the service account's own
  # project, so their APIs are enabled there. The email names it: PROJECT_ID in
  # NAME@PROJECT_ID.iam (NAME@PROJECT.DOMAIN.iam for a domain-scoped project) and
  # PROJECT_ID@appspot, the project number in NUMBER-compute@developer (Compute Engine's default
  # account). service_account_project is only for an email that names none. A created
  # account's project is known before the account exists, so it is not parsed.
  given        = coalesce(var.service_account_email, "@")
  email_local  = split("@", local.given)[0]
  email_domain = split("@", local.given)[1]
  iam_project  = trimsuffix(local.email_domain, ".iam.gserviceaccount.com")
  named_project = var.create_service_account_in_project != null ? var.create_service_account_in_project : (
    endswith(local.email_domain, ".iam.gserviceaccount.com") ? (
      # Project IDs hold no dots, so one here is a domain-scoped project's.
      strcontains(local.iam_project, ".") ? "${join(".", slice(split(".", local.iam_project), 1, length(split(".", local.iam_project))))}:${split(".", local.iam_project)[0]}" : local.iam_project
    ) :
    local.email_domain == "appspot.gserviceaccount.com" ? local.email_local :
    local.email_domain == "developer.gserviceaccount.com" && endswith(local.email_local, "-compute") ? trimsuffix(local.email_local, "-compute") :
    null
  )
  # Null when the email names no project and none is given: an error only when an API needs it.
  home_project = local.named_project != null ? local.named_project : var.service_account_project

  # Cloud Asset Inventory for Vertex AI; Resource Manager to list the projects under an
  # organization or folder.
  apis = toset(concat(
    contains(var.services, "vertex") ? ["cloudasset.googleapis.com"] : [],
    var.scope_type == "project" ? [] : ["cloudresourcemanager.googleapis.com"],
  ))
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

resource "google_project_service" "discovery" {
  for_each = local.apis
  lifecycle {
    precondition {
      condition     = local.named_project == null || var.service_account_project == null
      error_message = "service_account_project is only for a service account whose email names no project."
    }
    precondition {
      condition     = local.home_project != null
      error_message = "The service account's email names no project: set service_account_project, where ${each.key} is enabled."
    }
  }
  project            = local.home_project
  service            = each.key
  disable_on_destroy = false
}
