variable "subscription_id" {
  description = "Subscription the budget applies to."
  type        = string
}

variable "resource_group_name" {
  description = "Resource group the action group lives in."
  type        = string
}

variable "names" {
  description = "Output of the naming module."
  type        = any
}

variable "budget_usd" {
  description = "Budget amount in USD."
  type        = number

  validation {
    condition     = var.budget_usd > 0 && var.budget_usd <= 180
    error_message = "budget_usd must be positive and may not exceed the 180 USD hard cap."
  }
}

variable "kill_switch_usd" {
  description = "Spend at which the kill-switch workflow deletes the environment."
  type        = number

  validation {
    condition     = var.kill_switch_usd > 0
    error_message = "kill_switch_usd must be positive."
  }
}

variable "contact_emails" {
  description = "Addresses the alerts go to. Supplied at apply time; never committed."
  type        = list(string)
  default     = []
  sensitive   = true
}

variable "start_date" {
  description = "Budget period start, first of a month in UTC."
  type        = string
  default     = "2026-12-01T00:00:00Z"
}

variable "end_date" {
  description = "Budget period end. After the credit expires."
  type        = string
  default     = "2027-01-01T00:00:00Z"
}
