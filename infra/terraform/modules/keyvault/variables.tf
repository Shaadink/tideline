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

variable "tenant_id" {
  description = "Entra ID tenant."
  type        = string
}

variable "subnet_id" {
  description = "Subnet the private endpoint is created in."
  type        = string
}

variable "private_dns_zone_id" {
  description = "Private DNS zone for Key Vault."
  type        = string
}

variable "principal_id" {
  description = "Managed identity principal granted secret and key access."
  type        = string
}

variable "deployer_principal_id" {
  description = "Object ID of the deploying user, granted Key Vault Administrator for provisioning."
  type        = string
}
