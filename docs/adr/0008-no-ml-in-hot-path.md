# ADR 0008 — No ML or LLM in the streaming hot path

- **Status:** accepted
- **Date:** 2026-12-02
- **Deciders:** lead engineer (solo)
- **Supersedes:** —

## Context

ML models and LLMs are non-deterministic, opaque and slow relative to rule evaluation. A
sanctions-screening product must produce explainable, reproducible decisions at streaming
latency. A model that changes its mind between Tuesday and Wednesday — on the same input — is
a compliance liability, not a feature.

## Decision

Rules decide. The detection engine evaluates deterministic, versioned rules against vessel
state. Models and copilot assist **asynchronously**:

- **Risk scoring** (LightGBM + SHAP): a second opinion displayed alongside the rule-based
  composite score, labelled as model output, never as a decision.
- **Analyst copilot** (Ollama): incident briefs generated from persisted alerts, never from
  the live stream. Tenant-scoped retrieval with citations.

Neither path may block, delay or alter a streaming decision.

## Consequences

- Every alert is explainable by its rule version, thresholds and input values — no "the model
  said so".
- Model drift does not change production behaviour; it changes a second-opinion column.
- The copilot is useful but optional; the product works without Ollama running.
- If a model's accuracy exceeds the rules on a measured task, the finding is promoted to a rule
  with explicit thresholds, not left as a model output.

## Revisit trigger

Revisit if (a) a customer requires model-based decisions in the hot path with an accepted
accuracy threshold, or (b) a rule is demonstrably inferior to a model on a measured, labelled
dataset and the model's decision can be made deterministic and explainable.
