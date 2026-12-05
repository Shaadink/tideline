# Key Vault, standard SKU, RBAC rather than access policies.
#
# Purge protection is off on purpose: it cannot be disabled once enabled, and a vault that
# survives its own resource group would outlive the credit it was paid for. Soft delete is kept at
# the seven-day minimum so an accidental delete during the proof run is recoverable, and the
# provider purges the vault on destroy (see envs/azure-prod/providers.tf).

resource "azurerm_key_vault" "main" {
  name                = var.names.key_vault
  resource_group_name = var.resource_group_name
  location            = var.location
  tenant_id           = var.tenant_id

  sku_name                      = "standard"
  enable_rbac_authorization     = true
  purge_protection_enabled      = false
  soft_delete_retention_days    = 7
  public_network_access_enabled = true

  network_acls {
    default_action = "Allow"
    bypass         = "AzureServices"
  }

  tags = var.names.tags
}

resource "azurerm_private_endpoint" "vault" {
  name                = "${var.names.prefix}-pe-kv"
  resource_group_name = var.resource_group_name
  location            = var.location
  subnet_id           = var.subnet_id
  tags                = var.names.tags

  private_service_connection {
    name                           = "vault"
    private_connection_resource_id = azurerm_key_vault.main.id
    subresource_names              = ["vault"]
    is_manual_connection           = false
  }

  private_dns_zone_group {
    name                 = "vault"
    private_dns_zone_ids = [var.private_dns_zone_id]
  }
}

resource "azurerm_role_assignment" "secrets_user" {
  scope                = azurerm_key_vault.main.id
  role_definition_name = "Key Vault Secrets User"
  principal_id         = var.principal_id
}

resource "azurerm_role_assignment" "crypto_user" {
  # Per-tenant envelope encryption: the master key lives here and the tenant data keys are wrapped
  # with it, so a tenant exit is a key delete (feature S3).
  scope                = azurerm_key_vault.main.id
  role_definition_name = "Key Vault Crypto User"
  principal_id         = var.principal_id
}

resource "azurerm_role_assignment" "deployer_admin" {
  scope                = azurerm_key_vault.main.id
  role_definition_name = "Key Vault Administrator"
  principal_id         = var.deployer_principal_id
}

resource "azurerm_key_vault_key" "master" {
  name         = "tenant-master-key"
  key_vault_id = azurerm_key_vault.main.id
  key_type     = "RSA"
  key_size     = 3072
  key_opts     = ["wrapKey", "unwrapKey"]

  tags = var.names.tags

  depends_on = [azurerm_role_assignment.deployer_admin]
}
