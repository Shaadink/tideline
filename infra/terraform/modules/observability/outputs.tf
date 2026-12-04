output "workspace_id" {
  description = "Workspace resource id."
  value       = azurerm_log_analytics_workspace.main.id
}

output "workspace_customer_id" {
  description = "Workspace id used by agents and the OTel collector."
  value       = azurerm_log_analytics_workspace.main.workspace_id
}

output "daily_quota_gb" {
  description = "The cap in force, so the FinOps check can assert it."
  value       = azurerm_log_analytics_workspace.main.daily_quota_gb
}
