output "account_name" {
  description = "Storage account name."
  value       = azurerm_storage_account.main.name
}

output "account_id" {
  description = "Storage account id."
  value       = azurerm_storage_account.main.id
}

output "dfs_endpoint" {
  description = "ADLS Gen2 endpoint the Spark jobs read and write."
  value       = azurerm_storage_account.main.primary_dfs_endpoint
}

output "containers" {
  description = "The medallion layers plus evidence and proof."
  value       = sort([for container in azurerm_storage_container.layers : container.name])
}
