# ADLS Gen2: one Standard LRS account with hierarchical namespace, which is what Delta needs.
#
# Standard_LRS and not a premium or geo-redundant SKU: premium block blobs are forbidden under the
# cost cap, and redundancy across regions is demonstrated by the DR drill copying what matters
# rather than by paying for GRS on everything. Lifecycle rules move Bronze to cool after 30 days
# and delete it after 90, because Bronze is immutable and large and nothing reads it after that.

resource "azurerm_storage_account" "main" {
  name                     = var.names.storage_account
  resource_group_name      = var.resource_group_name
  location                 = var.location
  account_tier             = "Standard"
  account_replication_type = "LRS"
  account_kind             = "StorageV2"
  is_hns_enabled           = true

  min_tls_version                 = "TLS1_2"
  https_traffic_only_enabled      = true
  allow_nested_items_to_be_public = false
  shared_access_key_enabled       = false
  public_network_access_enabled   = true

  blob_properties {
    delete_retention_policy {
      days = 7
    }
  }

  tags = var.names.tags
}

resource "azurerm_storage_container" "layers" {
  for_each = toset(["bronze", "silver", "gold", "evidence", "proof"])

  name                  = each.key
  storage_account_id    = azurerm_storage_account.main.id
  container_access_type = "private"

  depends_on = [azurerm_role_assignment.deployer_blob]
}

resource "azurerm_storage_management_policy" "lifecycle" {
  storage_account_id = azurerm_storage_account.main.id

  rule {
    name    = "bronze-cool-then-delete"
    enabled = true

    filters {
      prefix_match = ["bronze"]
      blob_types   = ["blockBlob"]
    }

    actions {
      base_blob {
        tier_to_cool_after_days_since_modification_greater_than = var.bronze_cool_days
        delete_after_days_since_modification_greater_than       = var.bronze_delete_days
      }

      version {
        delete_after_days_since_creation = 7
      }
    }
  }

  rule {
    name    = "evidence-kept"
    enabled = true

    filters {
      prefix_match = ["evidence", "proof"]
      blob_types   = ["blockBlob"]
    }

    actions {
      base_blob {
        # Evidence packs are the product's memory: cooled, never deleted by a policy.
        tier_to_cool_after_days_since_modification_greater_than = 30
      }
    }
  }
}

# The apps reach storage over a private endpoint and authenticate with their managed identity.
# Shared keys are disabled above, so there is no account key to leak.
resource "azurerm_private_endpoint" "blob" {
  name                = "${var.names.prefix}-pe-blob"
  resource_group_name = var.resource_group_name
  location            = var.location
  subnet_id           = var.subnet_id
  tags                = var.names.tags

  private_service_connection {
    name                           = "blob"
    private_connection_resource_id = azurerm_storage_account.main.id
    subresource_names              = ["blob"]
    is_manual_connection           = false
  }

  private_dns_zone_group {
    name                 = "blob"
    private_dns_zone_ids = [var.private_dns_zone_id]
  }
}

resource "azurerm_role_assignment" "blob_contributor" {
  scope                = azurerm_storage_account.main.id
  role_definition_name = "Storage Blob Data Contributor"
  principal_id         = var.principal_id
}

resource "azurerm_role_assignment" "deployer_blob" {
  scope                = azurerm_storage_account.main.id
  role_definition_name = "Storage Blob Data Contributor"
  principal_id         = var.deployer_principal_id
}
