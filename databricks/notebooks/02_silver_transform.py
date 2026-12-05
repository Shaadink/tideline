# Databricks notebook source
# MAGIC %md
# MAGIC # Silver Transform — TIDELINE
# MAGIC
# MAGIC Deduplicates, validates, and assigns dispositions to Bronze AIS positions.
# MAGIC Architecture rule 3: exactly one disposition per delivery.

# COMMAND ----------

from pyspark.sql import SparkSession, Window
from pyspark.sql import functions as F

spark = SparkSession.builder.getOrCreate()

# COMMAND ----------

# MAGIC %md
# MAGIC ## Read Bronze positions

# COMMAND ----------

bronze = spark.read.table("tideline.bronze.ais_positions")
print(f"Bronze rows: {bronze.count()}")

# COMMAND ----------

# MAGIC %md
# MAGIC ## Compute event_id (architecture rule 4)

# COMMAND ----------

bronze = bronze.withColumn(
    "event_id",
    F.substring(
        F.sha2(
            F.concat_ws("|",
                F.col("source"),
                F.col("mmsi").cast("string"),
                F.col("timestamp_ms").cast("string"),
                F.round(F.col("lat") * 1e5, 0).cast("long").cast("string"),
                F.round(F.col("lon") * 1e5, 0).cast("long").cast("string"),
                F.round(F.col("sog") * 10, 0).cast("long").cast("string"),
                F.round(F.col("cog") * 10, 0).cast("long").cast("string"),
            ),
            256,
        ),
        1, 32,
    )
)

# COMMAND ----------

# MAGIC %md
# MAGIC ## Deduplicate and assign dispositions

# COMMAND ----------

w = Window.partitionBy("event_id").orderBy("system_from_ms")
silver = (bronze
    .withColumn("row_num", F.row_number().over(w))
    .withColumn("disposition",
        F.when(F.col("row_num") == 1, F.lit("ACCEPTED"))
         .otherwise(F.lit("DUPLICATE")))
    .drop("row_num"))

accepted = silver.filter(F.col("disposition") == "ACCEPTED")
duplicates = silver.filter(F.col("disposition") == "DUPLICATE")

print(f"Silver: {accepted.count()} accepted, {duplicates.count()} duplicates")

# COMMAND ----------

# MAGIC %md
# MAGIC ## Write Silver Delta table

# COMMAND ----------

(accepted.write
    .format("delta")
    .mode("overwrite")
    .option("overwriteSchema", "true")
    .saveAsTable("tideline.silver.ais_positions"))

print("Silver AIS positions written")

# COMMAND ----------

# MAGIC %md
# MAGIC ## Sanctions — deduplicate by subject_id + valid_from_ms

# COMMAND ----------

sanctions = spark.read.table("tideline.bronze.sanctions_snapshots")
w_s = Window.partitionBy("subject_id", "valid_from_ms").orderBy("system_from_ms")
silver_sanctions = (sanctions
    .withColumn("row_num", F.row_number().over(w_s))
    .filter(F.col("row_num") == 1)
    .drop("row_num"))

(silver_sanctions.write
    .format("delta")
    .mode("overwrite")
    .option("overwriteSchema", "true")
    .saveAsTable("tideline.silver.sanctions_assertions"))

print(f"Silver sanctions: {silver_sanctions.count()} assertions")
