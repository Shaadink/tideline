"""Prove the Spark container can actually reach the lake (Day 1 gate evidence).

Not a container healthcheck - `make spark-check` runs it by hand, and it is the first thing to run
when a Spark job behaves strangely. It writes a two-row Delta table to the object store, reads it
back, and fails loudly if anything in the chain is wrong: the S3A jars, the AWS SDK major version,
the credentials in the generated configuration, the bucket, or Delta itself.

Every one of those failed once while this was being set up, and each produced an error message
that named something other than the real cause (D-104, D-105). A job that takes ten seconds and
either prints two rows or says exactly what is broken is worth keeping.
"""

from __future__ import annotations

import os
import sys

PROBE_PATH = os.environ.get("TIDELINE_SPARK_PROBE_PATH", "s3a://tideline-lake/_healthcheck/delta")


def main() -> int:
    """Write and read a Delta table on the object store. Returns a process exit code."""
    from pyspark.sql import SparkSession

    spark = (
        SparkSession.builder.appName("tideline-spark-healthcheck")
        .config("spark.sql.extensions", "io.delta.sql.DeltaSparkSessionExtension")
        .config(
            "spark.sql.catalog.spark_catalog", "org.apache.spark.sql.delta.catalog.DeltaCatalog"
        )
        .getOrCreate()
    )
    try:
        rows = [(1, "alpha"), (2, "beta")]
        frame = spark.createDataFrame(rows, ["id", "label"])
        frame.write.format("delta").mode("overwrite").save(PROBE_PATH)
        back = spark.read.format("delta").load(PROBE_PATH)
        got = sorted((row.id, row.label) for row in back.collect())
        if got != rows:
            print(f"FAIL round-trip returned {got!r}, expected {rows!r}", file=sys.stderr)
            return 1
        version = spark.version
        print(f"OK spark={version} delta round-trip at {PROBE_PATH}: {len(got)} rows")
        return 0
    finally:
        spark.stop()


if __name__ == "__main__":
    raise SystemExit(main())
