# Log Analytics, with a daily cap.
#
# The free grant is 5 GB a month and 31 days of retention; beyond that logs are billed per GB, and
# a chatty streaming job can spend a day's budget on its own debug output. So the workspace carries
# an explicit daily quota and retention stays inside the free window. Prometheus, Grafana, Loki and
# Tempo run in the obs Docker profile locally - Azure Managed Grafana is a monthly fee for a
# dashboard this project already has.

resource "azurerm_log_analytics_workspace" "main" {
  name                = var.names.log_analytics_workspace
  resource_group_name = var.resource_group_name
  location            = var.location

  sku               = "PerGB2018"
  retention_in_days = var.retention_days
  daily_quota_gb    = var.daily_quota_gb

  internet_ingestion_enabled = true
  internet_query_enabled     = true

  tags = var.names.tags
}
