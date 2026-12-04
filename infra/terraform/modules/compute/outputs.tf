output "environment_id" {
  description = "Container Apps environment id."
  value       = azurerm_container_app_environment.main.id
}

output "api_url" {
  description = "Public URL of the API."
  value       = "https://${azurerm_container_app.api.ingress[0].fqdn}"
}

output "web_url" {
  description = "Public URL of the workbench."
  value       = "https://${azurerm_container_app.web.ingress[0].fqdn}"
}
