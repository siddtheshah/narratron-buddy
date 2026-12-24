# Latency & Cost Analysis: `gemini-4-helium` vs. `gemini-3.5-flash-lite`

- **Date**: 2026-12-23
- **Adventure**: `umbral-dungeon` (`adventure_mode: true`, 10-turn autonomous playtest via `testlab.labs.adventure_runner`)
- **Models Compared** (applied to all three story roles: `responder`, `planner`, `recorder`):
  - **Baseline**: `gemini-3.5-flash-lite` (Vertex AI `global`, explicit context caching enabled)
  - **Candidate**: `gemini-4-helium` (Gemini Developer API via `GEMINI_API_KEY`, explicit caching disabled per `MODELS_WITHOUT_EXPLICIT_CACHING`, implicit caching only)
- **Control Variables**: Identical adventure (`umbral-dungeon`), identical 10-turn length, identical initial action, identical autoplay persona instructions, and identical wrapper models (`agent_model` and `autoplay_model` fixed at `gemini-3.5-flash-lite`, plus shared `gemini-decision-2` decision provider).
- **Raw Telemetry Logs**:
  - `evaluation_results/eval_umbral_dungeon_flash_lite_10t.json`
  - `evaluation_results/eval_umbral_dungeon_helium_10t.json`

---

## Executive Summary

Out of the box (with current `GeminiTextResponseProvider` defaults), switching the story-planning stack (`responder`, `planner`, `recorder`) from `gemini-3.5-flash-lite` to `gemini-4-helium` produces:

- **4.10× higher end-to-end turn latency**: mean `46.42s` vs. `11.33s` (`p95`: `55.61s` vs. `17.37s`).
- **6.27× higher story-model call latency**: mean `41.91s/turn` vs. `6.68s/turn` across the three story roles.
- **5.95× slower user-facing `responder`**: mean `16.12s` vs. `2.71s` — pushing interactive narration well beyond acceptable live latency.
- **14.08× higher story-model cost** (with session cache cleanup): **\$1.2754** (`\$0.1275/turn`) vs. **\$0.0906** (`\$0.0091/turn`), or **12.62×** against `gemini-3.5-flash-lite`'s full 15-minute cache TTL ceiling (`\$0.1010`).

Three compounding factors drive the gap:

