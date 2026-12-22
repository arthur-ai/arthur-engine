output "service_account_email" {
  description = "The service account the connection reads with."
  value       = local.email
}

output "roles" {
  description = "The roles granted on each scope ID."
  value       = sort(tolist(local.roles))
}

