# One user-assigned managed identity for the whole environment.
#
# Every app authenticates as this identity and there is no secret anywhere in the deployment: no
# storage key (shared keys are disabled), no Event Hubs SAS (local auth is off), no database
# password outside Key Vault. That is the point - a secret that does not exist cannot leak, and
# the SECURITY.md threat model treats a committed credential as the most likely breach.

resource "azurerm_user_assigned_identity" "main" {
  name                = var.names.identity
  resource_group_name = var.resource_group_name
  location            = var.location
  tags                = var.names.tags
}
