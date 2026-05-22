# Backend — Job Filter Check

Local FastAPI service that owns the *analysis* side of the system.
The extension calls it on demand (when you click "Analyze this page").
Profile + history stay in the browser; only job-posting text and the
relevant profile fields cross the wire.

Status: **/health, /extract, /analyze are live.** Brain currently runs on
Gemini (via `google-genai`), with a deterministic mock fallback for use
without an API key.

## Run locally

```bash
cd backend
python3 -m venv .venv
source .venv/bin/activate
pip install -e '.[dev]'
jfc-serve            # → http://127.0.0.1:8765
```

Visit:

- <http://127.0.0.1:8765/health> — health check (also tells you whether
  you're in mock-LLM mode)
- <http://127.0.0.1:8765/docs> — interactive OpenAPI docs

## Use real Gemini

The extension and tests work fine without a key (mock mode). For the
real LLM path:

```bash
export GEMINI_API_KEY=ya29.…          # or GOOGLE_API_KEY
jfc-serve
```

Mock mode is auto-enabled when neither variable is set. Force it on
even with a key:

```bash
JFC_MOCK_LLM=1 jfc-serve
```

`/health` confirms which mode you're in:
```json
{"status":"ok","mock_llm":false,"model":"gemini-2.5-flash", ...}
```

## What each endpoint does

| Method | Path | Input | Output |
|---|---|---|---|
| GET | `/` | — | service info |
| GET | `/health` | — | `{status, version, mock_llm, model}` |
| POST | `/extract` | `{url, title, text}` | `ExtractedJobPosting` |
| POST | `/analyze` | `{posting, profile}` | `Verdict` (max 3 per bucket) |

Both `/extract` and `/analyze` use Gemini when a key is set. In mock
mode `/extract` falls back to a regex-based stub and `/analyze` falls
back to the deterministic engine in `compare/engine.py`.

## Tracing

Every request gets a `trace_id`:
- If the client sends `X-Trace-Id`, that value is used and echoed back.
- Otherwise a new one is generated.

Every log line for that request is stamped with the trace id:

```
00:17:50 INFO  [trace=99eee182faa9] jfc.http — ← POST /extract
00:17:50 INFO  [trace=99eee182faa9] jfc.llm  — extract: mock mode (no API key) …
00:17:50 INFO  [trace=99eee182faa9] jfc.http — → POST /extract 200 (1.8ms)
```

The trace id is also surfaced in the extension popup ("Trace: …") so a
single analysis can be followed end-to-end:

1. Popup console (right-click the popup → Inspect → Console)
2. Service-worker console (`chrome://extensions` → service worker → Inspect)
3. Backend terminal where `jfc-serve` is running

Grep all three for the same trace id.

## Tests

```bash
pytest          # 22 tests, runs in mock mode (no API key needed)
```

`tests/conftest.py` forces `JFC_MOCK_LLM=1` so tests never hit Gemini.

## Project layout

```
src/job_filter_check/
  __init__.py
  main.py              FastAPI factory + middleware + routes
  cli.py               `jfc-serve` entry point
  settings.py          Env-driven config (JFC_*, GEMINI_API_KEY)
  logging_config.py    Trace-id-aware logger
  models.py            Pydantic mirror of TS types + posting + verdict
  compare/
    engine.py          Deterministic comparison (used in mock + tests)
  llm/
    client.py          Gemini wrapper + mock fallback
    prompts.py         System instructions for /extract and /analyze
```

## Environment variables

| Var | Default | Notes |
|---|---|---|
| `GEMINI_API_KEY` or `GOOGLE_API_KEY` | _(unset)_ | Real LLM. Without one, mock mode auto-enables. |
| `JFC_GEMINI_MODEL` | `gemini-2.5-flash` | Override the model. |
| `JFC_MOCK_LLM` | `0` | Force mock even with a key. |
| `JFC_HOST` | `127.0.0.1` | Bind address. |
| `JFC_PORT` | `8765` | Port. |
| `JFC_LOG_LEVEL` | `info` | Python log level. |
| `JFC_MAX_PAGE_CHARS` | `30000` | Truncate page text sent to the LLM. |
