output "resource_group" {
  description = "The one resource group everything lives in, so the teardown is a single delete."
  value       = azurerm_resource_group.main.name
}

output "api_url" {
  description = "Public URL of the API container app."
  value       = module.compute.api_url
}

output "workbench_url" {
  description = "Public URL of the investigator workbench."
  value       = module.compute.web_url
}

output "storage_account" {
  description = "ADLS Gen2 account holding bronze, silver, gold and evidence."
  value       = module.storage.account_name
}

output "eventhub_namespace" {
  description = "Kafka endpoint, empty when messaging is switched off."
  value       = module.messaging.namespace_fqdn
}

output "key_vault_uri" {
  description = "Key Vault URI the apps read secrets from through their managed identity."
  value       = module.keyvault.vault_uri
}

output "budget_name" {
  description = "Subscription budget guarding the credit."
  value       = module.budget.budget_name
}

output "kill_switch_threshold_usd" {
  description = "Spend at which the kill-switch workflow deletes this environment."
  value       = module.budget.kill_switch_usd
}

output "cost_guard" {
  description = "Everything the FinOps check needs in one object."
  value = {
    budget_usd      = module.budget.budget_usd
    kill_switch_usd = module.budget.kill_switch_usd
    messaging       = var.enable_messaging
    database        = var.enable_database
    log_quota_gb    = var.log_daily_quota_gb
  }
}