1. **Default Thinking Level (`high` vs. `minimal`)**: `GeminiTextResponseProvider` does not pass `thinking_config`, so `gemini-4-helium` defaults to `high` thinking while `gemini-3.5-flash-lite` defaults to `minimal` (`0` thought tokens). Across 30 calls, `gemini-4-helium` emitted **84,643 thought tokens** (avg `2,821/call`), accounting for **49.8% (\$0.6348)** of its total cost and most of its latency penalty.
2. **Weak Implicit Caching vs. Explicit Caching**: `gemini-3.5-flash-lite` achieved a **56.2%** overall cache hit rate (`67.7%` responder, `60.0%` planner) via explicit Vertex AI caching. `gemini-4-helium` (implicit caching only) achieved just **4.3%** (1 hit in 30 calls, on Turn 9 `responder`), leaving `95.7%` of its input billed at the full `\$1.50 / 1M` rate (5× flash-lite's base input rate).
3. **Output Rate & Verbosity**: `gemini-4-helium` charges **3×** per output token (`\$7.50` vs. `\$2.50 / 1M`) and produced **1.70×** more visible output tokens (`20,366` vs. `11,970`).

---

## Latency Comparison

### Turn-Level Latency Summary (10 Turns)

| Metric | `gemini-3.5-flash-lite` | `gemini-4-helium` | Ratio (Helium / Flash-Lite) |
| --- | ---: | ---: | ---: |
| **Session Wall Time** (10 turns incl. decide) | 124.42s | 474.53s | **3.81×** |
| **Turn Latency (`turn_s`) — Mean** | 11.33s | 46.42s | **4.10×** |
| **Turn Latency (`turn_s`) — Median** | 10.81s | 46.94s | **4.34×** |
| **Turn Latency (`turn_s`) — P95 / Max** | 17.37s | 55.61s | **3.20×** |
| **Story Calls Sum (`resp + pln + rec`) — Mean** | 6.68s | 41.91s | **6.27×** |
| **Non-Story Overhead (`turn_s - story_calls`) — Mean** | 4.64s | 4.51s | **0.97×** |
| **AutoPlayer Decide (`decide_s`) — Mean** | 1.12s | 1.04s | **0.93×** |

*Non-story overhead (`agent_model`, decision calls, tool glue) was nearly identical (`4.64s` vs. `4.51s`), confirming a clean apples-to-apples measurement of the story-model swap.*

### Per-Role Latency & Token Breakdown (10 Calls per Role)

| Role | Model | Mean Lat | Median | P95 / Max | Prompt Tok | Cached Tok | Hit % | Thought Tok | Output Tok |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `responder` | `gemini-3.5-flash-lite` | 2.71s | 2.50s | 4.09s | 121,014 | 81,963 | 67.7% | 0 | 5,135 |
| `responder` | `gemini-4-helium` | **16.12s** | **16.07s** | **18.87s** | 132,023 | 14,551 | 11.0% | 29,534 | 8,483 |
| `planner` | `gemini-3.5-flash-lite` | 2.43s | 2.10s | 4.32s | 144,498 | 86,640 | 60.0% | 0 | 3,527 |
| `planner` | `gemini-4-helium` | **13.56s** | **12.84s** | **18.17s** | 166,228 | 0 | 0.0% | 24,432 | 8,204 |
| `recorder` | `gemini-3.5-flash-lite` | 1.55s | 1.55s | 2.02s | 34,390 | 0 | 0.0% | 0 | 3,308 |
| `recorder` | `gemini-4-helium` | **12.23s** | **12.37s** | **15.88s** | 40,776 | 0 | 0.0% | 30,677 | 3,679 |
| **Total** | **`gemini-3.5-flash-lite`** | **6.68s/turn** | — | — | **299,902** | **168,603** | **56.2%** | **0** | **11,970** |
| **Total** | **`gemini-4-helium`** | **41.91s/turn** | — | — | **339,027** | **14,551** | **4.3%** | **84,643** | **20,366** |

> [!IMPORTANT]
> **`recorder` is the worst-case mismatch for default `gemini-4-helium`**: a lightweight structured extraction call emitting ~368 visible output tokens/turn spent an average of **3,068 thought tokens/call** (an **8.3:1** thought-to-output ratio), making it **7.89× slower** (`12.23s` vs. `1.55s`).

```mermaid
xychart-beta
    title "Per-Turn Story Call Latency (s): Flash-Lite vs. Helium"
    x-axis [T1, T2, T3, T4, T5, T6, T7, T8, T9, T10]
    y-axis "Seconds" 0 --> 55
    line [8.44, 7.60, 6.74, 6.28, 5.68, 4.79, 8.32, 7.51, 4.95, 6.54]
    line [33.44, 45.63, 35.11, 36.74, 44.68, 50.92, 45.41, 40.04, 46.05, 41.03]
```

*Lines: `gemini-3.5-flash-lite` (lower), `gemini-4-helium` (upper).*

---

## Per-Turn Telemetry

### `gemini-3.5-flash-lite` (Vertex AI Global + Explicit Cache)

| Turn | `turn_s` | Story Sum | `responder` (lat / prompt / cached / out) | `planner` (lat / prompt / cached / out) | `recorder` (lat / prompt / out) |
| ---: | ---: | ---: | --- | --- | --- |
| 1 | 17.37s | 8.44s | 2.72s / 7,263 / 0 / 529 | 4.32s / 11,379 / 6,585\* / 557 | 1.40s / 3,377 / 322 |
| 2 | 12.32s | 7.60s | 4.06s / 8,518 / 7,055\* / 599 | 1.99s / 11,816 / 6,585 / 401 | 1.54s / 3,367 / 353 |
| 3 | 11.27s | 6.74s | 2.97s / 9,464 / 7,055 / 676 | 2.20s / 12,972 / 6,585 / 480 | 1.57s / 3,514 / 404 |
| 4 | 10.35s | 6.28s | 2.48s / 10,511 / 7,055 / 628 | 2.24s / 13,953 / 6,585 / 531 | 1.55s / 3,482 / 417 |
| 5 | 9.76s | 5.68s | 2.11s / 11,479 / 7,055 / 515 | 1.64s / 12,355 / 6,585 / 39 | 1.93s / 3,405 / 428 |
| 6 | 8.40s | 4.79s | 1.80s / 12,317 / 7,055 / 287 | 1.81s / 12,865 / 6,585 / 350 | 1.17s / 3,238 / 178 |
| 7 | 14.43s | 8.32s | 2.51s / 13,648 / 7,055 / 527 | 4.06s / 18,067 / 12,741\* / 505 | 1.75s / 3,569 / 400 |
| 8 | 11.27s | 7.51s | 4.09s / 15,031 / 13,211\* / 482 | 1.40s / 18,267 / 12,741 / 189 | 2.02s / 3,478 / 362 |
| 9 | 8.07s | 4.95s | 2.22s / 15,926 / 13,211 / 490 | 1.54s / 19,277 / 12,741 / 188 | 1.18s / 3,518 / 178 |
| 10 | 10.04s | 6.54s | 2.10s / 16,857 / 13,211 / 402 | 3.09s / 13,547 / 8,907\* / 287 | 1.36s / 3,442 / 266 |

*\*Indicates an explicit cache `CREATE` / refresh event (`48,499` total cache write tokens across 5 creates).*

### `gemini-4-helium` (Gemini Developer API + Implicit Cache)

| Turn | `turn_s` | Story Sum | `responder` (lat / prompt / cached / th / out) | `planner` (lat / prompt / th / out) | `recorder` (lat / prompt / th / out) |
| ---: | ---: | ---: | --- | --- | --- |
| 1 | 38.54s | 33.44s | 16.48s / 7,390 / 0 / 3,385 / 348 | 10.99s / 11,321 / 2,037 / 478 | 5.97s / 3,532 / 1,414 / 193 |
| 2 | 50.48s | 45.63s | 18.79s / 8,582 / 0 / 3,223 / 862 | 15.00s / 12,596 / 2,718 / 704 | 11.83s / 3,877 / 2,791 / 401 |
| 3 | 40.27s | 35.11s | 12.64s / 9,922 / 0 / 2,439 / 712 | 10.87s / 13,895 / 1,592 / 742 | 11.60s / 3,788 / 2,698 / 333 |
| 4 | 41.20s | 36.74s | 12.84s / 11,079 / 0 / 2,199 / 652 | 15.10s / 15,183 / 2,835 / 807 | 8.80s / 3,891 / 2,205 / 225 |
| 5 | 49.65s | 44.68s | 14.87s / 12,268 / 0 / 2,682 / 1,013 | 18.17s / 17,065 / 3,029 / 1,077 | 11.64s / 4,175 / 2,814 / 430 |
| 6 | 55.61s | 50.92s | 18.80s / 13,669 / 0 / 3,564 / 834 | 16.24s / 18,307 / 3,028 / 995 | 15.88s / 4,126 / 4,139 / 280 |
| 7 | 50.59s | 45.41s | 18.24s / 15,047 / 0 / 3,391 / 1,121 | 12.22s / 20,125 / 2,246 / 785 | 14.95s / 4,337 / 3,819 / 499 |
| 8 | 43.22s | 40.04s | 13.98s / 16,608 / 0 / 2,554 / 781 | 13.15s / 19,052 / 2,621 / 829 | 12.90s / 4,131 / 3,408 / 372 |
| 9 | 50.38s | 46.05s | 18.87s / 17,956 / **14,551** / 3,343 / 1,062 | 12.54s / 23,161 / 2,294 / 866 | 14.64s / 4,452 / 3,715 / 402 |
| 10 | 44.23s | 41.03s | 15.67s / 19,502 / 0 / 2,754 / 1,098 | 11.29s / 15,523 / 2,032 / 921 | 14.07s / 4,467 / 3,674 / 544 |

---

## Cost Analysis

### Unit Pricing Used (Standard Paid Tier, USD / 1M Tokens)

| Model / Component | `gemini-3.5-flash-lite` (Vertex AI Global) | `gemini-4-helium` (Gemini Developer API) | Multiplier |
| --- | ---: | ---: | ---: |
| Input (uncached) | \$0.30 | \$1.50 | 5.0× |
| Cached input read | \$0.03 (90% off, explicit) | \$0.075 (95% off, implicit ≥ 4,096 tok) | 2.5× |
| Output + Thinking | \$2.50 | \$7.50 | 3.0× |
| Explicit cache write | \$0.30 | N/A\* | — |
| Explicit cache storage | \$1.00 / hr | \$0.00 | — |

*\*Note: Starting January 12, 2027, Google's Gemini 4 / Helium implicit cache writes are scheduled to carry a 1.25× input surcharge (`\$1.875 / 1M` on written prefixes) unless opted out via `cache_control`.*

### 10-Turn Session Cost Breakdown (Story Roles Only)

| Line Item | `gemini-3.5-flash-lite` (clean close) | `gemini-3.5-flash-lite` (15m TTL) | `gemini-4-helium` (default `high` thinking) | Helium Share |
| --- | ---: | ---: | ---: | ---: |
| Uncached input | \$0.039390 | \$0.039390 | \$0.486714 | 38.2% |
| Cached input reads | \$0.005058 | \$0.005058 | \$0.001091 | 0.1% |
| Explicit cache writes (`48,499` tok) | \$0.014550 | \$0.014550 | \$0.000000 | 0.0% |
| Explicit cache storage | \$0.001676 | \$0.012125 | \$0.000000 | 0.0% |
| Visible output tokens | \$0.029925 | \$0.029925 | \$0.152745 | 12.0% |
| Thinking tokens | \$0.000000 | \$0.000000 | **\$0.634822** | **49.8%** |
| **Total (10 turns)** | **\$0.090599** | **\$0.101047** | **\$1.275373** | **100.0%** |
| **Cost per Turn** | **\$0.0091** | **\$0.0101** | **\$0.1275** | — |
| **Relative to Flash-Lite (clean)** | **1.00×** | **1.12×** | **14.08×** | — |

### Per-Role Cost Breakdown (Excluding Explicit Cache Write/Storage Overhead)

| Role | `gemini-3.5-flash-lite` | `gemini-4-helium` | Ratio |
| --- | ---: | ---: | ---: |
| `responder` | \$0.027012 | \$0.462427 | 17.1× |
| `planner` | \$0.028774 | \$0.494112 | 17.2× |
| `recorder` | \$0.018587 | \$0.318834 | 17.2× |

---

## Sensitivity & Hybrid Architecture Scenarios

Using the measured token volumes from this benchmark, here is how targeted configuration changes affect 10-turn story-model cost and user-facing latency:

| Configuration | Est. 10-Turn Cost | vs. Flash-Lite | User-Facing `responder` Latency | Notes |
| --- | ---: | ---: | ---: | --- |
| **All `gemini-3.5-flash-lite`** (current default) | \$0.0906 | 1.0× | **2.71s** | Best latency & cost; 56.2% explicit cache hit rate. |
| **All `gemini-4-helium` (default `high` thinking)** | \$1.2754 | 14.1× | 16.12s | Unsuitable for live interactive play; 49.8% spent on thoughts. |
| **All `gemini-4-helium` w/ `thinking_level="minimal"`** *(counterfactual)* | ~\$0.6406 | 7.1× | ~4–6s *(est.)* | Removes `\$0.6348` thinking bill; still pays 5× input & low implicit cache hit rate. |
| **Hybrid: `planner` on `gemini-4-helium`, `responder` + `recorder` on `flash-lite`** | ~\$0.55 | ~6.1× | **2.71s** | Keeps interactive turn latency unchanged; restricts Helium reasoning to background planner. |
| **Hybrid: `planner` on `gemini-4-helium` (`low` thinking), `responder` + `recorder` on `flash-lite`** *(counterfactual)* | ~\$0.41 | ~4.5× | **2.71s** | Cuts planner thought tokens ~75% while preserving deep planning quality off the critical path. |

---

## Key Takeaways & Recommendations

1. **Keep `gemini-3.5-flash-lite` as the default for `responder` and `recorder`**:
   - `responder` sits directly on the player-facing critical path (`2.71s` vs. `16.12s`).
   - `recorder` is a structured state-extraction task that gains nothing from 3,000+ thinking tokens/call.
2. **Expose `thinking_level` in `GeminiTextResponseProvider` before deploying `gemini-4-helium`**:
   - Right now `providers/gemini_text_response_provider.py` does not pass `thinking_config`, leaving `gemini-4-helium` at its default `high` thinking level. Adding per-role `thinking_level` (`minimal`/`low`/`medium`) immediately cuts Helium's cost by up to ~50% and dramatically reduces latency.
3. **If using `gemini-4-helium` for higher narrative reasoning quality, isolate it to `planner` only**:
   - `planner` runs asynchronously in the background, so a ~10–13s call does not block the player's immediate response, and combining `helium` planner with `flash-lite` responder/recorder cuts total cost by ~57% vs. all-Helium.
4. **Watch implicit caching hit rates on `gemini-4-helium`**:
   - Because `gemini-4-helium` is excluded from explicit caching (`MODELS_WITHOUT_EXPLICIT_CACHING`) and our 10-turn run observed only 1 implicit cache hit out of 30 calls (`4.3%`), longer sessions do not currently realize the 95% implicit cache discount. If Helium is adopted for `planner`, verify prefix stability and monitor `cached_content_token_count` — especially ahead of the January 12, 2027 `1.25×` cache-write surcharge.

---

## Reproducing This Benchmark

> [!NOTE]
> Running `testlab.labs.adventure_runner` locally on macOS requires `--testing_use_local` in `absl.flags` so `object_registry` resolves local `theaters/` instead of `/mnt/storage/theaters`.

```bash
# Baseline: gemini-3.5-flash-lite
uv run python -c "
import sys
from absl import flags
import storage.theater_repository
flags.FLAGS(['adventure_runner', '--testing_use_local'])
sys.argv = [
    'adventure_runner', '--adventure', 'umbral-dungeon', '--autoplay', '--turns', '10',
    '--responder-model', 'gemini-3.5-flash-lite',
    '--planner-model', 'gemini-3.5-flash-lite',
    '--recorder-model', 'gemini-3.5-flash-lite',
    '--autoplay-instructions', 'Explore the dungeon cautiously as a pragmatic inspector, examine clues and passages, and press deeper into the mystery.',
    '--action', 'I raise my lantern, inspect the damp stonework and markings near the entrance, and listen carefully for any sound from the corridor ahead.',
    '--autoplay-log', 'evaluation_results/eval_umbral_dungeon_flash_lite_10t.json',
]
from testlab.labs.adventure_runner import main
raise SystemExit(main())
"

# Candidate: gemini-4-helium
uv run python -c "
import sys
from absl import flags
import storage.theater_repository
flags.FLAGS(['adventure_runner', '--testing_use_local'])
sys.argv = [
    'adventure_runner', '--adventure', 'umbral-dungeon', '--autoplay', '--turns', '10',
    '--responder-model', 'gemini-4-helium',
    '--planner-model', 'gemini-4-helium',
    '--recorder-model', 'gemini-4-helium',
    '--autoplay-instructions', 'Explore the dungeon cautiously as a pragmatic inspector, examine clues and passages, and press deeper into the mystery.',
    '--action', 'I raise my lantern, inspect the damp stonework and markings near the entrance, and listen carefully for any sound from the corridor ahead.',
    '--autoplay-log', 'evaluation_results/eval_umbral_dungeon_helium_10t.json',
]
from testlab.labs.adventure_runner import main
raise SystemExit(main())
"
```
