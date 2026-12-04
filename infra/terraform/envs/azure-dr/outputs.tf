output "enabled" {
  description = "Whether the DR cell exists."
  value       = var.enabled
}

output "resource_group" {
  description = "DR resource group, or empty when the cell is off."
  value       = var.enabled ? azurerm_resource_group.dr[0].name : ""
}

output "storage_account" {
  description = "Restore target for Gold, evidence and proof."
  value       = var.enabled ? module.storage[0].account_name : ""
}

output "location" {
  description = "The second region."
  value       = var.location
}
