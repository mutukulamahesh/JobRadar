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
| dedup | `dedup_pairs.jsonl` | duplicate P/R on pairs + whole-group checks (`records` rows) | precision ≥ 0.95; grouping = 1.0 (two ATS openings must never be merged through a third listing) |
| location | `location.jsonl` | workplace / is_us / is_dfw accuracy | is_us ≥ 0.9 |
| skills | `skills.jsonl` | micro P/R, forbidden-skill violations | no forbidden hits (e.g. "java" in a JavaScript posting) |
| ranking | `ranking_pairs.jsonl` | pairwise order accuracy | 1.0 (each pair encodes a product rule, e.g. contract jobs not penalized for sponsorship) |
| real_labelled | `data/evals/real_postings.jsonl` + `real_labels.jsonl` (local, never committed) | per-field accuracy vs. **human** labels on redacted real postings: role relevance, track, arrangement, C2C, sponsorship, workplace, US | not judged below 20 labels; then role/track ≥ 0.85, C2C ≥ 0.8 |
| operational | live telemetry (7 days) | workflow completion, tool success, handoff validity, grounding of contacts / evidence / matched skills, latency, retries, error recovery | completion ≥ 0.9, tool success ≥ 0.9, handoffs and grounding = 1.0 |

## Datasets

- **Hand-crafted** with fictional companies and `example.com` addresses. No real people or personal data.
- Rows marked `"origin": "live run <date>"` are **regressions found on real data**, reduced to their essential text.
- The dataset version is the SHA-256 prefix of the file, stored with every run, so metric changes can be traced to code or data changes.

## Limits (read before trusting a 1.0)

The golden sets are small (about 20–60 rows each) and were written alongside the code. A pass means **no known
regressions**, not real-world accuracy.

## Independent real-data set (E-01)

```powershell
.venv\Scripts\python -m evals.real_sample --n 80     # stratified sample of stored jobs, PII removed -> data/evals/
# label them on the dashboard page "Label real postings" (blind: predictions are not shown)
.venv\Scripts\python -m evals.run --suite real_labelled --show-failures
```

- **What is removed.** Redaction removes:
  - e-mail addresses, including "name (at) domain (dot) com" forms;
  - phone numbers;
  - every URL (only its host is kept);
  - the contact name stored for the job;
  - everything after a sign-off line.

  Names written in the free text that the system does not know (e.g. "I'm Julian, the CTO") can remain.
  Skim the file before sharing it with anyone.
- **What counts as independent.** Only labels written by a person count. Labels produced by an AI
  assistant are not independent of parsers written by the same assistant, and they are not reported as such.
- **Current coverage.** The sample reflects what is in the database. With no email jobs stored yet, it has
  only HN and ATS postings. Resample with `--force` after mail sync has run; labels are kept by posting id.
## LLM-as-judge

Not used: every extractor is deterministic today. When an LLM extractor is added (M4), add a judge suite that runs only when a provider key is configured, records its token cost in `eval_run.metrics`, and compares LLM against deterministic on the same rows.
