# Databricks — TIDELINE

Asset Bundles (`databricks.yml`, `resources/`), Spark Declarative Pipelines (`sdp/`),
Unity Catalog definitions (`uc/`) and notebooks.

## Workspace

- Host: `https://dbc-fd69dbcf-e53c.cloud.databricks.com`
- Trial: 14-day, started 2026-12-05

## Setup

1. Generate a PAT in Databricks: Settings > Developer > Access tokens > Generate new token
2. Set environment variables:
   ```bash
   export DATABRICKS_HOST=https://dbc-fd69dbcf-e53c.cloud.databricks.com
   export DATABRICKS_TOKEN=<your-pat>
   ```
3. Install Databricks CLI: `pip install databricks-cli`
4. Run the setup notebook first: `00_setup_catalog.py` (creates catalog, schemas, row filters)
5. Deploy bundles: `databricks bundle deploy --target prod`

## Notebooks

| # | Notebook | Purpose |
|---|---|---|
| 00 | `00_setup_catalog.py` | Unity Catalog: catalog, schemas, row filters, column masks |
| 01 | `01_bronze_ingest.py` | Raw AIS + sanctions into Delta Bronze tables |
| 02 | `02_silver_transform.py` | Dedup, validate, assign dispositions |
| 03 | `03_gold_aggregate.py` | Dark gaps, STS meetings, sanctions hits |
| 04 | `04_chaos_proof.py` | Three-pillar proof on Delta tables |

## Architecture rules enforced

- Rule 3: exactly one disposition per delivery (Silver)
- Rule 4: event_id = sha256(source|mmsi|event_ts|lat|lon|sog|cog)[:32]
- Rule 7: public facts computed once; tenants bound by UC row filters
- Rule 10: every row carries source, label
