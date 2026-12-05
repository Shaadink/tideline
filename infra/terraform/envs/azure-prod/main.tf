# The whole environment. Every module here creates free or consumption-priced resources except
# messaging and the database, which are behind switches, and every one of them is named in
# infra/terraform/COSTS.md with what it is expected to cost.
#
# Nothing in this directory is ever applied unattended: `terraform apply` creates resources that
# spend the owner's credit, so it runs only with the owner watching (D-051).

module "naming" {
  source = "../../modules/naming"

  environment = var.environment
  location    = var.location
  owner       = var.owner
  extra_tags  = var.tags
}

resource "azurerm_resource_group" "main" {
  name     = module.naming.resource_group
  location = var.location
  tags     = module.naming.tags
}

module "identity" {
  source = "../../modules/identity"

  resource_group_name = azurerm_resource_group.main.name
  location            = var.location
  names               = module.naming
}

module "network" {
  source = "../../modules/network"

  resource_group_name = azurerm_resource_group.main.name
  location            = var.location
  names               = module.naming
}

module "observability" {
  source = "../../modules/observability"

  resource_group_name = azurerm_resource_group.main.name
  location            = var.location
  names               = module.naming
  retention_days      = var.log_retention_days
  daily_quota_gb      = var.log_daily_quota_gb
}

module "storage" {
  source = "../../modules/storage"

  resource_group_name = azurerm_resource_group.main.name
  location            = var.location
  names               = module.naming
  subnet_id           = module.network.private_endpoint_subnet_id
  private_dns_zone_id = module.network.blob_dns_zone_id
  principal_id          = module.identity.principal_id
  deployer_principal_id = var.deployer_principal_id
}

module "keyvault" {
  source = "../../modules/keyvault"

  resource_group_name = azurerm_resource_group.main.name
  location            = var.location
  names               = module.naming
  tenant_id           = var.tenant_id
  subnet_id           = module.network.private_endpoint_subnet_id
  private_dns_zone_id = module.network.vault_dns_zone_id
  principal_id          = module.identity.principal_id
  deployer_principal_id = var.deployer_principal_id
}

module "messaging" {
  source = "../../modules/messaging"

  enabled             = var.enable_messaging
  resource_group_name = azurerm_resource_group.main.name
  location            = var.location
  names               = module.naming
  principal_id        = module.identity.principal_id
}

module "database" {
  source = "../../modules/database"

  enabled             = var.enable_database
  resource_group_name = azurerm_resource_group.main.name
  location            = var.location
  names               = module.naming
  subnet_id           = module.network.data_subnet_id
  private_dns_zone_id = module.network.postgres_dns_zone_id
  key_vault_id        = module.keyvault.key_vault_id
}

module "compute" {
  source = "../../modules/compute"

  resource_group_name        = azurerm_resource_group.main.name
  location                   = var.location
  names                      = module.naming
  subnet_id                  = module.network.apps_subnet_id
  log_analytics_workspace_id = module.observability.workspace_id
  identity_id                = module.identity.identity_id
  api_image                  = var.api_image
  web_image                  = var.web_image
  storage_account_name       = module.storage.account_name
  key_vault_uri              = module.keyvault.vault_uri
  eventhub_namespace         = module.messaging.namespace_fqdn
}

module "budget" {
  source = "../../modules/budget"

  subscription_id = var.subscription_id
  names           = module.naming

  resource_group_name = azurerm_resource_group.main.name
  budget_usd          = var.budget_usd
  kill_switch_usd     = var.kill_switch_usd
  contact_emails      = var.budget_contact_emails
}
