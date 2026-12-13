# FirstDrop

**Missed delivery? The courier calls FirstDrop hands-free. It phones the recipient live, agrees a
policy-safe option and tells the courier what to do, all in about a minute.**

Entry for the Twilio Voice AI Hackathon, Track 1: Voice AI Agent. Built on **Twilio Conversation
Relay** with Google Gemini.

> **Status:** Phase 0 (scaffold). See [SPEC.md](SPEC.md) for the full design and build phases.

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

FirstDrop was built by Anup TODO-AUTHOR with Claude Code (Anthropic) as the coding assistant. The
author defined the product concept, architecture, policy rules, call flows, prompts and acceptance
criteria (see [SPEC.md](SPEC.md) and [docs/decisions.md](docs/decisions.md)), and reviewed and
tested all code. Claude Code generated most of the implementation under that direction. Runtime AI:
Google Gemini (conversation) via Twilio Conversation Relay.

## License

[MIT](LICENSE)
