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
  description = "Subnet delegated to the Container Apps environment."
  type        = string
}

variable "log_analytics_workspace_id" {
  description = "Workspace the environment sends logs to."
  type        = string
}

variable "identity_id" {
  description = "User-assigned managed identity the API runs as."
  type        = string
}

variable "api_image" {
  description = "API container image, tagged."
  type        = string
}

variable "web_image" {
  description = "Workbench container image, tagged."
  type        = string
}

variable "storage_account_name" {
  description = "Storage account the app reads and writes."
  type        = string
}

variable "key_vault_uri" {
  description = "Key Vault URI secrets are read from."
  type        = string
}

variable "eventhub_namespace" {
  description = "Kafka bootstrap host, empty when messaging is off."
  type        = string
  default     = ""
}
