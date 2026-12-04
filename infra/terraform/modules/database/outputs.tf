output "server_fqdn" {
  description = "Private FQDN of the server, or empty when switched off."
  value       = var.enabled ? azurerm_postgresql_flexible_server.main[0].fqdn : ""
}

output "database_name" {
  description = "Application database."
  value       = var.enabled ? azurerm_postgresql_flexible_server_database.tideline[0].name : ""
}

output "password_secret_name" {
  description = "Key Vault secret holding the admin password. The password itself is never an output."
  value       = var.enabled ? azurerm_key_vault_secret.admin_password[0].name : ""
}
