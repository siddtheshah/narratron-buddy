# Explicit Prompt Caching Evaluation: `example_adventure`

- **Date**: 2026-12-18
- **Model**: `gemini-3.5-flash-lite` (Vertex AI `global`) + `gemini-decision-2`
- **Adventure**: `example_adventure` (`adventure_mode: true`) — 10 narrative turns, 70 model calls, 0 errors
- **Session wall time**: 56.8s
- **Raw log**: `evaluation_results/explicit_cache_example_10turn.jsonl`
- **Baseline comparison**: [token_usage_okf_lore.md](token_usage_okf_lore.md)

## Executive Summary

Adding explicit Vertex AI context caching inside `GeminiTextResponseProvider` (`min_cache_chars = 18_000`, `cache_refresh_delta_chars = 16_000`, `cache_ttl_seconds = 900`) delivered:

- **50.2% cache hit rate** across `responder` + `planner` (`81,622 / 162,763` prompt tokens cached)
- **44.2% cache hit rate** across all text model calls including `recorder` (`81,622 / 184,653`)
- **32.9% cache hit rate** across all calls including decision models (`81,622 / 248,352`)
- **−25.1% net text-input cost** (after paying cache write and actual storage fees)
- **−17.9% total session cost** with prompt cleanup (`$0.0777 → $0.0638`), or **−10.1%** even if all caches stayed alive for the full 15-minute TTL (`$0.0698`)

## Totals by Role

| Role | Calls | Prompt Tokens | Cached Tokens | Hit % | Uncached | Output Tokens | Total Tokens |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `planner` | 10 | 85,625 | 38,577 | 45.1% | 47,048 | 1,010 | 86,635 |
| `responder` | 10 | 77,138 | 43,045 | 55.8% | 34,093 | 4,334 | 81,472 |
| `recorder` | 10 | 21,890 | 0 | 0.0% | 21,890 | 1,012 | 22,902 |
| `recorder_decision` | 10 | 20,483 | 0 | 0.0% | 20,483 | 0 | 20,483 |
| `planner_decision` | 10 | 11,864 | 0 | 0.0% | 11,864 | 0 | 11,864 |
| `responder_decision` | 10 | 10,881 | 0 | 0.0% | 10,881 | 0 | 10,881 |
| `decision_other` | 10 | 20,471 | 0 | 0.0% | 20,471 | 0 | 20,471 |
| **Grand Total** | **70** | **248,352** | **81,622** | **32.9%** | **166,730** | **6,356** | **254,708** |

## Cache Lifecycle Events

| Turn | Event | Role | Tokens | Latency | Notes |
| ---: | --- | --- | ---: | ---: | --- |
| 3 | `CREATE` | `responder` | 4,714 | 1.25s | First call ≥ 18,000 combined chars |
| 3 | `CREATE` | `planner` | 4,587 | 1.11s | First call ≥ 18,000 combined chars |
| 10 | `CREATE` | `responder` | 10,047 | 1.28s | Delta exceeded 16,000-char refresh threshold |
| 10 | `CREATE` | `planner` | 6,468 | 1.10s | History chunk rolled over (`11,599 → 8,871`) |
| 10 | `DELETE` | all 4 caches | — | — | Released by `provider.close()` |

## Per-Turn Prompt vs. Cached Tokens

| Turn | Wall Time | `planner` Prompt / Cached | `responder` Prompt / Cached | `recorder` Prompt | Decision Prompt |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 6.08s | 5,097 / 0 | 3,681 / 0 | 2,221 | 6,046 |
| 2 | 4.64s | 6,416 / 0 | 4,897 / 0 | 2,266 | 6,475 |
| 3 | 7.50s | 6,985 / 4,587 | 5,909 / 4,714 | 2,129 | 6,201 |
| 4 | 5.49s | 7,677 / 4,587 | 6,623 / 4,714 | 2,142 | 6,360 |
| 5 | 4.74s | 8,558 / 4,587 | 7,403 / 4,714 | 2,135 | 6,441 |
| 6 | 5.24s | 9,443 / 4,587 | 8,150 / 4,714 | 2,206 | 6,393 |
| 7 | 4.95s | 10,058 / 4,587 | 8,961 / 4,714 | 2,135 | 6,430 |
| 8 | 5.03s | 10,921 / 4,587 | 9,719 / 4,714 | 2,199 | 6,463 |
| 9 | 5.13s | 11,599 / 4,587 | 10,534 / 4,714 | 2,122 | 6,404 |
| 10 | 8.01s | 8,871 / 6,468 | 11,261 / 10,047 | 2,335 | 6,486 |

