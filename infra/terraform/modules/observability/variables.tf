variable "resource_group_name" {
  description = "Resource group."
  type        = string
}

variable "location" {
  description = "Azure region."
  type        = string
}

variable "names" {
  description = "Output of the naming module."
  type        = any
}

variable "retention_days" {
  description = "Retention in days. Beyond 30 is billed."
  type        = number
  default     = 30
}

variable "daily_quota_gb" {
  description = "Daily ingestion cap in GB. A cap is how a log bill stays a known number."
  type        = number
  default     = 0.2
}
