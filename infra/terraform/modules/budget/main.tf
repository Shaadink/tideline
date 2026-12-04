# The cost guard: a subscription budget with alerts, and the threshold the kill switch reads.
#
# The credit is 199.83 USD and expires on 14 Dec. The budget is 180, alerts fire at 50, 80 and 90
# per cent of it, and a forecast breach alerts as well, because a forecast is the only warning that
# arrives before the money is gone.
#
# Terraform does not delete anything by itself. The kill switch is
# .github/workflows/killswitch.yml, which reads actual spend from Cost Management and deletes the
# resource group when it passes kill_switch_usd. That split is deliberate: infrastructure that can
# destroy itself from inside its own state is a single bug away from destroying itself at the wrong
# moment.

resource "azurerm_monitor_action_group" "budget" {
  name                = "${var.names.prefix}-ag-budget"
  resource_group_name = var.resource_group_name
  short_name          = "tdlbudget"
  tags                = var.names.tags

  dynamic "email_receiver" {
    for_each = var.contact_emails

    content {
      name                    = "owner-${email_receiver.key}"
      email_address           = email_receiver.value
      use_common_alert_schema = true
    }
  }
}

resource "azurerm_consumption_budget_subscription" "main" {
  name            = "${var.names.prefix}-budget"
  subscription_id = "/subscriptions/${var.subscription_id}"

  amount     = var.budget_usd
  time_grain = "Monthly"

  time_period {
    start_date = var.start_date
    end_date   = var.end_date
  }

  notification {
    enabled        = true
    threshold      = 50
    operator       = "GreaterThan"
    threshold_type = "Actual"
    contact_groups = [azurerm_monitor_action_group.budget.id]
    contact_emails = var.contact_emails
  }

  notification {
    enabled        = true
    threshold      = 80
    operator       = "GreaterThan"
    threshold_type = "Actual"
    contact_groups = [azurerm_monitor_action_group.budget.id]
    contact_emails = var.contact_emails
  }

  notification {
    enabled        = true
    threshold      = 90
    operator       = "GreaterThan"
    threshold_type = "Actual"
    contact_groups = [azurerm_monitor_action_group.budget.id]
    contact_emails = var.contact_emails
  }

  notification {
    # The only alert that can arrive in time to act on.
    enabled        = true
    threshold      = 100
    operator       = "GreaterThan"
    threshold_type = "Forecasted"
    contact_groups = [azurerm_monitor_action_group.budget.id]
    contact_emails = var.contact_emails
  }
}
