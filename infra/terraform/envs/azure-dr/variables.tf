variable "subscription_id" {
  description = "Azure subscription."
  type        = string
}

variable "tenant_id" {
  description = "Entra ID tenant."
  type        = string
}

variable "location" {
  description = "Second region, for the failover drill. A different EU region from prod."
  type        = string
  default     = "westeurope"
}

variable "environment" {
  description = "Environment name."
  type        = string
  default     = "dr"
}

variable "owner" {
  description = "Accountable owner."
  type        = string
  default     = "tideline"
}

variable "enabled" {
  description = "Create the DR cell. Off by default: the drill creates it, runs, and destroys it within one session, and nothing here should exist while nobody is watching."
  type        = bool
  default     = false
}

variable "log_retention_days" {
  description = "Log Analytics retention."
  type        = number
  default     = 30
}

variable "tags" {
  description = "Extra tags."
  type        = map(string)
  default     = {}
}