```mermaid
xychart-beta
    title "Responder Prompt vs. Cached Tokens per Turn"
    x-axis [T1, T2, T3, T4, T5, T6, T7, T8, T9, T10]
    y-axis "Tokens" 0 --> 12000
    line [3681, 4897, 5909, 6623, 7403, 8150, 8961, 9719, 10534, 11261]
    line [0, 0, 4714, 4714, 4714, 4714, 4714, 4714, 4714, 10047]
```

*Lines: total `responder` prompt tokens, cached tokens.*

## Provider Cost Analysis (Vertex AI `global` Standard)

### Unit Rates Used

| Model / Component | Rate (USD / 1M tokens) |
| --- | ---: |
| `gemini-3.5-flash-lite` input (uncached & cache write) | $0.30 |
| `gemini-3.5-flash-lite` cached read (90% off) | $0.03 |
| `gemini-3.5-flash-lite` output + thinking | $2.50 |
| `gemini-3.5-flash-lite` cache storage | $1.00 / hr |
| `gemini-decision-2` input (`output` free) | $0.10 |

### 10-Turn Session Cost Comparison (Exact Same 70 Calls)

| Line Item | Uncached Counterfactual | Explicit Cache (cleanup @ 57s) | Explicit Cache (full 15m TTL) |
| --- | ---: | ---: | ---: |
| Text input (uncached) | $0.055396 | $0.030909 | $0.030909 |
| Cached input reads (81,622 tok) | $0.000000 | $0.002449 | $0.002449 |
| Cache writes (25,816 tok, 4 creates) | $0.000000 | $0.007745 | $0.007745 |
| Cache storage | $0.000000 | $0.000407 | $0.006454 |
| **Subtotal: Text input (all-in)** | **$0.055396** | **$0.041510 (−25.1%)** | **$0.047557 (−14.2%)** |
| Text output (6,356 tok) | $0.015890 | $0.015890 | $0.015890 |
| Decision input (63,699 tok) | $0.006370 | $0.006370 | $0.006370 |
| **Total Session Cost** | **$0.077656** | **$0.063770 (−17.9%)** | **$0.069817 (−10.1%)** |

### Comparison to Previous Baseline (`token_usage_okf_lore.md`)

- The prior 10-turn baseline had **270,595 prompt tokens** with **0 cached (0%)**.
- This run used **248,352 prompt tokens** with **81,622 cached (32.9% overall, 50.2% of `responder`+`planner`)**.
- Gross input savings on cached reads (`81,622 × ($0.30 − $0.03) / 1M`) were **$0.0220**, offsetting **$0.0077** in cache writes and **$0.0004** in storage for **$0.0139 net savings** over just 10 turns (even though Turns 1–2 were below the 4,096-token minimum and Turn 10 refreshed both caches right before session end).

## Key Takeaways & Next Steps

1. **Explicit caching works reliably in production paths**: Zero errors, clean 90%-discounted cache reads across Turns 3–10, and clean remote deletion on `provider.close()`.
2. **Latency impact is small and localized**: Only the two cache-creation turns (Turn 3 and Turn 10) paid ~1.1–1.3s per cache create; Turns 4–9 averaged **4.7–5.5s** total per turn.
3. **Bigger upside on longer sessions**: Turn 10 rebuilt `responder` at 10,047 tokens and `planner` at 6,468 tokens, so Turns 11–20 would start already warm with much higher cache hit percentages (~70–85%).
4. **Watch the `decision` and `output` share**: Output tokens (`$0.0159`, 20.5% of counterfactual cost) and decision calls (`$0.0064`, 8.2%) are unaffected by prompt caching; `text_input` is the dominant lever (71.3% of uncached cost).
5. **Cleanup matters for TTL cost**: With `provider.close()` deleting caches immediately after a 1-minute test session, storage was **$0.0004**; leaving 4 caches alive for 15 minutes adds **$0.0065** — small per session, worth keeping `close()` wired into engine shutdown for scale.
