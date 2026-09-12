# Token Usage and Cost Report

- Provider: **Groq** (OpenAI-compatible endpoint)
- Text extraction model: `openai/gpt-oss-120b`
- Vision model (blank amounts): `qwen/qwen3.8-27b`
- Prompt version: `v2`
- Run scope: `samples` (25 requests)

## Totals

| Metric | Value |
|---|---|
| Model calls | 17 |
| Cache hits | 0 |
| Cache hit rate | 0.0% |
| Input (prompt) tokens | 20,546 |
| Output (completion) tokens | 5,168 |
| Total tokens | 25,714 |
| Average tokens per request | 1,028.6 |
| Estimated total cost | $0.0070 |
| Estimated cost per request | $0.000278 |

## Per model

| Model | Calls | Input tokens | Output tokens | Est. cost |
|---|---|---|---|---|
| `openai/gpt-oss-120b` | 17 | 20,546 | 5,168 | $0.0070 |

## Notes

- Extraction runs only where evidence exists, never once per request.
- Results are cached on `(message_id, prompt_version, model)` in `code/evaluation/evidence_cache.json` (34 entries), which is committed so the pipeline reproduces `output.csv` with no API key.
- Pricing is taken from the provider's published per-million-token rates and is used only to estimate cost; it never influences any decision.
- No API keys or credentials appear in this report or anywhere in the repository.
