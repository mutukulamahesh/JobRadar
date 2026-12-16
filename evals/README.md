# Evaluation framework

```powershell
.venv\Scripts\python -m evals.run                    # all suites; stores eval_run rows + data/evals/eval_*.json
.venv\Scripts\python -m evals.run --suite sponsorship --show-failures --no-store
.venv\Scripts\python -m pytest                       # unit + golden-gate + end-to-end workflow tests
```

Results also appear on the **Agent Evaluation** dashboard page (history, per-class metrics, confusion matrix, FP/FN lists).

## Suites

| Suite | Dataset | Measures | Gate (why) |
|---|---|---|---|
| sponsorship | `sponsorship.jsonl` | accuracy, per-class P/R/F1, confusion, flag accuracy | `explicit_yes` precision ≥ 0.9 (a false "sponsors" misleads you); `explicit_no` recall ≥ 0.85 (a missed "no" wastes an application) |
| contract_parsing | `contract_parsing.jsonl` | per-field accuracy (arrangement, rate, duration, contacts, track), grounding | arrangement ≥ 0.85, rate ≥ 0.9 |
| role_relevance | `role_relevance.jsonl` | family accuracy, relevant-vs-not P/R | precision ≥ 0.9 (noise in your inbox costs time) |
| identity | `identity_pairs.jsonl` | same-company P/R from name normalization | precision ≥ 0.95 (a false merge corrupts two employers' sponsor history) |
| dedup | `dedup_pairs.jsonl` | duplicate-key P/R | precision ≥ 0.95 |
| location | `location.jsonl` | workplace / is_us / is_dfw accuracy | is_us ≥ 0.9 |
| skills | `skills.jsonl` | micro P/R, forbidden-skill violations | no forbidden hits (e.g. "java" in a JavaScript posting) |
| ranking | `ranking_pairs.jsonl` | pairwise order accuracy | 1.0 (each pair encodes a product rule, e.g. contract jobs not penalized for sponsorship) |
| operational | live telemetry (7 days) | workflow completion, tool success, handoff validity, grounding of contacts / evidence / matched skills, latency, retries, error recovery | completion ≥ 0.9, tool success ≥ 0.9, handoffs and grounding = 1.0 |

## Datasets

- **Hand-crafted** with fictional companies and `example.com` addresses. No real people or personal data.
- Rows marked `"origin": "live run <date>"` are **regressions found on real data**, reduced to their essential text.
- The dataset version is the SHA-256 prefix of the file, stored with every run, so metric changes can be traced to code or data changes.

## Limits (read before trusting a 1.0)

The golden sets are small (about 20–55 rows each) and were written alongside the code. A pass means **no known regressions**, not real-world accuracy. Planned next (M2): label a random sample of stored real jobs (role, sponsorship, arrangement) and track accuracy on that held-out set.

## LLM-as-judge

Not used: every extractor is deterministic today. When an LLM extractor is added (M4), add a judge suite that runs only when a provider key is configured, records its token cost in `eval_run.metrics`, and compares LLM against deterministic on the same rows.
