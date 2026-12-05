# ADR 0006 — Per-tenant envelope encryption with crypto-shred exit

- **Status:** accepted
- **Date:** 2026-12-03
- **Deciders:** lead engineer (solo)
- **Supersedes:** —

## Context

Multi-tenant data must be isolated cryptographically as well as logically. A tenant exit must
render their data unreadable without deleting storage objects one by one — which is slow,
incomplete (backups, replicas, logs) and unverifiable.

## Decision

AES-256-GCM envelope encryption. Each tenant gets a data encryption key (DEK); the DEK is
encrypted by a master key in Key Vault (Azure) or OpenBao (local). The tenant's id is used as
additional authenticated data (AAD) so a row cannot be decrypted under another tenant's context.

On tenant exit, the DEK is destroyed. All ciphertext encrypted under it becomes unreadable
immediately — crypto-shred. The shred is verified by attempting decryption of a canary row.

## Consequences

- Tenant exit is O(1) in key deletion, not O(n) in row deletion.
- Key rotation requires re-encryption of all DEKs, not all data.
- Performance: AES-256-GCM is hardware-accelerated on modern CPUs; overhead is measurable but
  sub-millisecond per row.
- A lost master key loses all tenants; backup and recovery are critical.

## Revisit trigger

Revisit if (a) a compliance framework requires data deletion rather than crypto-shred, or
(b) key rotation latency exceeds the SLA.
