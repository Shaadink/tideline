# Container Apps on the consumption profile: the API, the workbench and the streaming consumer.
#
# Chosen over AKS because a paid AKS node pool is forbidden under the cost cap and a free-tier
# cluster still pays for its nodes. Consumption Container Apps scale to zero, so an environment
# nobody is using costs nothing but storage. The dedicated workload profile is deliberately not
# used: it bills for a reserved instance whether or not a request arrives.

resource "azurerm_container_app_environment" "main" {
  name                           = var.names.container_app_environment
  resource_group_name            = var.resource_group_name
  location                       = var.location
  log_analytics_workspace_id     = var.log_analytics_workspace_id
  infrastructure_subnet_id       = var.subnet_id
  internal_load_balancer_enabled = false
  tags                           = var.names.tags
}

resource "azurerm_container_app" "api" {
  name                         = "${var.names.prefix}-api"
  resource_group_name          = var.resource_group_name
  container_app_environment_id = azurerm_container_app_environment.main.id
  revision_mode                = "Multiple"
  tags                         = var.names.tags

  identity {
    type         = "UserAssigned"
    identity_ids = [var.identity_id]
  }

  template {
    # Scale to zero: an idle environment is a free environment.
    min_replicas = 0
    max_replicas = 2

    container {
      name   = "api"
      image  = var.api_image
      cpu    = 0.5
      memory = "1Gi"

      env {
        name  = "TIDELINE_ENV"
        value = var.names.tags["environment"]
      }

      env {
        name  = "TIDELINE_STORAGE_ACCOUNT"
        value = var.storage_account_name
      }

      env {
        name  = "TIDELINE_KEY_VAULT_URI"
        value = var.key_vault_uri
      }

      env {
        name  = "TIDELINE_KAFKA_BOOTSTRAP"
        value = var.eventhub_namespace
      }

      liveness_probe {
        transport = "HTTP"
        port      = 8000
        path      = "/healthz"
      }

      readiness_probe {
        transport = "HTTP"
        port      = 8000
        path      = "/readyz"
      }
    }
  }

  ingress {
    external_enabled = true
    target_port      = 8000
    transport        = "auto"

    traffic_weight {
      latest_revision = true
      percentage      = 100
    }
  }
}

resource "azurerm_container_app" "web" {
  name                         = "${var.names.prefix}-web"
  resource_group_name          = var.resource_group_name
  container_app_environment_id = azurerm_container_app_environment.main.id
  revision_mode                = "Single"
  tags                         = var.names.tags

  template {
    min_replicas = 0
    max_replicas = 1

    container {
      name   = "web"
      image  = var.web_image
      cpu    = 0.25
      memory = "0.5Gi"

      env {
        name  = "VITE_API_BASE_URL"
        value = "https://${azurerm_container_app.api.ingress[0].fqdn}"
      }
    }
  }

  ingress {
    external_enabled = true
    target_port      = 8080
    transport        = "auto"

    traffic_weight {
      latest_revision = true
      percentage      = 100
    }
  }
}
