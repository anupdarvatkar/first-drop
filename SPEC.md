# FirstDrop — Build Specification for Claude Code

> **How to use this file (for Claude Code):** This is the source of truth for the build. Work **phase by phase** (Section 12). At the start of each phase, re-read the relevant sections, propose a short plan, then implement. Do not start the next phase until the current phase's acceptance criteria pass. When a Twilio or Gemini API detail here conflicts with current official docs, follow the docs and note the change in `docs/decisions.md`. Ask before adding dependencies not listed in Section 4.

---

## 1. Product summary

**FirstDrop** — *Missed delivery? The courier calls FirstDrop hands-free. It phones the recipient live, agrees a policy-safe option and tells the courier what to do, all in about a minute.*

Entry for the Twilio Voice AI Hackathon (Devpost), **Track 1: Voice AI Agent**. Submission deadline **25 Jan 2027, 17:00 PT**. Must stay live for judges until **16 Feb 2027, 17:00 PT**.

Two voice surfaces share one decision layer:

1. **Courier line (inbound, hands-free dispatcher).** A courier at a door calls in: "Driver 7, stop 14, nobody home." The agent loads stop context, checks policy, and either decides immediately or contacts the recipient.
2. **Recipient leg (outbound).** While the courier stays on the line, the agent calls the recipient, offers only policy-allowed options, and records the choice.
3. **Result back to courier.** The agent tells the courier what to do ("Leave it with neighbour at number 12, take a photo"), sends the recipient an SMS confirmation, and closes the case.

**Core design principle:** *The policy engine decides; the LLM only converses.* The LLM never invents a delivery option. It can only offer and select options returned by the policy engine, and every selection is re-validated server-side.

### Non-goals
- No real carrier/WMS integration (synthetic data only).
- No payments, card data, or identity documents — ever.
- No user accounts; dashboard protected by a simple token.
- No mobile app.

---

## 2. Users and scenarios

| Actor | Channel | Goal |
|---|---|---|
| Courier | Inbound phone call (or browser softphone) | Resolve a failed delivery in < ~90 s without touching the phone screen |
| Recipient | Outbound call (PSTN or browser softphone) | Choose what happens to their parcel in one short call |
| Ops viewer / judge | Web dashboard + judge console | See live transcripts, decisions and reasons; trigger test scenarios |

### MVP scenarios (must work end to end)
- **S1 — Neighbour handoff.** Standard parcel, nobody home. Recipient answers, chooses neighbour at house 12 ("Sam"). Courier told to leave it with Sam at 12 and take a photo. SMS sent.
- **S2 — Guardrail.** Signature-required parcel. Recipient asks for "just leave it at the door". Agent politely declines (not allowed), offers neighbour-with-signature / pickup point / redelivery; recipient picks a redelivery slot. Courier told to keep the parcel and move on.
- **S3 — No answer.** Recipient doesn't pick up (or voicemail). After timeout, courier gets the policy default (pickup point named), SMS sent to recipient with what happened.
- **S4 — Pre-authorised.** Recipient's stored preference already allows a safe place for this parcel. Agent decides immediately without calling the recipient.

### Stretch scenarios
- Recipient says "I'm two minutes away" → WAIT option with max wait cap.
- Other courier intents: gate code doesn't work, address not found, parcel damaged.
- Deferred recipient callback (later, not live) with redelivery slot booking.
- Multilingual courier leg (e.g. Dutch/Polish), English recipient leg.

---

## 3. Architecture

```
            ┌──────────── Courier phone / browser softphone
            │  (PSTN inbound → POST /twiml/courier)
            ▼
   Twilio Conversation Relay  ◄──── wss /ws/relay ────►  RelaySession(role=courier)
                                                          │      │
                                                          │   CourierAgent (Gemini)
                                                          ▼
                                                     CaseOrchestrator ◄──► PolicyEngine
                                                          │      ▲           (pure Python)
                     Twilio REST: calls.create ◄──────────┘      │
                     (to recipient, url=/twiml/recipient?case=…)  │
                                                          │      │
   Twilio Conversation Relay  ◄──── wss /ws/relay ────►  RelaySession(role=recipient)
            ▲                                             RecipientAgent (Gemini)
            │
            └──────────── Recipient phone / browser softphone

   EventBus ──SSE /api/events──► React dashboard + judge console
   SQLite (synthetic data, cases, decisions, transcripts, metrics)
   Twilio Messaging (SMS confirmations)
```

