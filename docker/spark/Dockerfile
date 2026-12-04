# TIDELINE Spark runtime. Spark 4.x + Delta Lake + S3A, with the tideline package importable.
# Only this container needs a JVM: the dev box has none (D-003 / ADR 0003).
FROM apache/spark:4.0.0-scala2.13-java17-python3-ubuntu

USER root

ARG DELTA_VERSION=4.0.0
ARG HADOOP_AWS_VERSION=3.4.1
# AWS SDK **v2**. hadoop-aws 3.4.x asks for software.amazon.awssdk, not the com.amazonaws v1
# bundle: with v1 on the classpath S3A fails at job start with ClassNotFoundException on
# AwsCredentialsProvider, which says nothing about the real cause (D-105).
ARG AWS_SDK_VERSION=2.29.52
ARG SCALA_BINARY=2.13

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    SPARK_HOME=/opt/spark \
    PATH="/opt/spark/bin:${PATH}"

RUN set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends curl ca-certificates; \
    rm -rf /var/lib/apt/lists/*

# Jars: delta-spark, delta-storage, kafka client for structured streaming, S3A for the local
# SeaweedFS gateway and for ADLS in the cloud.
RUN set -eux; \
    cd /opt/spark/jars; \
    base_maven=https://repo1.maven.org/maven2; \
    curl -fsSLO ${base_maven}/io/delta/delta-spark_${SCALA_BINARY}/${DELTA_VERSION}/delta-spark_${SCALA_BINARY}-${DELTA_VERSION}.jar; \
    curl -fsSLO ${base_maven}/io/delta/delta-storage/${DELTA_VERSION}/delta-storage-${DELTA_VERSION}.jar; \
    curl -fsSLO ${base_maven}/org/apache/hadoop/hadoop-aws/${HADOOP_AWS_VERSION}/hadoop-aws-${HADOOP_AWS_VERSION}.jar; \
    curl -fsSLO ${base_maven}/software/amazon/awssdk/bundle/${AWS_SDK_VERSION}/bundle-${AWS_SDK_VERSION}.jar; \
    curl -fsSLO ${base_maven}/org/apache/spark/spark-sql-kafka-0-10_${SCALA_BINARY}/4.0.0/spark-sql-kafka-0-10_${SCALA_BINARY}-4.0.0.jar; \
    curl -fsSLO ${base_maven}/org/apache/spark/spark-token-provider-kafka-0-10_${SCALA_BINARY}/4.0.0/spark-token-provider-kafka-0-10_${SCALA_BINARY}-4.0.0.jar; \
    curl -fsSLO ${base_maven}/org/apache/kafka/kafka-clients/3.9.0/kafka-clients-3.9.0.jar; \
    curl -fsSLO ${base_maven}/org/apache/commons/commons-pool2/2.12.0/commons-pool2-2.12.0.jar

# Python deps the jobs need. pyspark itself ships with the image.
RUN set -eux; \
    pip install --no-cache-dir \
      "delta-spark==${DELTA_VERSION}" \
      "pydantic>=2.9" \
      "pydantic-settings>=2.6" \
      "structlog>=24.4" \
      "orjson>=3.10" \
      "pyyaml>=6.0" \
      "h3>=4.1" \
      "python-dateutil>=2.9" \
      "pandas>=2.2" \
      "pyarrow>=18.0" \
      "duckdb>=1.1" \
      "confluent-kafka>=2.6" \
      "httpx>=0.27" \
      "tenacity>=9.0" \
      "typer>=0.12"

COPY spark-defaults.conf /opt/spark/conf/spark-defaults.conf
COPY log4j2.properties /opt/spark/conf/log4j2.properties
COPY healthcheck.py /opt/tideline/healthcheck.py
COPY entrypoint.sh /usr/local/bin/tideline-entrypoint.sh
RUN chmod +x /usr/local/bin/tideline-entrypoint.sh && mkdir -p /work/tmp /work/data && chmod -R 777 /work

# SPARK_CONF_DIR is set in the image, not exported by the entrypoint: a variable exported by the
# entrypoint belongs to PID 1 alone, so a job started with `docker exec` would not see it and
# would fail with "No AWS credentials in the Hadoop configuration" (D-104).
ENV SPARK_CONF_DIR=/work/conf     PYTHONPATH=/opt/tideline/src
# The repository is mounted read-only at /opt/tideline, which is right, but Spark resolves its
# scratch directories (artifacts, warehouse) relative to the working directory - so working there
# fails with AccessDenied before a job starts. /work is the writable volume (D-104).
WORKDIR /work

USER spark
ENTRYPOINT ["/usr/local/bin/tideline-entrypoint.sh"]
CMD ["sleep", "infinity"]
