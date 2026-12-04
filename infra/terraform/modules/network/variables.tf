variable "resource_group_name" {
  description = "Resource group everything is created in."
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

variable "address_space" {
  description = "VNet address space. A /20 is ample for three subnets and leaves room for the DR cell."
  type        = string
  default     = "10.42.0.0/20"
}
