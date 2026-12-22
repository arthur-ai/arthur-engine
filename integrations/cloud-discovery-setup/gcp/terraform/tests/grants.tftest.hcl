# `terraform test` from gcp/terraform. A mocked provider: no credentials, no network, nothing
# created. What is asserted is what this module decides: which roles, on which scope, for which
# member, and which APIs in which project.

mock_provider "google" {
  mock_resource "google_service_account" {
    defaults = {
      email = "arthur-discovery@host-proj-1.iam.gserviceaccount.com"
    }
  }
}

run "an_organization_with_a_new_account" {
  command = plan

  variables {
    scope_type                        = "organization"
    scope_ids                         = ["123456789012"]
    create_service_account_in_project = "host-proj-1"
  }

  assert {
    condition = toset(keys(google_organization_iam_member.discovery)) == toset([
      for role in ["aiplatform.viewer", "cloudasset.viewer", "compute.viewer", "run.viewer", "container.viewer", "browser"] :
      "123456789012/roles/${role}"
    ])
    error_message = "Expected each service's roles and roles/browser on the organization."
  }
  assert {
    condition     = length(google_folder_iam_member.discovery) == 0 && length(google_project_iam_member.discovery) == 0
    error_message = "An organization scope granted on folders or projects."
  }
  assert {
    condition     = toset(keys(google_project_service.discovery)) == toset(["cloudasset.googleapis.com", "cloudresourcemanager.googleapis.com"])
    error_message = "Expected the Cloud Asset and Resource Manager APIs."
  }
  assert {
    condition     = alltrue([for s in google_project_service.discovery : s.project == "host-proj-1" && !s.disable_on_destroy])
    error_message = "The APIs are not enabled in the account's own project, or are disabled on destroy."
  }
}

run "projects_with_an_existing_account_compute_only" {
  command = plan

  variables {
    scope_type            = "project"
    scope_ids             = ["prod-apps-1", "example.com:data-app"]
    service_account_email = "engine@infra-proj-9.iam.gserviceaccount.com"
    services              = ["compute"]
    audit_log_callers     = true
  }

  assert {
    condition = toset(keys(google_project_iam_member.discovery)) == toset([
      "prod-apps-1/roles/compute.viewer", "prod-apps-1/roles/logging.privateLogViewer",
      "example.com:data-app/roles/compute.viewer", "example.com:data-app/roles/logging.privateLogViewer",
    ])
    error_message = "Expected compute.viewer and privateLogViewer on each project, and nothing else."
  }
  assert {
    condition     = alltrue([for m in google_project_iam_member.discovery : m.member == "serviceAccount:engine@infra-proj-9.iam.gserviceaccount.com"])
    error_message = "A grant is not to the account given."
  }
  assert {
    condition     = length(google_project_service.discovery) == 0 && length(google_service_account.discovery) == 0
    error_message = "Compute Engine on named projects needs no API and no new account."
  }
}

run "an_email_naming_no_project_scanning_compute_only" {
  command = plan

  variables {
    scope_type            = "project"
    scope_ids             = ["prod-apps-1"]
    service_account_email = "odd-name@developer.gserviceaccount.com"
    services              = ["compute"]
  }

  assert {
    condition     = length(google_project_iam_member.discovery) == 1 && length(google_project_service.discovery) == 0
    error_message = "Expected one grant and no API, with no project to enable one in."
  }
}

run "a_compute_engine_default_account_names_its_project" {
  command = plan

  variables {
    scope_type            = "folder"
    scope_ids             = ["111111111111"]
    service_account_email = "123456789012-compute@developer.gserviceaccount.com"
  }

  assert {
    condition     = alltrue([for s in google_project_service.discovery : s.project == "123456789012"])
    error_message = "The Compute Engine default account's project number was not used."
  }
  assert {
    condition     = google_folder_iam_member.discovery["111111111111/roles/browser"].folder == "folders/111111111111"
    error_message = "A folder grant is not on the folder."
  }
}

run "a_domain_scoped_account" {
  command = plan

  variables {
    scope_type            = "organization"
    scope_ids             = ["123456789012"]
    service_account_email = "engine@infra.example.com.iam.gserviceaccount.com"
  }

  assert {
    condition     = alltrue([for s in google_project_service.discovery : s.project == "example.com:infra"])
    error_message = "A domain-scoped account's project was not read from its email."
  }
}

run "an_email_naming_no_project_scanning_vertex_is_refused" {
  command = plan

  variables {
    scope_type            = "project"
    scope_ids             = ["prod-apps-1"]
    service_account_email = "odd-name@developer.gserviceaccount.com"
  }

  expect_failures = [google_project_service.discovery]
}

run "service_account_project_is_refused_for_an_email_naming_one" {
  command = plan

  variables {
    scope_type              = "project"
    scope_ids               = ["prod-apps-1"]
    service_account_email   = "engine@infra-proj-9.iam.gserviceaccount.com"
    service_account_project = "billing-proj-1"
  }

  expect_failures = [google_project_service.discovery]
}

run "two_organizations_are_refused" {
  command = plan

  variables {
    scope_type            = "organization"
    scope_ids             = ["1", "2"]
    service_account_email = "engine@infra-proj-9.iam.gserviceaccount.com"
  }

  expect_failures = [var.scope_ids]
}

run "a_project_number_is_refused" {
  command = plan

  variables {
    scope_type            = "project"
    scope_ids             = ["123456"]
    service_account_email = "engine@infra-proj-9.iam.gserviceaccount.com"
  }

  expect_failures = [var.scope_ids]
}

run "an_email_that_is_not_a_service_account_is_refused" {
  command = plan

  variables {
    scope_type            = "project"
    scope_ids             = ["prod-apps-1"]
    service_account_email = "someone@example.com"
  }

  expect_failures = [var.service_account_email]
}
