# Narratron Test Lab

## Directory layout

| Directory | Responsibility |
| --- | --- |
| `server.py`, `__main__.py` | Standalone FastAPI server and CLI entry point (`uv run python -m testlab`) |
| `labs/` | Interactive lab backends, harnesses, CLI smoke scripts, and adjacent Python tests |
| `benchmarks/` | Provider and engine benchmark catalogs, runners, and adjacent Python tests |
| `frontend/` | Test Lab TypeScript sources (`labs/`, `benchmarks/`), Playwright `*_test.ts` tests, HTML `templates/`, and `static/` assets (including gitignored `generated/` JS compiled via `testlab/tsconfig.json`) |
| `assets/` | Curated test images, avatar packages, scenario fixtures, and avatar generator script |

## Run locally

From the repository root, install dependencies, build the browser modules, and
start the standalone Test Lab.

```powershell
uv sync --locked
npm ci
npm run build
uv run python -m uvicorn testlab.server:app --host 127.0.0.1 --port 8015
```

Open the [Test Lab index](http://127.0.0.1:8015/). While editing frontend modules,
run `npm run watch` to rebuild them as you work. Run `npm test` for type checking,
the build, and Playwright tests. Python route and backend tests live in `testlab/server_test.py`, `testlab/labs/*_test.py`, and `testlab/benchmarks/*_test.py`.

## Sound Effects Bench

Set `FAL_API_KEY` (or `FAL_KEY`) on the server, then open
[/sound-effects-benchmark](http://127.0.0.1:8015/sound-effects-benchmark).
Choose providers and presets or enter a custom prompt to compare playback and
generation latency. Each selected pair produces one clip per trial and incurs
the provider's normal API charges.

| Provider | FAL model | Loop generation |
| --- | --- | --- |
| Sonilo v1.1 (selected by default) | [`sonilo/v1.1/text-to-sound-effects`](https://fal.ai/models/sonilo/v1.1/text-to-sound-effects/api) | Prompt guidance; 0.5–180 second duration; MP3 output |
| ElevenLabs Sound Effects v3 | [`elevenlabs/sound-effects/v3`](https://fal.ai/models/elevenlabs/sound-effects/v3/api) | Native seamless loop option; 0.5–30 second duration |
| Stable Audio 3 Small SFX | [`fal-ai/stable-audio-3/small/sfx/text-to-audio`](https://fal.ai/models/fal-ai/stable-audio-3/small/sfx/text-to-audio/api) | Prompt guidance |
| MMAudio v2 | [`fal-ai/mmaudio-v2/text-to-audio`](https://fal.ai/models/fal-ai/mmaudio-v2/text-to-audio/api) | Prompt guidance |

The Loop checkbox also repeats playback. Prompt guidance cannot guarantee a
seamless boundary. Requested durations are sent using each model's input schema;
model validation failures appear on individual result cards and the remaining
comparison continues. Stable Audio prompt expansion is disabled for consistent
benchmark prompts. API keys remain on the server.