### Key components
- **FastAPI app** (single process, asyncio). Serves TwiML webhooks, the Conversation Relay WebSocket, REST/SSE APIs, and the built frontend.
- **RelaySession**: one per Conversation Relay WebSocket. Parses Twilio messages, streams LLM output back as `text` tokens, handles interrupts and DTMF. Role (`courier` | `recipient`) and `case_id` arrive via `<Parameter>` → `setup.customParameters`.
- **Agents** (`CourierAgent`, `RecipientAgent`): system prompt + tool declarations + conversation history; call Gemini with streaming and function calling.
- **CaseOrchestrator**: owns the case state machine (Section 6), starts the recipient call, enforces timeouts, and pushes events into the courier session.
- **PolicyEngine**: deterministic rules; returns allowed options with reasons; validates any selection.
- **EventBus**: in-process pub/sub; feeds SSE stream for the dashboard and persists to SQLite.
- **Frontend** (Vite + React + Tailwind): Ops dashboard, Judge console, browser softphone (Twilio Voice JS SDK).

---

## 4. Tech stack

| Area | Choice |
|---|---|
| Language | Python 3.11+ |
| Web | FastAPI, Uvicorn (`websockets` backend) |
| LLM | Google Gemini via **`google-genai`** SDK (async, streaming, function calling). Model from env `GEMINI_MODEL`, default `gemini-2.5-flash` (as used by Twilio's starter kit); benchmark alternatives in Phase 1 |
| Telephony | `twilio` Python SDK (REST, TwiML helpers, request validation, access tokens) |
| Data | SQLite via `aiosqlite` + plain SQL, or `SQLModel` (pick one, record in decisions.md) |
| Config | `pydantic-settings`, `.env` |
| Frontend | Vite, React, TypeScript, Tailwind CSS, `@twilio/voice-sdk` |
| Tests | `pytest`, `pytest-asyncio`, `httpx` |
| Lint/format | `ruff` (lint + format) |
| Dev tunnel | ngrok |
| Hosting (Phase 5) | Google Cloud Run (min instances = 1, session affinity on, request timeout ≥ 15 min) or a small VM — must hold long-lived WebSockets |

**Do NOT use** Google ADK in the live call path (adds latency and hides control over streaming/cancellation). Call `google-genai` directly.

Reference starter kit (study, don't copy blindly): `github.com/rishabkumar7/twilio-cr-gemini-python` — FastAPI `/twiml` + `/ws` + Gemini + a tool in `tools.py`.

Dev machine is **Windows**: give PowerShell commands in README, avoid bash-only scripts, use `pathlib`.

---

## 5. Twilio integration details

### 5.1 TwiML — courier inbound
`POST /twiml/courier` (Twilio number's "A call comes in" webhook). Validate `X-Twilio-Signature`. Create a `case_id`-less session (case is created once the stop is identified).

```xml
<Response>
  <Connect action="{BASE}/twiml/relay-ended">
    <ConversationRelay url="wss://{HOST}/ws/relay"
        welcomeGreeting="FirstDrop. Which driver and stop?"
        welcomeGreetingInterruptible="any"
        interruptible="any"
        dtmfDetection="true"
        ttsProvider="{COURIER_TTS_PROVIDER}" voice="{COURIER_VOICE}"
        hints="stop,driver,neighbour,pickup point,safe place,nobody home,signature">
      <Parameter name="role" value="courier"/>
    </ConversationRelay>
  </Connect>
</Response>
```

### 5.2 TwiML — recipient outbound
Orchestrator places the call with REST `calls.create(to, from_, url={BASE}/twiml/recipient?case_id=…, status_callback={BASE}/twilio/call-status?case_id=…, status_callback_event=[initiated, ringing, answered, completed], timeout=RING_TIMEOUT_S, machine_detection="Enable")`. `/twiml/recipient` returns `<Connect><ConversationRelay …>` with `<Parameter name="role" value="recipient"/>` and `<Parameter name="case_id" value="…"/>`, a warmer recipient voice, and a welcome greeting that identifies FirstDrop and the shop. If `AnsweredBy` indicates a machine, return TwiML that `<Say>`s a short non-sensitive voicemail and hangs up; orchestrator treats it as NO_ANSWER.

For the browser softphone, `to` is `client:{identity}` instead of a phone number (Section 9).

### 5.3 Conversation Relay WebSocket messages (handle all)
From Twilio:
- `setup` — `sessionId`, `callSid`, `from`, `to`, `direction`, `customParameters` (our `role`, `case_id`).
- `prompt` — `voicePrompt`, `lang`, `last`. Act on `last == true`.
- `interrupt` — `utteranceUntilInterrupt`, `durationUntilInterruptMs`.
- `dtmf` — `digit`.
- `error` — `description`. Log + surface on dashboard.
- `info` — log.

To Twilio:
- `text` — `{type:"text", token, last}` streamed; set `last:true` on the final chunk of each reply. Use `interruptible:false` only for safety-critical sentences (e.g. "never asks for payment" disclosure).
- `end` — `{type:"end", handoffData: json-string}` to close a session (recipient leg after outcome confirmed).
- `play` — optional short earcon while waiting.
- `language` — stretch (multilingual).

`POST /twiml/relay-ended` receives the `<Connect action>` callback (`SessionStatus`, `HandoffData`, `ErrorCode`): record it, return `<Response><Hangup/></Response>`.

Invalid voice/provider combinations end the session with error 64101 — validate voice config at startup against an allowlist in config.

### 5.4 SMS
`messages.create` after every terminal outcome to the recipient. Short, no links except an optional demo tracking page. Example: "FirstDrop: your parcel from Bloom & Co was left with Sam at no. 12 at 14:32. Reply HELP for options." (Reply handling = out of scope.)

### 5.5 Security
- Validate `X-Twilio-Signature` on every Twilio webhook (use `PUBLIC_BASE_URL` for the URL being validated; ngrok/Cloud Run proxies change the host).
- Validate WebSocket connections: require `setup.accountSid == TWILIO_ACCOUNT_SID`; close otherwise.
- Secrets only in env; `.env` git-ignored; provide `.env.example`.
- Outbound PSTN calls only to numbers in `ALLOWED_OUTBOUND_NUMBERS` **or** via judge console with rate limits (Section 9). Never dial arbitrary numbers from LLM output — the recipient number always comes from the database.

---

## 6. Case state machine (CaseOrchestrator)

```
IDENTIFYING ──stop found──► CONTEXT_LOADED
CONTEXT_LOADED ──policy says auto-decide──► OUTCOME_DECIDED
CONTEXT_LOADED ──needs recipient──► RECIPIENT_DIALING
RECIPIENT_DIALING ──answered (human)──► RECIPIENT_CONNECTED
RECIPIENT_DIALING ──no-answer/busy/failed/machine/timeout──► NO_ANSWER
RECIPIENT_CONNECTED ──valid option selected──► OUTCOME_DECIDED
RECIPIENT_CONNECTED ──hangup without choice / leg timeout──► NO_ANSWER
NO_ANSWER ──apply policy default──► OUTCOME_DECIDED
OUTCOME_DECIDED ──courier informed + SMS sent──► CLOSED
any ──courier hangs up──► COURIER_GONE (finish recipient leg politely, SMS, CLOSED)
```

Timeouts (configurable): `RING_TIMEOUT_S=25`, `RECIPIENT_LEG_MAX_S=90`, `COURIER_WAIT_UPDATE_S=10`, `MAX_COURIER_WAIT_S=120`.

### Pushing events into the courier session
- Each `RelaySession` has an `asyncio.Queue` of orchestrator events.
- While the courier waits, send a short progress line every `COURIER_WAIT_UPDATE_S` ("Still ringing them…", "They've picked up, one moment."). These can be templates (no LLM) for latency.
- When the outcome is decided, inject a system event into the CourierAgent history (e.g. `[EVENT] outcome=NEIGHBOUR house=12 name=Sam instructions=photo`) and run an LLM turn to phrase it. If the LLM hasn't produced a first token in 1.5 s, send a template instead.
- If the agent is mid-reply when an event arrives, finish (or cancel if it's only a filler) before speaking the event.
- The courier can speak while waiting (e.g. "how long?"); the CourierAgent knows the case state via `get_case_status`.

---

## 7. Policy engine

Pure functions, no I/O, 100% unit-tested. Input: `Parcel`, `Recipient`, `Stop`, `Context` (attempt number, time). Output: list of `AllowedOption {code, label, params_required, reason}` + `default_on_no_answer` + `auto_decision` (or `None`) + `trace` (rules evaluated, result each).

**Option codes:** `NEIGHBOUR`, `SAFE_PLACE`, `PICKUP_POINT`, `REDELIVERY`, `WAIT` (stretch), `RETURN_TO_DEPOT`.

**Rules (MVP):**
| ID | Rule |
|---|---|
| R1 | `signature_required` → no `SAFE_PLACE`; `NEIGHBOUR` allowed only with neighbour signature |
| R2 | `age_restricted` → only `PICKUP_POINT` (ID check) or `REDELIVERY` |
| R3 | `declared_value >= HIGH_VALUE_EUR` (default 500) → only `PICKUP_POINT` or `REDELIVERY` |
| R4 | Recipient prefs: `safe_place_allowed` + `safe_place_location`; `neighbour_blocklist` (house numbers); if a pre-authorised option is allowed → `auto_decision` |
| R5 | `attempt_number >= 2` → `default_on_no_answer = PICKUP_POINT`, else `REDELIVERY` (next day) |
| R6 | Neighbour must be on the same street within ±10 house numbers and not blocklisted |

`validate_selection(option, params)` re-runs rules and rejects anything not allowed (the LLM's tool call is never trusted). Every evaluation is written to `decisions` with the trace.

---

## 8. Agents and LLM

### 8.1 Gemini client (`llm/gemini.py`)
- `google-genai` async client; `generate_content_stream` with `tools=[function_declarations]`; **disable automatic function calling** and run the tool loop ourselves.
- Stream text chunks to Conversation Relay as they arrive; buffer to word/sentence boundaries to avoid choppy TTS.
- Cancellation: every LLM turn runs as an `asyncio.Task`; on `interrupt` cancel it.
- History fix-up on interrupt: replace the last assistant message with `utteranceUntilInterrupt` so the model knows what the caller actually heard.
- Keep `temperature` low (0.3–0.5); cap output tokens per turn.
- Retry once on transient errors; on second failure speak a safe fallback line and log.

### 8.2 CourierAgent
- **Persona:** brisk dispatcher. Max ~15 words per turn. No pleasantries after the first turn.
- **Must:** identify driver + stop (read back the stop number; accept DTMF: `*` + stop digits + `#`), never offer an option not returned by tools, give one clear instruction at the end.
- **Tools:** `identify_stop(driver_id, stop_number)`, `get_allowed_options(case_id)`, `contact_recipient(case_id)`, `get_case_status(case_id)`, `confirm_courier_done(case_id)`; stretch: `report_issue(case_id, issue_type, note)`.

### 8.3 RecipientAgent
- **Persona:** warm, concise, polite. Max ~2 sentences per turn.
- **Opening:** "Hi, this is FirstDrop calling about your parcel from {shop}, tracking ending {last4}. Your courier is at your door right now — I can sort it out with you in a few seconds." Then offer the allowed options in plain language.
- **Must:** never ask for payment, card, passwords or ID numbers; if asked, say FirstDrop never asks for payment. Read back the choice before confirming ("Sam at number 12, is that right?"). Use `end` after confirming.
- **Tools:** `get_case_summary(case_id)`, `get_allowed_options(case_id)`, `select_option(case_id, option_code, params)`, `get_redelivery_slots(case_id)`, `end_call(case_id, reason)`.

### 8.4 Prompts
Store in `backend/app/prompts/*.md`, loaded at startup; include current case state JSON in each turn's context. Unit-test that both prompts contain the safety rules.

### 8.5 Text simulator (build early — test logic without phone calls)
`python -m app.sim --scenario S1` runs both agents in the terminal: you type as courier and as recipient (or `--auto-recipient "neighbour 12 Sam"`), same orchestrator, policy, and tools; LLM output printed instead of spoken. Used for prompt iteration and as a test harness.

---

## 9. Frontend

Vite + React + TS + Tailwind in `frontend/`; built assets served by FastAPI at `/`. Clean, high-contrast, works on a laptop screen for video recording.

### 9.1 Ops dashboard (`/dashboard`)
- Live case list; selecting a case shows: **two transcript panes side by side** (courier | recipient) updating in real time, state timeline, policy trace (rules + allowed options + chosen option + reason), SMS sent, and per-turn latency.
- Header KPIs: cases today, resolved at the door %, "re-delivery trips avoided" counter.
- Data via `GET /api/cases`, `GET /api/cases/{id}`, `GET /api/events` (SSE).
- Protected by `?token=DASHBOARD_TOKEN` (stored in localStorage; wrap in try/catch).

### 9.2 Judge console (`/judge`)
Goal: a judge with **one phone** can experience the full loop.
- Scenario cards S1–S4 with the driver ID, stop number, and what to say.
- **Mode A (default): judge = courier on their phone, recipient = browser softphone.** Judge clicks "Start scenario" → browser registers a Twilio Voice JS SDK client (`identity = judge-{random}`); judge dials the FirstDrop number and plays courier; the recipient leg rings **in the browser**. No outbound PSTN to unknown numbers.
- **Mode B: judge = recipient on their phone.** Judge enters their phone number; server simulates the courier side (scripted courier event, no courier call) and calls the judge as recipient. Rate-limited: max 3 calls per number per 24 h, global max per hour, global daily cap; E.164 validation; geo-permissions limited in Twilio console.
- **Mode C: both legs in the browser** (two softphone widgets) — cheapest for testing and for anyone without a phone.
- Token endpoint `POST /api/voice-token` issues short-lived Voice access tokens (Twilio API key/secret + TwiML App SID). The TwiML App's voice URL routes browser-originated calls to `/twiml/courier`.
- Show the "FirstDrop never asks for payment" note on the page.

### 9.3 Public landing (`/`)
One screen: pitch, phone number, link to judge console, short architecture image.

---

## 10. Data model (SQLite) and seed data

Tables: `drivers`, `routes`, `stops`, `parcels`, `recipients`, `recipient_prefs`, `pickup_points`, `redelivery_slots`, `cases`, `case_events`, `decisions`, `transcript_turns` (case_id, leg, speaker, text, ts, interrupted), `turn_metrics` (case_id, leg, prompt_end_ts, first_token_ts, llm_ms, tool_ms), `sms_log`, `rate_limits`.

`python -m app.seed` creates a deterministic dataset: 2 drivers, 1 route each of ~20 stops on a fictional Amsterdam-style street ("Keizersgracht" style fictional names — avoid real addresses/people), parcels covering S1–S4 (standard, signature-required, age-restricted, high-value, pre-authorised safe place), 3 pickup points, slots for next 3 days. Recipient phone numbers come from env (`DEMO_RECIPIENT_PHONE`) or `client:` identities for judge mode. Shops are fictional (e.g. "Bloom & Co", "Northwind Books").

---

## 11. Observability, latency and quality

- Structured JSON logs (`case_id`, `leg`, `session_id`, `call_sid`).
- Per turn: time from `prompt(last=true)` → first `text` token sent; LLM time; tool time. Show p50/p95 on dashboard. **Target: p50 first-token < 900 ms**, p95 < 1.5 s.
- Fillers: when a tool call will take > 300 ms (or always for `contact_recipient`), send a short filler first ("Checking that stop…").
- Error handling: STT gibberish → ask once to repeat, then offer DTMF; LLM failure → template fallback; recipient leg failure → NO_ANSWER path; WebSocket drop → log, mark case, courier gets SMS-free spoken fallback if still connected.

---

## 12. Build phases and acceptance criteria

### Phase 0 — Scaffold (target 15 Dec)
- Repo layout (Section 13), `pyproject.toml`/`requirements.txt`, ruff, pytest, `.env.example`, MIT `LICENSE`, README skeleton with Windows (PowerShell) setup and "How this was built" section, `CLAUDE.md` (Section 14), `docs/decisions.md` with seed entries D-001–D-005, `docs/prior-work.md` (Section 16).
- **AC:** `pytest` passes (placeholder test); `uvicorn app.main:app` serves `/healthz`; disclosure, decision log and prior-work files exist.

### Phase 1 — Single echo agent over Conversation Relay (target 18 Dec)
- `/twiml/courier`, `/ws/relay`, Gemini streaming, interrupt handling, latency metric logging.
- **AC:** Calling the Twilio number via ngrok gives a natural conversation with Gemini; barging in stops speech and the next answer reflects the interruption; first-token latency logged for every turn. Benchmark 2 Gemini models, record in `docs/decisions.md`.

### Phase 2 — Policy engine, data, text simulator (target 3 Jan)
- Seed data, PolicyEngine with R1–R6 + `validate_selection`, decisions logging, CourierAgent + RecipientAgent with tools, orchestrator state machine **in text simulator**.
- **AC:** S1–S4 pass end to end in `app.sim` (automated test with scripted inputs + mocked LLM, plus one manual run with real Gemini). Policy unit tests cover every rule incl. negative cases; LLM attempting a disallowed option is rejected.

### Phase 3 — Two-leg live bridge (target 10 Jan) — **riskiest**
- Outbound recipient call, status callbacks, machine detection, timeouts, progress updates to courier, event injection, SMS, `end` on recipient leg.
- **AC:** Real phones: S1, S2, S3 work end to end; courier never hears > 10 s of silence; courier hang-up mid-flow handled; recipient interrupting mid-sentence handled.

### Phase 4 — Dashboard, judge console, softphone (target 17 Jan)
- SSE event stream, dashboard UI, judge console Modes A–C, voice token endpoint, rate limiting, landing page.
- **AC:** Judge with one phone completes S1 via Mode A; Mode C works with no phone; Mode B rate limits enforced (tests); dashboard shows both transcripts live + policy trace + latency.

### Phase 5 — Deploy, harden, polish (target 22 Jan)
- Dockerfile, Cloud Run (or VM) deploy, `PUBLIC_BASE_URL` config, Twilio webhook signature validation verified in prod, usage triggers, budget alert, voice tuning, prompt polish, `docs/architecture.md` + diagram, README with judge instructions.
- **AC:** All MVP scenarios pass against the deployed URL 5 times in a row; p50 first-token < 900 ms; no secrets in repo (`git grep` check); license visible in GitHub About.

### Phase 6 — Submission support (target 24 Jan)
- Demo seed reset command (`python -m app.seed --reset`), a "demo mode" that pins S1/S2 data for video recording, Devpost text draft in `docs/submission.md` (what it does, who it's for, how it uses Twilio, "How this was built" disclosure, and a summary of `docs/prior-work.md`).

Stretch only after Phase 5 AC pass.

---

## 13. Repository layout

```
firstdrop/
  CLAUDE.md
  README.md
  LICENSE                      # MIT
  .env.example
  Dockerfile
  backend/
    pyproject.toml
    app/
      main.py                  # FastAPI app, routes mount, static frontend
      config.py                # pydantic-settings
      db.py
      seed.py
      sim.py                   # text simulator
      twilio_routes/
        twiml.py               # /twiml/courier, /twiml/recipient, /twiml/relay-ended
        status.py              # /twilio/call-status
        security.py            # signature validation
      relay/
        session.py             # RelaySession: WS protocol, streaming, interrupts, DTMF
        protocol.py            # pydantic models for CR messages
      agents/
        base.py                # tool loop, history, cancellation
        courier.py
        recipient.py
        tools.py               # tool schemas + handlers
      prompts/
        courier.md
        recipient.md
      llm/
        gemini.py
      orchestrator/
        case_manager.py        # state machine, timeouts, event queues
        events.py              # EventBus + SSE
      policy/
        engine.py
        rules.py
        models.py
      telephony/
        calls.py               # outbound calls
        sms.py
        voice_token.py
      api/
        cases.py               # dashboard REST + SSE
        judge.py               # judge console endpoints, rate limits
    tests/
  frontend/
    src/pages/{Landing,Dashboard,Judge}.tsx
    src/components/{TranscriptPane,PolicyTrace,Softphone,Timeline,Kpis}.tsx
  docs/
    architecture.md
    decisions.md               # decision log (SPEC 16.2)
    prior-work.md              # relationship to Oct 2026 POC (SPEC 16.3)
    submission.md
```

---

## 14. CLAUDE.md content (create in Phase 0)

- Project: FirstDrop — see `SPEC.md` (this file) for scope; work phase by phase.
- Commands (PowerShell): create venv, install, `ruff check . ; ruff format .`, `pytest`, run server, run simulator, seed DB, `ngrok http 8080`.
- Conventions: async everywhere in the call path; no blocking I/O in WS handlers; type hints; pydantic models for all external messages; small modules; policy code pure and fully tested.
- Rules: never put secrets in code or logs; never let LLM output choose a phone number or bypass `validate_selection`; run tests before declaring a phase done.
- Decision log: whenever you deviate from SPEC, choose between alternatives, or find an API behaving differently from SPEC, propose a `docs/decisions.md` entry (template in SPEC 16.2) and ask the author to confirm.
- Prompts and policy rules are author-owned: propose changes, never change them silently.
- Do not copy code from the earlier Parcel Exception Decision Layer POC; if the author asks to reuse any, record it in `docs/prior-work.md`.
- Keep the README "How this was built" section accurate.
- Don't add dependencies outside SPEC Section 4 without asking.

---

## 15. Environment variables (`.env.example`)

```
PUBLIC_BASE_URL=https://xxxx.ngrok-free.app
TWILIO_ACCOUNT_SID=
TWILIO_AUTH_TOKEN=
TWILIO_PHONE_NUMBER=+1...
TWILIO_API_KEY_SID=
TWILIO_API_KEY_SECRET=
TWILIO_TWIML_APP_SID=
GOOGLE_API_KEY=
GEMINI_MODEL=gemini-2.5-flash
COURIER_TTS_PROVIDER=ElevenLabs
COURIER_VOICE=
RECIPIENT_TTS_PROVIDER=ElevenLabs
RECIPIENT_VOICE=
DEMO_RECIPIENT_PHONE=+...
ALLOWED_OUTBOUND_NUMBERS=+...,+...
DASHBOARD_TOKEN=
HIGH_VALUE_EUR=500
RING_TIMEOUT_S=25
RECIPIENT_LEG_MAX_S=90
COURIER_WAIT_UPDATE_S=10
MAX_COURIER_WAIT_S=120
JUDGE_CALLS_PER_NUMBER_PER_DAY=3
JUDGE_CALLS_GLOBAL_PER_HOUR=20
JUDGE_CALLS_GLOBAL_PER_DAY=100
```

Voices: choose from Twilio's Conversation Relay voice configuration docs; pick two clearly different voices (courier: crisp/neutral; recipient: warm). Validate at startup.

---

## 16. AI-assisted development disclosure and decision log

The hackathon rules don't restrict AI coding tools, but they require the work to be the entrant's original work, and judging may include automated AI analysis. This project is built with Claude Code under the author's direction. Be transparent about that, and keep a visible record of the author's design decisions.

### 16.1 Disclosure (README + Devpost)
Add a section **"How this was built"** to `README.md` (Phase 0 skeleton, finalised in Phase 6). Keep it short and factual:

> FirstDrop was built by Anup [surname] with Claude Code (Anthropic) as the coding assistant. The author defined the product concept, architecture, policy rules, call flows, prompts and acceptance criteria (see `SPEC.md` and `docs/decisions.md`), and reviewed and tested all code. Claude Code generated most of the implementation under that direction. Runtime AI: Google Gemini (conversation) via Twilio Conversation Relay.

- Reuse the same paragraph, shortened, in `docs/submission.md` (Devpost "Built with" / description).
- Do not overstate or understate who wrote what; keep it accurate as the project evolves.
- Keep `SPEC.md` in the repo root: it is evidence of authored design.
- Git: keep Claude Code's default `Co-Authored-By` commit trailer (consistent with the disclosure). Use clear commit messages per phase (`phase-1: …`).

### 16.2 Decision log (`docs/decisions.md`)
Create in Phase 0 with this template; append one entry per meaningful decision. Claude Code must **propose** an entry whenever it deviates from SPEC, picks between alternatives, or hits an API behaviour that differs from SPEC; the author confirms or edits it.

```markdown
# Decision log

## D-001 — <short title>
- **Date:** YYYY-MM-DD
- **Phase:** 0–6
- **Decided by:** Author | Author, proposed by Claude Code
- **Context:** what problem or question came up
- **Options considered:** A / B / (C)
- **Decision:** what we chose
- **Why:** the reasoning (latency, safety, cost, simplicity, judging criteria)
- **Consequences:** what this affects; follow-ups
```

Seed entries to write in Phase 0 (from decisions already made):
- D-001 Python + FastAPI + Gemini via `google-genai` (not ADK) in the live call path.
- D-002 Conversation Relay (not Gemini Live / Media Streams) for both legs.
- D-003 Policy engine decides, LLM only converses; server-side `validate_selection`.
- D-004 Judge console uses browser softphone (Voice JS SDK) to avoid outbound PSTN to unknown numbers.
- D-005 Synthetic data only; fictional shops, streets and people.

### 16.3 Prior-work changelog (`docs/prior-work.md`)
Hackathon rules: a project that existed before the Submission Period (1 Dec 2026) is eligible only if significantly modified after that date, and the updates must be explained. Some ideas come from the author's earlier "Parcel Exception Decision Layer" POC (Oct 2026). Create this file in Phase 0:

```markdown
# Relationship to prior work

**Prior work:** Parcel Exception Decision Layer POC (Oct 2026) — <one-line description; stack: React, FastAPI, Google ADK + Gemini>.

**Reused (concepts / code):** <e.g. exception categories, rule ideas> — state whether any code was copied.

**New since 1 Dec 2026:** voice channel via Twilio Conversation Relay; two-leg courier/recipient orchestration; outbound recipient calls; new policy engine (R1–R6) with server-side validation; Gemini streaming tool loop with interrupt handling; SMS confirmations; ops dashboard; judge console with browser softphone; deployment.
```
- Default: write FirstDrop code fresh in this repo; do not copy code from the POC. If anything is copied, list the files here.
- Summarise this file in the Devpost description (Phase 6).

### 16.4 Review discipline (author)
- At the end of each phase: read the diff, run tests, make the S1–S4 calls yourself, and note anything you changed by hand in the decision log.
- Prompts (`backend/app/prompts/*.md`) and policy rules (`policy/rules.py`) are author-owned: Claude Code may propose changes but must call them out explicitly.

---

## 17. Submission checklist (hackathon rules)
- Uses Conversation Relay (required product) ✔ — mention prominently.
- Public repo with source, assets, setup instructions; open-source license visible in repo About.
- Demo video < 3 min on YouTube, live call within first 10–15 s; no third-party trademarks or unlicensed music.
- Phone number + judge console link + any credentials in submission.
- All materials in English.
- Explain what was newly built after 1 Dec 2026 vs any prior parcel-exception work.
- Keep number, host and model keys live and funded until 16 Feb 2027 17:00 PT.
- README "How this was built" disclosure present and accurate (Section 16.1).
- `docs/decisions.md` up to date; `docs/prior-work.md` complete and summarised in the Devpost text (Sections 16.2–16.3).
- Licence notices kept for any starter-kit or open-source code that was reused.
