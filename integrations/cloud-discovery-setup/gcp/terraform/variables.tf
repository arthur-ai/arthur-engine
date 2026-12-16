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
}

variable "service_account_email" {
  description = "An existing service account to grant, such as the engine's workload identity. Set this or create_service_account_in_project."
  type        = string
  default     = null
  validation {
    condition     = (var.service_account_email == null) != (var.create_service_account_in_project == null)
    error_message = "Set exactly one of service_account_email and create_service_account_in_project."
  }
}

variable "create_service_account_in_project" {
  description = "A project to create the service account in. Set this or service_account_email."
  type        = string
  default     = null
}

variable "service_account_project" {
  description = "The project the service account belongs to, where the Cloud Asset API is enabled. Only for an account whose email names no project."
  type        = string
  default     = null
}

variable "service_account_name" {
  description = "The account_id of the service account created."
  type        = string
  default     = "arthur-discovery"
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
