# Local Evaluations (`evals/`)

This directory holds evaluation documentation for `kb-digest-core`.

Private/real-vault benchmark scripts and captured result JSONs live under **`evals/local/`**, which is **gitignored** so real knowledge-base titles, paths, and excerpts stay strictly local and are never committed or pushed to remote repositories.

## Standard 5-Scenario Evaluation Suite (stored in `evals/local/` when present)

| Scenario | Purpose | Primary Metrics |
|---|---|---|
| **S1 `cross_lingual_15`** | Hard cross-lingual / paraphrased conceptual queries (`mode="rerank"`, zero small-LLM query expansion) | Hit@1 / Hit@3 / Hit@5, MRR, `cacheRead`, uncached tokens, steps |
| **S2 `negative_8`** | Strictly out-of-KB queries (`mode="rerank"` + `mode="answer"`) | False-positive `high` / `has_relevant_match`, fabricated answers, false `answer_sufficient` |
| **S3 `answer_mode_12`** | Grounded answer synthesis over deep tables, workflows, and contacts (`mode="answer"`) | Citation grounding rate, expected ref hit, key-fact accuracy, context bytes saved %, duplicate read blocks |
| **S4 `digest_recall_20`** | Hardest historical write-side Stage 1 recall cases (`react_recall_facts`) | Pool hit rate (zero BM25F eviction), Top-3 recall, Phase 1 folder hit rate, steps, uncached tokens |
| **S4b `digest_cross_lingual_10`** | Write-side cross-lingual Stage 1 recall cases | Pool hit rate, Top-3 recall, Phase 1 folder hit rate, P50 latency |

Run scripts directly from `evals/local/` (e.g., `python3 evals/local/eval_react_ab.py`) against your local vault config.
