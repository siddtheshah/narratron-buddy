# Token Usage: `example_adventure`

- **Date**: 2026-12-18
- **Model**: `gemini-3.5-flash-lite`
- **Turns**: 10 completed (+ Turn 11 pre-error calls) — 68 total calls

## Totals by Role

| Role | Calls | Prompt Tokens | Prompt / Call | Cached | Output Tokens | Output / Call | Total Tokens | Share |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `planner` | 12 | 106,177 | 8,848.1 | 0 | 1,317 | 109.8 | 107,494 | 38.7% |
| `responder` | 11 | 87,664 | 7,969.5 | 0 | 4,501 | 409.2 | 92,165 | 33.2% |
| `recorder` | 13 | 29,323 | 2,255.6 | 0 | 1,362 | 104.8 | 30,685 | 11.0% |
| `recorder_decision` | 11 | 23,020 | 2,092.7 | 0 | 0 | 0.0 | 23,020 | 8.3% |
| `planner_decision` | 10 | 12,327 | 1,232.7 | 0 | 0 | 0.0 | 12,327 | 4.4% |
| `responder_decision` | 11 | 12,084 | 1,098.5 | 0 | 0 | 0.0 | 12,084 | 4.4% |
| **Grand Total** | **68** | **270,595** | — | **0** | **7,180** | — | **277,775** | **100.0%** |

## Per-Turn Prompt Tokens

| Turn | `planner` (calls) | `responder` (calls) | `recorder` (calls) | `planner_decision` | `responder_decision` | `recorder_decision` | Turn Total |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 5,213 (1) | 3,694 (1) | 2,340 (1) | 1,067 | 1,083 | 1,616 | 15,531 |
| 2 | 5,476 (1) | 4,917 (1) | 1,998 (1) | 955 | 1,083 | 1,708 | 16,599 |
| 3 | 6,497 (1) | 5,549 (1) | 2,208 (1) | 1,007 | 1,094 | 1,987 | 18,811 |
| 4 | 7,274 (1) | 6,499 (1) | 2,090 (1) | 1,080 | 1,085 | 1,924 | 20,648 |
| 5 | 18,549 (2) | 7,469 (1) | 2,370 (1) | 1,484 | 1,110 | 2,207 | 34,294 |
| 6 | 9,999 (1) | 8,773 (1) | 2,249 (1) | 1,372 | 1,155 | 2,183 | 26,348 |
| 7 | 10,787 (1) | 9,626 (1) | 2,220 (1) | 1,324 | 1,129 | 2,285 | 27,890 |
| 8 | 11,638 (1) | 10,440 (1) | 2,216 (1) | 1,328 | 1,135 | 2,296 | 29,548 |
| 9 | 9,286 (1) | 11,277 (1) | 2,191 (1) | 1,277 | 1,112 | 2,275 | 27,985 |
| 10 | 21,458 (2) | 9,165 (1) | 2,338 (1) | 1,433 | 1,101 | 2,282 | 38,503 |

```mermaid
xychart-beta
    title "Prompt Tokens per Turn by Text Model Role"
    x-axis [T1, T2, T3, T4, T5, T6, T7, T8, T9, T10]
    y-axis "Prompt Tokens" 0 --> 22000
    line [5213, 5476, 6497, 7274, 18549, 9999, 10787, 11638, 9286, 21458]
    line [3694, 4917, 5549, 6499, 7469, 8773, 9626, 10440, 11277, 9165]
    line [2340, 1998, 2208, 2090, 2370, 2249, 2220, 2216, 2191, 2338]
```

*Lines: `planner`, `responder`, `recorder`.*

## Summary Stats

- **Cache hit rate**: 0% (`0 / 270,595` prompt tokens cached)
- **Decision models share**: 17.1% (`47,431` prompt tokens)
- **Avg tokens / turn**: ~25.5k–27.1k prompt, ~718 output
- **Projected 15-turn total**: ~390k–415k tokens
