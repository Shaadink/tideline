variable "enabled" {
  description = "Create the namespace. Off by default: it bills by the hour whether or not anything is published."
  type        = bool
  default     = false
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

variable "principal_id" {
  description = "Managed identity principal granted data access."
  type        = string
}
