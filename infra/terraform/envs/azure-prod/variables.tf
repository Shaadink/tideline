variable "subscription_id" {
  description = "Azure subscription the environment is created in."
  type        = string
}

variable "tenant_id" {
  description = "Entra ID tenant the subscription belongs to."
  type        = string
}

variable "location" {
  description = "Primary Azure region."
  type        = string
  default     = "northeurope"
}

variable "environment" {
  description = "Environment name, used in every resource name and tag."
  type        = string
  default     = "prod"

  validation {
    condition     = contains(["prod", "dr", "rehearsal"], var.environment)
    error_message = "environment must be prod, dr or rehearsal."
  }
}

variable "owner" {
  description = "Who is accountable for the spend. Appears in the owner tag."
  type        = string
  default     = "tideline"
}

variable "budget_usd" {
  description = "Hard cap for the subscription budget in USD. The credit is 199.83 and the cap is 180."
  type        = number
  default     = 180

  validation {
    condition     = var.budget_usd > 0 && var.budget_usd <= 180
    error_message = "budget_usd must be positive and may not exceed the 180 USD hard cap."
  }
}

variable "kill_switch_usd" {
  description = "Spend at which the kill-switch workflow deletes the environment."
  type        = number
  default     = 170

  validation {
    condition     = var.kill_switch_usd > 0
    error_message = "kill_switch_usd must be positive."
  }
}

variable "budget_contact_emails" {
  description = "Addresses the budget alerts go to. Supplied at apply time; never committed."
  type        = list(string)
  default     = []
  sensitive   = true
}

variable "enable_messaging" {
  description = "Create the Event Hubs namespace. The only always-on billable resource here, so it is a switch: locally and in the recorded demo, Redpanda in a container does the same job for nothing."
  type        = bool
  default     = false
}

variable "enable_database" {
  description = "Create the PostgreSQL flexible server. Burstable B1ms, stopped when idle."
  type        = bool
  default     = true
}

variable "log_retention_days" {
  description = "Log Analytics retention. 30 days is the free tier; longer is billed."
  type        = number
  default     = 30

  validation {
    condition     = var.log_retention_days >= 7 && var.log_retention_days <= 30
    error_message = "log_retention_days must be between 7 and 30: beyond 30 days is billed."
  }
}

variable "log_daily_quota_gb" {
  description = "Daily ingestion cap in GB. A cap is how a log bill stays a known number."
  type        = number
  default     = 0.2
}

variable "api_image" {
  description = "Container image for the API. Tag, never latest: a rollback has to be a known artefact."
  type        = string
  default     = "mcr.microsoft.com/k8se/quickstart:latest"
}

variable "web_image" {
  description = "Container image for the workbench."
  type        = string
  default     = "mcr.microsoft.com/k8se/quickstart:latest"
}

variable "deployer_principal_id" {
  description = "Object ID of the deploying user for Key Vault admin access during provisioning."
  type        = string
}

variable "tags" {
  description = "Extra tags merged into every resource."
  type        = map(string)
  default     = {}
}
