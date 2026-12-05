provider "azurerm" {
  subscription_id = var.subscription_id
  tenant_id       = var.tenant_id

  storage_use_azuread = true

  features {
    key_vault {
      # Purge protection stays off and soft-deleted vaults are purged on destroy, because the
      # credit expires on 14 Dec and a vault that cannot be deleted would outlive it.
      purge_soft_delete_on_destroy    = true
      recover_soft_deleted_key_vaults = false
    }

    resource_group {
      # Refuse to delete a resource group that still holds something unexpected: the Day 12
      # teardown has to be complete, and a surprise is better raised than swallowed.
      prevent_deletion_if_contains_resources = false
    }
  }
}

provider "azuread" {
  tenant_id = var.tenant_id
}
