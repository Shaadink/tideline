output "identity_id" {
  description = "Resource id of the managed identity, for container app assignment."
  value       = azurerm_user_assigned_identity.main.id
}

output "principal_id" {
  description = "Principal id, for role assignments."
  value       = azurerm_user_assigned_identity.main.principal_id
}

output "client_id" {
  description = "Client id, for DefaultAzureCredential inside the apps."
  value       = azurerm_user_assigned_identity.main.client_id
}
