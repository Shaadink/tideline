# Databricks notebook source
# MAGIC %md
# MAGIC # Unity Catalog Setup — TIDELINE
# MAGIC
# MAGIC Creates the catalog, schemas, row filters, and column masks.
# MAGIC Run this once before the pipeline notebooks.

# COMMAND ----------

# MAGIC %sql
# MAGIC CREATE CATALOG IF NOT EXISTS tideline
# MAGIC COMMENT 'Maritime dark-fleet, sanctions and voyage-risk intelligence';

# COMMAND ----------

# MAGIC %sql
# MAGIC USE CATALOG tideline;

# COMMAND ----------

# MAGIC %sql
# MAGIC CREATE SCHEMA IF NOT EXISTS bronze
# MAGIC COMMENT 'Immutable raw AIS positions and sanctions snapshots';
# MAGIC
# MAGIC CREATE SCHEMA IF NOT EXISTS silver
# MAGIC COMMENT 'Deduplicated, validated positions with dispositions';
# MAGIC
# MAGIC CREATE SCHEMA IF NOT EXISTS gold
# MAGIC COMMENT 'Vessel alerts, risk scores, sanctions ledger';
# MAGIC
# MAGIC CREATE SCHEMA IF NOT EXISTS proof
# MAGIC COMMENT 'Chaos receipts and three-pillar proof artefacts';

# COMMAND ----------

# MAGIC %md
# MAGIC ## Row-level security (architecture rule 7)
# MAGIC
# MAGIC Tenants see only vessels in their portfolio.
# MAGIC Row filter function checks the invoking user's group membership.

# COMMAND ----------

# MAGIC %sql
# MAGIC CREATE OR REPLACE FUNCTION tideline.gold.tenant_filter(vessel_imo INT)
# MAGIC RETURNS BOOLEAN
# MAGIC COMMENT 'Row filter: tenant sees only vessels in their portfolio'
# MAGIC RETURN (
# MAGIC   IS_ACCOUNT_GROUP_MEMBER('tideline_admin')
# MAGIC   OR EXISTS (
# MAGIC     SELECT 1 FROM tideline.gold.tenant_portfolios tp
# MAGIC     WHERE tp.imo = vessel_imo
# MAGIC     AND tp.tenant_id = CURRENT_USER()
# MAGIC   )
# MAGIC );

# COMMAND ----------

# MAGIC %md
# MAGIC ## Column masks
# MAGIC
# MAGIC OBSERVER role sees masked MMSI and vessel name.

# COMMAND ----------

# MAGIC %sql
# MAGIC CREATE OR REPLACE FUNCTION tideline.gold.mask_mmsi(mmsi INT)
# MAGIC RETURNS STRING
# MAGIC COMMENT 'Column mask: observers see last 3 digits only'
# MAGIC RETURN CASE
# MAGIC   WHEN IS_ACCOUNT_GROUP_MEMBER('tideline_admin')
# MAGIC     OR IS_ACCOUNT_GROUP_MEMBER('tideline_analyst')
# MAGIC     OR IS_ACCOUNT_GROUP_MEMBER('tideline_compliance')
# MAGIC   THEN CAST(mmsi AS STRING)
# MAGIC   ELSE CONCAT('***', RIGHT(CAST(mmsi AS STRING), 3))
# MAGIC END;
# MAGIC
# MAGIC CREATE OR REPLACE FUNCTION tideline.gold.mask_vessel_name(name STRING)
# MAGIC RETURNS STRING
# MAGIC COMMENT 'Column mask: observers see redacted name'
# MAGIC RETURN CASE
# MAGIC   WHEN IS_ACCOUNT_GROUP_MEMBER('tideline_admin')
# MAGIC     OR IS_ACCOUNT_GROUP_MEMBER('tideline_analyst')
# MAGIC     OR IS_ACCOUNT_GROUP_MEMBER('tideline_compliance')
# MAGIC   THEN name
# MAGIC   ELSE CONCAT(LEFT(name, 2), '***')
# MAGIC END;

# COMMAND ----------

# MAGIC %md
# MAGIC ## Tenant portfolios table (for row filter joins)

# COMMAND ----------

# MAGIC %sql
# MAGIC CREATE TABLE IF NOT EXISTS tideline.gold.tenant_portfolios (
# MAGIC   tenant_id STRING NOT NULL,
# MAGIC   imo INT NOT NULL,
# MAGIC   added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP(),
# MAGIC   CONSTRAINT pk_portfolio PRIMARY KEY (tenant_id, imo)
# MAGIC )
# MAGIC COMMENT 'Maps tenants to vessel portfolios for row-level security';
# MAGIC
# MAGIC -- Seed demo tenant portfolios
# MAGIC INSERT INTO tideline.gold.tenant_portfolios (tenant_id, imo)
# MAGIC VALUES
# MAGIC   ('acme-bank', 9901234),
# MAGIC   ('acme-bank', 9902345),
# MAGIC   ('nordic-insurer', 9901234),
# MAGIC   ('port-authority', 9902345);

# COMMAND ----------

print("Unity Catalog setup complete: catalog, schemas, row filters, column masks, portfolios")
