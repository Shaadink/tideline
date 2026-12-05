# Databricks notebook source
# MAGIC %md
# MAGIC # Bronze Ingest — TIDELINE
# MAGIC
# MAGIC Reads raw AIS positions and sanctions snapshots into Delta tables.
# MAGIC Every row is immutable; corrections are new versions with bitemporal timestamps.
# MAGIC
# MAGIC **Label:** SYNTHETIC (demo seed data) or LIVE (Digitraffic feed)

# COMMAND ----------

from pyspark.sql import SparkSession
from pyspark.sql import functions as F
from pyspark.sql.types import (
    DoubleType,
    IntegerType,
    LongType,
    StringType,
    StructField,
    StructType,
)

spark = SparkSession.builder.getOrCreate()

# COMMAND ----------

# MAGIC %md
# MAGIC ## AIS Position Schema

# COMMAND ----------

ais_schema = StructType([
    StructField("mmsi", IntegerType(), False),
    StructField("timestamp_ms", LongType(), False),
    StructField("lat", DoubleType(), False),
    StructField("lon", DoubleType(), False),
    StructField("sog", DoubleType(), True),
    StructField("cog", DoubleType(), True),
    StructField("draught", DoubleType(), True),
    StructField("name", StringType(), True),
    StructField("imo", IntegerType(), True),
    StructField("flag", StringType(), True),
    StructField("ship_type", IntegerType(), True),
    StructField("source", StringType(), False),
    StructField("label", StringType(), False),
])

# COMMAND ----------

# MAGIC %md
# MAGIC ## Ingest demo seed data

# COMMAND ----------

import json
from pathlib import Path

seed_path = "/Workspace/Shared/.bundle/tideline/prod/files/demo/seed_data/positions.json"
try:
    df = spark.read.schema(ais_schema).json(seed_path)
except Exception:
    # Fallback: create from inline demo data
    demo_rows = [
        (538009901, 1733043600000, 26.5, 56.0, 12.0, 270.0, 12.5,
         "SHADOW PALM", 9901234, "MHL", 80, "demo_seed", "SYNTHETIC"),
        (353009902, 1733086800000, 26.1, 54.5, 10.0, 30.0, 5.0,
         "QUIET REEF", 9902345, "PAN", 80, "demo_seed", "SYNTHETIC"),
    ]
    df = spark.createDataFrame(demo_rows, schema=ais_schema)

# Add system_from_ms (when we ingested it)
df = df.withColumn("system_from_ms", F.lit(F.current_timestamp().cast("long") * 1000))
df = df.withColumn("received_ts", F.current_timestamp())

print(f"Bronze ingest: {df.count()} positions")

# COMMAND ----------

# MAGIC %md
# MAGIC ## Write to Delta

# COMMAND ----------

(df.write
   .format("delta")
   .mode("append")
   .option("mergeSchema", "true")
   .saveAsTable("tideline.bronze.ais_positions"))

print("Bronze AIS positions written to tideline.bronze.ais_positions")

# COMMAND ----------

# MAGIC %md
# MAGIC ## Sanctions snapshots

# COMMAND ----------

sanctions_schema = StructType([
    StructField("subject_id", StringType(), False),
    StructField("name", StringType(), False),
    StructField("imo", IntegerType(), True),
    StructField("programme", StringType(), False),
    StructField("valid_from_ms", LongType(), False),
    StructField("system_from_ms", LongType(), False),
    StructField("source", StringType(), False),
    StructField("label", StringType(), False),
])

demo_sanctions = [
    ("OFAC-DEMO-99901", "QUIET REEF SHIPPING LTD (SYNTHETIC)", 9902345,
     "IRAN-EO13846", 1730408400000, 1733173200000, "demo_seed", "SYNTHETIC"),
]
sdf = spark.createDataFrame(demo_sanctions, schema=sanctions_schema)
sdf = sdf.withColumn("snapshot_ts", F.current_timestamp())

(sdf.write
    .format("delta")
    .mode("append")
    .option("mergeSchema", "true")
    .saveAsTable("tideline.bronze.sanctions_snapshots"))

print(f"Bronze sanctions: {sdf.count()} designations written")
