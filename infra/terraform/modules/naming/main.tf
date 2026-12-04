# Names and tags, computed once. Azure naming rules differ per service - storage accounts allow
# only lower-case letters and digits, 24 characters - so the rules live here rather than in every
# module, and a rename is one diff.

locals {
  prefix = "tdl-${var.environment}"
  # Storage and Key Vault names are globally unique and alphanumeric only.
  compact = replace("tdl${var.environment}${var.location}", "-", "")

  base_tags = {
    project     = "tideline"
    environment = var.environment
    owner       = var.owner
    managed_by  = "terraform"
    # Read by the Day 12 teardown and by the orphan check: anything without it was not created here.
    tideline    = "true"
  }
}

output "prefix" {
  description = "Prefix for hyphen-friendly resource names."
  value       = local.prefix
}

output "resource_group" {
  description = "The single resource group name."
  value       = "${local.prefix}-rg"
}

output "storage_account" {
  description = "Globally unique, alphanumeric, at most 24 characters."
  value       = substr(local.compact, 0, 24)
}

output "key_vault" {
  description = "Globally unique, at most 24 characters."
  value       = substr("${local.compact}kv", 0, 24)
}

output "eventhub_namespace" {
  description = "Globally unique Event Hubs namespace name."
  value       = "${local.prefix}-ehns"
}

output "postgres_server" {
  description = "Globally unique PostgreSQL flexible server name."
  value       = "${local.prefix}-pg"
}

output "container_app_environment" {
  description = "Container Apps environment name."
  value       = "${local.prefix}-cae"
}

output "log_analytics_workspace" {
  description = "Log Analytics workspace name."
  value       = "${local.prefix}-law"
}

output "vnet" {
  description = "Virtual network name."
  value       = "${local.prefix}-vnet"
}

output "identity" {
  description = "User-assigned managed identity name."
  value       = "${local.prefix}-id"
}

output "tags" {
  description = "Tags every resource carries."
  value       = merge(local.base_tags, var.extra_tags)
}
