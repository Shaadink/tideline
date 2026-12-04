output "budget_name" {
  description = "Budget name."
  value       = azurerm_consumption_budget_subscription.main.name
}

output "budget_usd" {
  description = "The cap in force."
  value       = azurerm_consumption_budget_subscription.main.amount
}

output "kill_switch_usd" {
  description = "Threshold the kill-switch workflow reads. Terraform never deletes anything itself."
  value       = var.kill_switch_usd
}

output "action_group_id" {
  description = "Action group the notifications use."
  value       = azurerm_monitor_action_group.budget.id
}
