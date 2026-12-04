# PostgreSQL flexible server, burstable B1ms: the cheapest server that supports row-level security,
# which is how tenant isolation is enforced locally and in Azure (architecture rule 7).
#
# No high availability, no read replica, no geo-redundant backup - each is a multiple of the
# server's own price and none of them proves anything the chaos suite does not. Backups are the
# minimum 7 days, and the server is stopped between sessions by the ops runbook.

resource "random_password" "admin" {
  count = var.enabled ? 1 : 0

  length           = 32
  special          = true
  override_special = "-_=+"
}

resource "azurerm_postgresql_flexible_server" "main" {
  count = var.enabled ? 1 : 0

  name                = var.names.postgres_server
  resource_group_name = var.resource_group_name
  location            = var.location

  version    = "16"
  sku_name   = var.sku_name
  storage_mb = var.storage_mb

  administrator_login    = var.administrator_login
  administrator_password = random_password.admin[0].result

  backup_retention_days        = 7
  geo_redundant_backup_enabled = false
  zone                         = "1"

  delegated_subnet_id           = var.subnet_id
  private_dns_zone_id           = var.private_dns_zone_id
  public_network_access_enabled = false

  tags = var.names.tags

  lifecycle {
    # A password rotation is a Key Vault operation, not a server replacement.
    ignore_changes = [administrator_password, zone]
  }
}

resource "azurerm_postgresql_flexible_server_database" "tideline" {
  count = var.enabled ? 1 : 0

  name      = "tideline"
  server_id = azurerm_postgresql_flexible_server.main[0].id
  charset   = "UTF8"
  collation = "en_US.utf8"
}

resource "azurerm_postgresql_flexible_server_configuration" "rls" {
  count = var.enabled ? 1 : 0

  name      = "row_security"
  server_id = azurerm_postgresql_flexible_server.main[0].id
  value     = "on"
}

# The generated password goes straight into Key Vault. It is never an output of this module and
# never written to a tfvars file; the apps read it through their managed identity.
resource "azurerm_key_vault_secret" "admin_password" {
  count = var.enabled ? 1 : 0

  name         = "postgres-admin-password"
  value        = random_password.admin[0].result
  key_vault_id = var.key_vault_id

  content_type = "password"
  tags         = var.names.tags
}
