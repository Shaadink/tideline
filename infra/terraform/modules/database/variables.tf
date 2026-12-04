variable "enabled" {
  description = "Create the server."
  type        = bool
  default     = true
}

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

variable "subnet_id" {
  description = "Subnet delegated to the flexible server."
  type        = string
}

variable "private_dns_zone_id" {
  description = "Private DNS zone for PostgreSQL."
  type        = string
}

variable "key_vault_id" {
  description = "Key Vault the generated admin password is written to."
  type        = string
}

variable "administrator_login" {
  description = "Administrator login name."
  type        = string
  default     = "tideline_admin"
}

variable "sku_name" {
  description = "Server SKU. Burstable B1ms; anything larger is outside the cap."
  type        = string
  default     = "B_Standard_B1ms"

  validation {
    condition     = startswith(var.sku_name, "B_")
    error_message = "only burstable (B_) SKUs are within the cost cap."
  }
}

variable "storage_mb" {
  description = "Storage in MB. 32 GB is the minimum."
  type        = number
  default     = 32768
}
