# Runbook: Ingest Freshness Degraded

## Alert
`ingest_freshness_burn`

## Symptoms
- AIS data arriving late (>60s from transmission to Bronze)
- Dashboard shows increasing lag

## Diagnosis
1. Check Redpanda consumer lag: `rpk group describe tideline-ingest`
2. Check feed source status: Digitraffic WebSocket connection alive?
3. Check Bronze write latency in Grafana

## Resolution
1. If consumer lag: scale ingest workers or check for poison messages
2. If feed down: switch to backup feed, show coverage banner
3. If Spark lag: check Spark UI for stuck batches

## Escalation
If freshness >5min for >15min, page platform lead.
