# FirstDrop

**Missed delivery? The courier calls FirstDrop hands-free. It phones the recipient live, agrees a
policy-safe option and tells the courier what to do, all in about a minute.**

Entry for the Twilio Voice AI Hackathon, Track 1: Voice AI Agent. Built on **Twilio Conversation
Relay** with Google Gemini.

> **Status:** Phase 3 in progress (live two-leg bridge: the phone line runs the courier agent, calls the recipient, relays the outcome and texts the recipient; real-phone acceptance runs still to come). See [SPEC.md](SPEC.md) for the full design and build phases.

## How it works

- **Courier line (inbound):** a courier at the door calls in ("Driver 7, stop 14, nobody home").
- **Recipient leg (outbound):** while the courier stays on the line, FirstDrop calls the recipient
  and offers only options the policy engine allows.
- **Result:** the courier gets one clear instruction, the recipient gets an SMS, and the case closes.

The policy engine decides; the LLM only converses. Every selection is re-validated server-side.

## Setup (Windows, PowerShell)

Requires Python 3.11+.

```powershell
git clone https://github.com/anupdarvatkar/first-drop.git
cd first-drop
Copy-Item .env.example .env        # then fill in your values

cd backend
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
```

### Run

```powershell
# from backend/, with the venv active
uvicorn app.main:app --port 8080
# check: Invoke-RestMethod http://127.0.0.1:8080/healthz
```

Expose it to Twilio during development (separate terminal):

```powershell
ngrok http 8080
```

### Call it over the phone (local dev)

1. Start ngrok (`ngrok http 8080`) and note the `https://…ngrok-free.app` URL. A free ngrok
   static domain keeps it the same between runs.
2. In `.env` (repo root) set at least: `PUBLIC_BASE_URL` (the ngrok URL, no trailing slash),
   `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, and Gemini access (see below). Leave
   `COURIER_VOICE` empty for Twilio's default voice.
3. Start the server: `uvicorn app.main:app --port 8080` (restart it after changing `.env`).
4. In the Twilio Console, open your phone number and set **A call comes in** to
   *Webhook*, `https://<your-ngrok-host>/twiml/courier`, HTTP POST.
5. Call the number. The server logs one JSON line per event; look for `turn_latency`
   (per-turn latency), `caller_interrupted` (barge-in) and `ws_signature` (must be `valid`:
   the relay WebSocket is rejected without a valid Twilio signature).

Webhooks with a missing or wrong `X-Twilio-Signature` get 403, so `PUBLIC_BASE_URL` must match the
URL Twilio calls exactly.

### Gemini access

Either **Vertex AI** (default for this project) or a **Gemini API key**:

```powershell
# Vertex AI: sign in once with Application Default Credentials
gcloud auth application-default login
gcloud services enable aiplatform.googleapis.com --project <your-project>
```

Then in `.env`: `GOOGLE_GENAI_USE_VERTEXAI=true`, `GOOGLE_CLOUD_PROJECT=<your-project>`,
`GOOGLE_CLOUD_LOCATION=us-central1`. Your account needs the **Vertex AI User** role. On Cloud Run the
service account is used instead, so no key is stored anywhere.

Or set `GOOGLE_GENAI_USE_VERTEXAI=false` and `GOOGLE_API_KEY=<key>` to use the Gemini Developer API.

If Gemini isn't configured (or credentials can't be loaded) the server still starts, logs
`llm_unavailable`, and every turn speaks the fallback line. On success it logs `llm_configured`, then `llm_warmup` once a background warm-up request
has finished (so the first call doesn't pay for connection setup).

### Data and text simulator

```powershell
# from backend/, with the venv active
python -m app.seed                 # create and seed the SQLite database (DATABASE_PATH)
python -m app.seed --reset         # rebuild it from scratch

python -m app.sim --scenario S1                     # type as the courier and the recipient
python -m app.sim --scenario S2 --auto              # scripted lines, real Gemini
python -m app.sim --scenario S1 --auto-recipient "neighbour 12 Sam|yes"
python -m app.sim --scenario S3 --auto --no-answer  # recipient doesn't pick up
```

Scenarios S1–S4 (SPEC 2) run on fictional seed data: driver 7, stops 14–17. The simulator uses the
same orchestrator, policy engine and tools as live calls; type `/hangup` to hang up.

### Gemini latency benchmark

```powershell
# from backend/, with the venv active and Gemini access set up (above)
python -m app.bench --list                                   # Gemini models (on Vertex: the catalogue; benchmark to confirm access)
python -m app.bench --models gemini-2.5-flash <other-model> --runs 10
```

### Test and lint

```powershell
# from backend/, with the venv active
pytest
ruff check . ; ruff format .
```

## Project docs

- [SPEC.md](SPEC.md) — build specification (source of truth)
- [docs/decisions.md](docs/decisions.md) — decision log
- [docs/prior-work.md](docs/prior-work.md) — relationship to the earlier POC

## How this was built

FirstDrop was built by Anup Darvatkar with Claude Code (Anthropic) as the coding assistant. The
author defined the product concept, architecture, policy rules (SPEC 7), call flows and acceptance
criteria (see [SPEC.md](SPEC.md) and [docs/decisions.md](docs/decisions.md)); Claude Code drafted
the rule code and agent prompts from the SPEC, and the author reviewed and approved them. The author
reviewed and tested all code. Claude Code generated most of the implementation under that
direction. Runtime AI: Google Gemini (conversation) via Twilio Conversation Relay.

## License

[MIT](LICENSE)
