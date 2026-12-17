variable "scope_type" {
  description = "What the connection reads: organization, folder or project."
  type        = string
  validation {
    condition     = contains(["organization", "folder", "project"], var.scope_type)
    error_message = "scope_type is organization, folder or project."
  }
}

variable "scope_ids" {
  description = "The organization's number, folder numbers, or project IDs (not numbers), as the connection names them."
  type        = set(string)
  validation {
    condition     = length(var.scope_ids) > 0
    error_message = "scope_ids names at least one ID."
  }
  validation {
    condition     = var.scope_type != "organization" || length(var.scope_ids) == 1
    error_message = "An organization scope names one organization."
  }
  validation {
    condition = alltrue([for id in var.scope_ids : (
      var.scope_type == "project"
      # A project ID, as the engine reads one: domain-scoped (example.com:my-app) or not.
      ? can(regex("^([a-z0-9.-]+:)?[a-z][a-z0-9-]{4,28}[a-z0-9]$", id))
      : can(regex("^[0-9]+$", id))
    )])
    error_message = "Organization and folder IDs are numbers; project IDs are IDs, not numbers."
  }
}

variable "service_account_email" {
  description = "An existing service account to grant, such as the engine's workload identity. Set this or create_service_account_in_project."
  type        = string
  default     = null
  validation {
    condition     = (var.service_account_email == null) != (var.create_service_account_in_project == null)
    error_message = "Set exactly one of service_account_email and create_service_account_in_project."
  }
  validation {
    # Created accounts, and Google's Compute Engine and App Engine default accounts.
    condition     = var.service_account_email == null || can(regex("^[^@[:space:]]+@([a-z][a-z0-9.-]+\\.iam|developer|appspot)\\.gserviceaccount\\.com$", var.service_account_email))
    error_message = "service_account_email is a service account's email."
  }
}

variable "create_service_account_in_project" {
  description = "A project to create the service account in. Set this or service_account_email."
  type        = string
  default     = null
  validation {
    condition     = var.create_service_account_in_project == null || can(regex("^([a-z0-9.-]+:)?[a-z][a-z0-9-]{4,28}[a-z0-9]$", var.create_service_account_in_project))
    error_message = "create_service_account_in_project is a project ID, not a number."
  }
}

variable "service_account_project" {
  description = "The project the service account belongs to, where the Cloud Asset and Resource Manager APIs are enabled. Only for an account whose email names no project."
  type        = string
  default     = null
  validation {
    condition     = var.service_account_project == null || can(regex("^(([a-z0-9.-]+:)?[a-z][a-z0-9-]{4,28}[a-z0-9]|[0-9]+)$", var.service_account_project))
    error_message = "service_account_project is a project ID or number."
  }
}

variable "service_account_name" {
  description = "The account_id of the service account created."
  type        = string
  default     = "arthur-discovery"
  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{4,28}[a-z0-9]$", var.service_account_name))
    error_message = "service_account_name is 6 to 30 lowercase letters, digits and hyphens, starting with a letter."
  }
}

variable "services" {
  description = "The services the connection scans: vertex, compute, containers."
  type        = set(string)
  default     = ["vertex", "compute", "containers"]
  validation {
    condition     = length(var.services) > 0 && alltrue([for s in var.services : contains(["vertex", "compute", "containers"], s)])
    error_message = "services are vertex, compute and containers."
  }
}

variable "audit_log_callers" {
  description = "Also grant roles/logging.privateLogViewer, to find workloads that call Vertex AI models. Data Access audit logs for aiplatform.googleapis.com must be on as well."
  type        = bool
  default     = false
}
