output "key_vault_id" {
  description = "Key Vault id."
  value       = azurerm_key_vault.main.id
}

output "vault_uri" {
  description = "Vault URI the apps read from."
  value       = azurerm_key_vault.main.vault_uri
}

output "master_key_id" {
  description = "Versionless id of the tenant master key."
  value       = azurerm_key_vault_key.master.versionless_id
}
