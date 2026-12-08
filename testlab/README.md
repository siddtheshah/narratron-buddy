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
