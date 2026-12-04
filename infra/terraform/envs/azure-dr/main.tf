# The disaster-recovery cell: the smallest thing that can prove a recovery.
#
# What it is for (feature C5 and the Day 9-10 game day): restore the Gold tables and the evidence
# container into a second region, start the API there, and measure how long it took. What it is
# deliberately not: a warm standby. A second always-on environment would double the bill to
# demonstrate something a timed restore demonstrates better, because a restore proves the backups
# are real and a warm copy only proves it was copied.
#
# Everything is behind `enabled`, default false: the drill brings the cell up, measures, writes the
# number into ops/game-days, and destroys it in the same session.

module "naming" {
  source = "../../modules/naming"

  environment = var.environment
  location    = var.location
  owner       = var.owner
  extra_tags  = var.tags
}

resource "azurerm_resource_group" "dr" {
  count = var.enabled ? 1 : 0

  name     = module.naming.resource_group
  location = var.location
  tags     = module.naming.tags
}

module "identity" {
  source = "../../modules/identity"
  count  = var.enabled ? 1 : 0

  resource_group_name = azurerm_resource_group.dr[0].name
  location            = var.location
  names               = module.naming
}

module "network" {
  source = "../../modules/network"
  count  = var.enabled ? 1 : 0

  resource_group_name = azurerm_resource_group.dr[0].name
  location            = var.location
  names               = module.naming
  # A different range from prod, so the two can be peered during the drill.
  address_space = "10.43.0.0/20"
}

module "observability" {
  source = "../../modules/observability"
  count  = var.enabled ? 1 : 0

  resource_group_name = azurerm_resource_group.dr[0].name
  location            = var.location
  names               = module.naming
  retention_days      = var.log_retention_days
  daily_quota_gb      = 0.1
}

module "storage" {
  source = "../../modules/storage"
  count  = var.enabled ? 1 : 0

  resource_group_name = azurerm_resource_group.dr[0].name
  location            = var.location
  names               = module.naming
  subnet_id           = module.network[0].private_endpoint_subnet_id
  private_dns_zone_id = module.network[0].blob_dns_zone_id
  principal_id        = module.identity[0].principal_id

  # Bronze is not replicated: it is reproducible from the source feeds, and replicating it would
  # cost more than re-ingesting it. Gold, evidence and proof are what a recovery needs.
  bronze_cool_days   = 1
  bronze_delete_days = 7
}
