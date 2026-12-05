# Databricks notebook source
# MAGIC %md
# MAGIC # Gold Aggregate — TIDELINE
# MAGIC
# MAGIC Builds vessel alerts and risk scores from Silver positions and sanctions.
# MAGIC Architecture rule 7: compute public facts once; tenants bound by governance.

# COMMAND ----------

from pyspark.sql import SparkSession
from pyspark.sql import functions as F

spark = SparkSession.builder.getOrCreate()

# COMMAND ----------

# MAGIC %md
# MAGIC ## Dark gap detection

# COMMAND ----------

from pyspark.sql import Window

positions = spark.read.table("tideline.silver.ais_positions")

w = Window.partitionBy("mmsi").orderBy("timestamp_ms")
gaps = (positions
    .withColumn("prev_ts", F.lag("timestamp_ms").over(w))
    .withColumn("gap_ms", F.col("timestamp_ms") - F.col("prev_ts"))
    .filter(F.col("gap_ms") > 2 * 3600 * 1000)  # 2 hours
    .withColumn("alert_code", F.lit("DARK_GAP"))
    .withColumn("severity", F.lit("HIGH"))
    .withColumn("gap_hours", F.round(F.col("gap_ms") / (3600 * 1000), 1))
    .select(
        "mmsi", "name", "imo", "flag",
        "prev_ts", "timestamp_ms",
        "lat", "lon", "alert_code", "severity", "gap_hours",
    ))

print(f"Dark gaps detected: {gaps.count()}")

# COMMAND ----------

# MAGIC %md
# MAGIC ## STS proximity detection

# COMMAND ----------

from pyspark.sql.types import DoubleType
import math

@F.udf(returnType=DoubleType())
def haversine_km(lat1, lon1, lat2, lon2):
    if any(v is None for v in [lat1, lon1, lat2, lon2]):
        return None
    r = 6371.0
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = (math.sin(dlat / 2) ** 2 +
         math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) *
         math.sin(dlon / 2) ** 2)
    return r * 2 * math.asin(math.sqrt(a))

# Self-join: find vessels within 500m at similar times
p1 = positions.alias("p1")
p2 = positions.alias("p2")
sts = (p1.join(p2,
    (F.col("p1.mmsi") < F.col("p2.mmsi")) &
    (F.abs(F.col("p1.timestamp_ms") - F.col("p2.timestamp_ms")) < 15 * 60 * 1000) &
    (F.col("p1.sog") < 3.0) & (F.col("p2.sog") < 3.0))
    .withColumn("dist_km", haversine_km(
        F.col("p1.lat"), F.col("p1.lon"),
        F.col("p2.lat"), F.col("p2.lon")))
    .filter(F.col("dist_km") < 0.5)
    .select(
        F.col("p1.mmsi").alias("mmsi_1"),
        F.col("p2.mmsi").alias("mmsi_2"),
        F.col("p1.name").alias("name_1"),
        F.col("p2.name").alias("name_2"),
        F.col("p1.timestamp_ms").alias("event_ts"),
        F.col("p1.lat").alias("lat"),
        F.col("p1.lon").alias("lon"),
        F.col("dist_km"),
    )
    .withColumn("alert_code", F.lit("STS_MEETING"))
    .withColumn("severity", F.lit("CRITICAL")))

print(f"STS meetings detected: {sts.count()}")

# COMMAND ----------

# MAGIC %md
# MAGIC ## Sanctions screening

# COMMAND ----------

sanctions = spark.read.table("tideline.silver.sanctions_assertions")
vessels = positions.select("mmsi", "imo", "name", "flag").distinct()

hits = (vessels
    .join(sanctions, vessels.imo == sanctions.imo, "inner")
    .select(
        vessels.mmsi, vessels.name, vessels.imo, vessels.flag,
        sanctions.subject_id, sanctions.programme,
        sanctions.valid_from_ms, sanctions.system_from_ms,
    )
    .withColumn("alert_code", F.lit("SANCTIONS_HIT"))
    .withColumn("severity", F.lit("CRITICAL")))

print(f"Sanctions hits: {hits.count()}")

# COMMAND ----------

# MAGIC %md
# MAGIC ## Write Gold tables

# COMMAND ----------

(gaps.write
    .format("delta")
    .mode("overwrite")
    .saveAsTable("tideline.gold.vessel_alerts_dark_gap"))

(sts.write
    .format("delta")
    .mode("overwrite")
    .saveAsTable("tideline.gold.vessel_alerts_sts"))

(hits.write
    .format("delta")
    .mode("overwrite")
    .saveAsTable("tideline.gold.sanctions_hits"))

print("Gold tables written")
