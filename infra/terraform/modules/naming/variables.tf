variable "environment" {
  description = "Environment name."
  type        = string
}

variable "location" {
  description = "Azure region, used in globally unique names."
  type        = string
}

variable "owner" {
  description = "Accountable owner, for the owner tag."
  type        = string
}

variable "extra_tags" {
  description = "Tags merged on top of the base set."
  type        = map(string)
  default     = {}
}
