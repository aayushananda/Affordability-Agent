# Token Usage and Cost Report

- Provider: **Groq** (OpenAI-compatible endpoint)
- Text extraction model: `openai/gpt-oss-120b`
- Vision model (blank amounts): `qwen/qwen3.8-27b`
- Prompt version: `v2`
- Run scope: `all` (250 requests)

## Totals

| Metric | Value |
|---|---|
| Model calls | 87 |
| Cache hits | 70 |
| Cache hit rate | 44.6% |
| Input (prompt) tokens | 105,324 |
| Output (completion) tokens | 31,848 |
| Total tokens | 137,172 |
| Average tokens per request | 548.7 |
| Estimated total cost (lower bound) | $0.0077 |
| Estimated cost per request | $0.000031 |

## Per model

| Model | Calls | Input tokens | Output tokens | Est. cost |
|---|---|---|---|---|
| `openai/gpt-oss-120b` | 19 | 22,964 | 5,720 | $0.0077 |
| `openai/gpt-oss-20b` | 68 | 82,360 | 26,128 | not priced |

## Notes

- Token counts are **reconstructed from the committed cache**, which records the model and exact token usage of every entry it holds. This is deliberate: the run that writes `output.csv` is cache-only and makes zero API calls, so reporting that run alone would show zero cost, and a long extraction can be interrupted before it writes an in-process tally. Deriving the figures from the shipped artifact avoids both.
- Extraction runs only where evidence exists, never once per request.
- Results are cached on `(message_id, prompt_version)`, with the answering model recorded inside each entry, in `code/evaluation/evidence_cache.json` (87 entries), which is committed so the pipeline reproduces `output.csv` with no API key.
- **Token counts are exact; the cost column is partial.** A published per-million-token rate was available only for the models shown with a figure. Models marked "not priced" contributed real tokens whose cost is therefore NOT in the total, so the estimate is a lower bound rather than a complete figure. Rates never influence any agent decision.
- No API keys or credentials appear in this report or anywhere in the repository.
