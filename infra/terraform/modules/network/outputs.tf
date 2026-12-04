output "vnet_id" {
  description = "Virtual network id."
  value       = azurerm_virtual_network.main.id
}

output "apps_subnet_id" {
  description = "Subnet delegated to Container Apps."
  value       = azurerm_subnet.apps.id
}

output "data_subnet_id" {
  description = "Subnet delegated to PostgreSQL flexible server."
  value       = azurerm_subnet.data.id
}

output "private_endpoint_subnet_id" {
  description = "Subnet holding the private endpoints."
  value       = azurerm_subnet.private_endpoints.id
}

output "blob_dns_zone_id" {
  description = "Private DNS zone for blob storage."
  value       = azurerm_private_dns_zone.zones["blob"].id
}

output "vault_dns_zone_id" {
  description = "Private DNS zone for Key Vault."
  value       = azurerm_private_dns_zone.zones["vault"].id
}

output "postgres_dns_zone_id" {
  description = "Private DNS zone for PostgreSQL."
  value       = azurerm_private_dns_zone.zones["postgres"].id
}
