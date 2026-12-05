# Proof Bundle

This directory holds the evidence that TIDELINE works as claimed.

## Contents (populated during Days 8-12)

| File | Source | Label |
|---|---|---|
| `test_summary.txt` | `make test` output | [LOCAL] |
| `chaos_receipts.json` | `make proof` output | [LOCAL] SYNTHETIC |
| `coverage.txt` | `pytest --cov` output | [LOCAL] |
| `lint_type.txt` | `make lint && make type` output | [LOCAL] |
| `azure_cost.png` | Azure Cost Management screenshot | [CLOUD] |
| `databricks_cost.png` | Databricks system tables screenshot | [CLOUD] |
| `uc_audit.png` | Unity Catalog audit log screenshot | [CLOUD] |
| `load_k6.txt` | k6 1x and 5x results | [CLOUD] |
| `dr_drill.txt` | Restore drill timing | [CLOUD] |

## How to verify

```bash
# Run all tests
make test

# Run chaos with proof
make chaos S=s01
make chaos S=s04
make proof

# Check lint and types
make lint
make type
```

## Labels

- **[LOCAL]** — measured on the development machine
- **[CLOUD]** — measured on Azure/Databricks (populated Days 4-8)
- **SYNTHETIC** — generated data, not real vessel traffic
- **[TARGET]** — not yet measured
