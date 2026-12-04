# Azure cost ledger

Every billable resource type the Terraform can create, what it is for, and what it is expected to
cost. Nothing is applied unattended, and the FinOps guard
(`tideline.finops.iac.missing_cost_notes`) fails if the Terraform names a billable resource type
that is not listed here, so this file cannot drift away from the infrastructure.

Budget: credit **199.83 USD**, expiring **14 Dec 2026**. Hard cap **180 USD**. Kill switch at
**170 USD** (`.github/workflows/killswitch.yml` deletes the resource group).

All figures below are **[ESTIMATE]** from public list prices for `northeurope` at the time of
writing, for the hours this project actually intends to run things. They are not measured, and the
measured number replaces them in `demo/proof/` after the Day 4-8 run.

| Resource type | Why it exists | SKU | Expected cost |
|---|---|---|---|
| `azurerm_storage_account` | ADLS Gen2: bronze, silver, gold, evidence, proof | Standard LRS, HNS | [ESTIMATE] 2-4 USD for the period; Bronze cools after 30 days and is deleted after 90 |
| `azurerm_eventhub_namespace` | Kafka endpoint for the live feed | Standard, 1 TU, auto-inflate off | [ESTIMATE] 0.03 USD/hour, about 22 USD/month if left on: **switched off by default**, on only while the proof is recorded |
| `azurerm_postgresql_flexible_server` | Tenancy, RLS, API state | B_Standard_B1ms, 32 GB, no HA | [ESTIMATE] 0.018 USD/hour plus storage, about 13 USD/month; stopped between sessions |
| `azurerm_container_app_environment` + `azurerm_container_app` | API, workbench, consumer | Consumption, min_replicas 0 | [ESTIMATE] under 5 USD for the period: scale-to-zero means an idle environment bills nothing but storage |
| `azurerm_log_analytics_workspace` | Logs, traces, metrics in Azure | PerGB2018, 30-day retention, 0.2 GB/day cap | [ESTIMATE] inside the 5 GB monthly free grant; the daily cap makes the worst case about 6 USD/month |
| `azurerm_key_vault` + `azurerm_key_vault_key` | Per-tenant envelope encryption, no secrets in code | Standard | [ESTIMATE] under 1 USD: billed per 10,000 operations |
| `azurerm_private_endpoint` | Private access to storage and Key Vault | n/a | [ESTIMATE] 0.01 USD/hour each, about 7 USD/month for two; the alternative is a public data plane |
| `azurerm_private_dns_zone` | Name resolution for the private endpoints | n/a | [ESTIMATE] under 1 USD |
| `azurerm_consumption_budget_subscription`, `azurerm_monitor_action_group` | The cost guard itself | n/a | Free |
| `azurerm_virtual_network`, `azurerm_subnet`, `azurerm_network_security_group`, `azurerm_user_assigned_identity`, `azurerm_role_assignment`, `azurerm_storage_container`, `azurerm_storage_management_policy` | Network, identity, layout | n/a | Free; only egress is billed |

## Not created, and why

These are forbidden by the cost constraint and the guard refuses them by resource type:

| Instead of | TIDELINE uses |
|---|---|
| Azure OpenAI | Ollama with a 3B model, async only, never in the hot path |
| GPU VMs | LightGBM on CPU |
| API Management | FastAPI with its own rate limiting and signed webhooks |
| Application Gateway / WAF v2 | Traefik with Coraza and the OWASP core rule set, inside the environment |
| NAT Gateway, Azure Firewall | Container Apps egress; no outbound static IP requirement |
| Paid AKS node pools | Container Apps consumption; k3d locally for the rollout drill |
| Azure Load Testing | k6 run locally against the deployed environment |
| Azure Managed Grafana | Grafana in the `obs` Docker profile |
| Premium storage, geo-redundant backup, Event Hubs Premium | Standard LRS, local backup, Standard Event Hubs |

## Teardown

Day 12, after the owner confirms: `terraform destroy` in `envs/azure-dr` then `envs/azure-prod`,
followed by the orphan check in `ops/runbooks` - a subscription-wide list of anything still
carrying the `tideline=true` tag, because a destroy that leaves something behind costs money after
the project is over.
