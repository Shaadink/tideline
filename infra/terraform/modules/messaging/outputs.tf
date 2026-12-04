output "namespace_fqdn" {
  description = "Kafka bootstrap host, or empty when messaging is switched off."
  value       = var.enabled ? "${var.names.eventhub_namespace}.servicebus.windows.net:9093" : ""
}

output "namespace_id" {
  description = "Namespace id, or empty when switched off."
  value       = var.enabled ? azurerm_eventhub_namespace.main[0].id : ""
}

output "topics" {
  description = "The hubs created."
  value       = var.enabled ? sort(keys(local.hubs)) : []
}
