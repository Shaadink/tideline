# Runbook: API High Error Rate

## Alert
`api_error_budget_fast_burn` or `api_error_budget_slow_burn`

## Symptoms
- 5xx error rate exceeds SLO burn rate
- Grafana dashboard shows elevated error count

## Diagnosis
1. Check API pod logs: `kubectl logs -l app=tideline-api --tail=100`
2. Check database connectivity: `pg_isready -h postgres`
3. Check Valkey connectivity: `redis-cli -h valkey ping`
4. Check rate limiting: look for 429 responses in access logs

## Resolution
1. If database is down: check PG pod, restart if needed
2. If Valkey is down: API degrades gracefully, investigate Valkey pod
3. If OOM: scale up API replicas or increase memory limit
4. If rate limiting: check for attack traffic in WAF logs

## Escalation
If not resolved in 15 minutes, page platform lead.
