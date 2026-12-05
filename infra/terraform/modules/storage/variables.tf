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
  description = "Subnet the private endpoint is created in."
  type        = string
}

variable "private_dns_zone_id" {
  description = "Private DNS zone for blob storage."
  type        = string
}

variable "principal_id" {
  description = "Managed identity principal granted data access."
  type        = string
}

variable "deployer_principal_id" {
  description = "Object ID of the deploying user for storage data access during provisioning."
  type        = string
}

variable "bronze_cool_days" {
  description = "Days before Bronze moves to the cool tier."
  type        = number
  default     = 30
}

variable "bronze_delete_days" {
  description = "Days before Bronze is deleted. Bronze is immutable and nothing reads it after this."
  type        = number
  default     = 90
}
