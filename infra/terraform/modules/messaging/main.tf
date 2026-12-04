# Event Hubs with the Kafka endpoint, which is how the cloud deployment runs the same producer
# code that talks to Redpanda locally.
#
# This is the only always-on billable resource in the environment, so the whole module is behind
# `enabled`. Standard is the cheapest SKU with a Kafka endpoint - Basic has none - at one
# throughput unit with auto-inflate off, because auto-inflate is a bill that grows while nobody is
# watching. Premium and Dedicated are forbidden under the cost cap.

resource "azurerm_eventhub_namespace" "main" {
  count = var.enabled ? 1 : 0

  name                 = var.names.eventhub_namespace
  resource_group_name  = var.resource_group_name
  location             = var.location
  sku                  = "Standard"
  capacity             = 1
  auto_inflate_enabled = false

  local_authentication_enabled = false
  minimum_tls_version          = "1.2"

  tags = var.names.tags
}

locals {
  hubs = {
    "ais.positions" = { partitions = 4, retention_days = 1 }
    "ais.dlq"       = { partitions = 1, retention_days = 7 }
    "alerts"        = { partitions = 2, retention_days = 1 }
  }
}

resource "azurerm_eventhub" "topics" {
  for_each = var.enabled ? local.hubs : {}

  name              = each.key
  namespace_id      = azurerm_eventhub_namespace.main[0].id
  partition_count   = each.value.partitions
  message_retention = each.value.retention_days
}

resource "azurerm_eventhub_consumer_group" "streaming" {
  for_each = var.enabled ? local.hubs : {}

  name                = "tideline-streaming"
  namespace_name      = azurerm_eventhub_namespace.main[0].name
  eventhub_name       = azurerm_eventhub.topics[each.key].name
  resource_group_name = var.resource_group_name
}

# No connection strings: local authentication is off above, so the producer and the streaming job
# authenticate with the managed identity and there is no SAS key in Key Vault to rotate or leak.
resource "azurerm_role_assignment" "data_owner" {
  count = var.enabled ? 1 : 0

  scope                = azurerm_eventhub_namespace.main[0].id
  role_definition_name = "Azure Event Hubs Data Owner"
  principal_id         = var.principal_id
}
