# Runbook: Cross-Tenant Access Denial

## Alert
Loki alert on `cross_tenant_denial` log event

## Symptoms
- RLS or OPA denied a request that crossed tenant boundaries
- Audit log shows actor_id from tenant A accessing tenant B data

## Diagnosis
1. Check the audit log entry for actor_id, tenant_id, and target tenant
2. Verify the actor's JWT claims match their configured tenant
3. Check if this is a misconfigured service account

## Resolution
1. If legitimate misconfiguration: fix the actor's tenant mapping in Keycloak
2. If suspicious: escalate to security immediately, preserve logs
3. Block the actor's token if compromised

## Escalation
Immediately page security lead for any confirmed cross-tenant access.
