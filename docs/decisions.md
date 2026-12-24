# Decision log

One entry per meaningful decision (SPEC section 16.2). Claude Code proposes an entry whenever it
deviates from SPEC, picks between alternatives, or finds an API behaving differently from SPEC; the
author confirms or edits it.

Template:

```markdown
## D-NNN — <short title>
- **Date:** YYYY-MM-DD
- **Phase:** 0–6
- **Decided by:** Author | Author, proposed by Claude Code
- **Context:** what problem or question came up
- **Options considered:** A / B / (C)
- **Decision:** what we chose
- **Why:** the reasoning (latency, safety, cost, simplicity, judging criteria)
- **Consequences:** what this affects; follow-ups
```

---

## D-001 — Python + FastAPI + Gemini via `google-genai` (not ADK) in the live call path
- **Date:** 2026-12-13 (recorded; decided before the build started)
- **Phase:** 0
- **Decided by:** Author
- **Context:** Both voice legs need an LLM that streams tokens, calls tools and can be cancelled the moment a caller barges in.
- **Options considered:** A) Google ADK agents / B) `google-genai` SDK called directly with our own tool loop
- **Decision:** B — Python 3.11+, FastAPI (asyncio, single process), `google-genai` async streaming with automatic function calling disabled.
- **Why:** ADK adds latency and hides control over streaming, cancellation and history. Barge-in handling needs us to cancel an in-flight turn and rewrite the last assistant message to what the caller actually heard.
- **Consequences:** We own the tool loop, cancellation and history fix-up (`agents/base.py`, `llm/gemini.py`). ADK stays out of the call path.

## D-002 — Twilio Conversation Relay (not Gemini Live / Media Streams) for both legs
- **Date:** 2026-12-13 (recorded; decided before the build started)
- **Phase:** 0
- **Decided by:** Author
- **Context:** We need speech-to-text, text-to-speech and interruption handling on two simultaneous phone legs.
- **Options considered:** A) Conversation Relay / B) Media Streams + Gemini Live (audio-native) / C) Media Streams + our own STT/TTS
- **Decision:** A — Conversation Relay on both the courier and recipient legs.
- **Why:** Twilio handles STT, TTS and barge-in, so we exchange only text over a WebSocket. Simpler and lower risk, the same agent logic can run in the text simulator, and it is the hackathon's required product.
- **Consequences:** Less control over raw audio; voices limited to the Conversation Relay provider/voice allowlist (validated at startup). One `RelaySession` per leg.

## D-003 — Policy engine decides, LLM only converses
- **Date:** 2026-12-13 (recorded; decided before the build started)
- **Phase:** 0
- **Decided by:** Author
- **Context:** An LLM on a live call could offer or accept a delivery option that breaks carrier policy (e.g. leaving a signature-required parcel at the door).
- **Options considered:** A) Encode the rules in the prompt / B) Deterministic policy engine whose output the LLM can only choose from, re-validated server-side
- **Decision:** B — a pure-Python `PolicyEngine` (rules R1–R6) returns the allowed options; every selection goes through `validate_selection` on the server.
- **Why:** Safety, auditability and determinism. A disallowed option can never be offered or chosen, whatever the model outputs, and every decision has a trace.
- **Consequences:** Agents work only through tools; every evaluation is written to `decisions` with its trace. Policy code stays pure and fully unit-tested. Phone numbers always come from the database, never from LLM output.

## D-004 — Judge console uses a browser softphone (Twilio Voice JS SDK)
- **Date:** 2026-12-13 (recorded; decided before the build started)
- **Phase:** 0
- **Decided by:** Author
- **Context:** Judges should experience the full two-leg loop, often with only one phone, without us dialling unknown numbers.
- **Options considered:** A) Outbound PSTN calls to judge-supplied numbers / B) Browser softphone for one or both legs
- **Decision:** B as the default (Mode A: judge is the courier on their phone and the recipient leg rings in the browser; Mode C: both legs in the browser). Mode B (judge as recipient on their phone) only with strict rate limits.
- **Why:** Avoids the cost, abuse risk and geo-permission problems of outbound PSTN calls to unknown numbers, and still works for a judge with one phone or none.
- **Consequences:** Needs a voice-token endpoint, a TwiML App, `client:` identities as recipient targets, and rate limiting plus E.164 validation for Mode B. SMS cannot reach `client:` identities, so a fallback is needed in judge mode.

## D-005 — Synthetic data only
- **Date:** 2026-12-13 (recorded; decided before the build started)
- **Phase:** 0
- **Decided by:** Author
- **Context:** The demo needs realistic drivers, stops, parcels and recipients.
- **Options considered:** A) Real or anonymised carrier data / B) Fully synthetic, deterministic seed data
- **Decision:** B — fictional shops (e.g. "Bloom & Co", "Northwind Books"), fictional Amsterdam-style streets and people, generated by `python -m app.seed`.
- **Why:** Privacy, trademark safety, reproducible demos, and no dependency on a real carrier or WMS integration.
- **Consequences:** Calls and SMS go only to configured demo numbers or `client:` identities. No payments, card data or ID documents, ever.

## D-006 — Gemini model for live calls
- **Date:** 2026-12-20
- **Phase:** 1
- **Decided by:** Author, proposed by Claude Code
- **Context:** SPEC 4 defaults to `gemini-2.5-flash` and asks for a benchmark of alternatives in Phase 1. SPEC 11 targets p50 first token < 900 ms end to end, so the LLM's share must leave room for STT, TTS and network.
- **Options considered:** `gemini-2.5-flash` / `gemini-3.5-flash` (both on Vertex AI, D-011, thinking budget 0)
- **Decision:** `gemini-2.5-flash` in `us-central1` (`GEMINI_MODEL` unchanged).
- **Why:** Lowest and most consistent time to first token. `python -m app.bench --runs 20`, one unmeasured warm-up call per model, echo prompt, project `aiops-503619`, 2026-12-20 (ms):

  | Location | Model | TTFT p50 | TTFT p95 | Total p50 | Total p95 |
  |---|---|---|---|---|---|
  | us-central1 | gemini-2.5-flash | 407 | 495 | 590 | 680 |
  | global | gemini-2.5-flash | 512 | 638 | 579 | 756 |
  | global | gemini-3.5-flash | 668 | 963 | 799 | 1100 |
  | us-central1 | gemini-3.5-flash | 404 Not Found (not available to the project in this region) | | | |

- **Consequences:** `GEMINI_MODEL=gemini-2.5-flash`, `GOOGLE_CLOUD_LOCATION=us-central1`. Measured from a developer machine, so production latency (Cloud Run in `us-central1`) needs checking in Phase 5. The benchmark measures speed only: re-benchmark `gemini-3.5-flash` (on `global`) in Phase 2 if tool selection quality is poor. Earlier runs without a warm-up showed p95 of about 2.8 s for whichever model ran first; `app.bench` now makes one unmeasured warm-up call per model.

## D-007 — Gemini thinking budget 0 on live calls
- **Date:** 2026-12-13
- **Phase:** 1
- **Decided by:** Author, proposed by Claude Code
- **Context:** Gemini 2.5 Flash thinks by default, which delays the first token.
- **Options considered:** A) model default / B) thinking off (`thinking_budget=0`), configurable
- **Decision:** B — new env var `GEMINI_THINKING_BUDGET`, default `0` (`-1` = model default).
- **Why:** Latency; short conversational turns don't need reasoning, and policy decisions are deterministic code, not LLM reasoning (D-003).
- **Consequences:** Revisit if tool selection quality suffers in Phase 2; models that reject a 0 budget need `-1` or a different setting.

## D-008 — Validate the WebSocket handshake signature as well as accountSid
- **Date:** 2026-12-13
- **Phase:** 1
- **Decided by:** Author, proposed by Claude Code
- **Context:** SPEC 5.5 validates WebSockets via `setup.accountSid`. Twilio's docs say Conversation Relay also sends `X-Twilio-Signature` on the WebSocket handshake, but don't say which URL is signed.
- **Options considered:** A) accountSid only / B) accountSid + handshake signature
- **Decision:** B. `accountSid` is always enforced. The signature is checked against the `wss://` and `https://` forms of the relay URL and the result logged, but not enforced (`ENFORCE_WS_SIGNATURE = False`) until a real call confirms which URL matches.
- **Why:** Rejects forged connections before any LLM work; accountSid alone is not secret.
- **Consequences:** After the first real call, check the `ws_signature` log line and switch enforcement on.
- **Update 2026-12-21 (Author confirmed):** a real call (ngrok, inbound courier leg) logged `ws_signature: valid` for the `wss://…/ws/relay` form. The signature is now enforced and only the `wss://` form is accepted; a missing, wrong or `https://`-form signature closes the socket with 1008 before `accept`. `ENFORCE_WS_SIGNATURE` was removed. In production `PUBLIC_BASE_URL` must match the host Twilio connects to, or every call is rejected.

## D-009 — Parse webhook bodies with the standard library (no python-multipart)
- **Date:** 2026-12-13
- **Phase:** 1
- **Decided by:** Author, proposed by Claude Code
- **Context:** FastAPI's `Form`/`request.form()` needs `python-multipart`, which isn't in SPEC 4.
- **Options considered:** A) add python-multipart / B) `urllib.parse.parse_qsl` on the raw body
- **Decision:** B.
- **Why:** Twilio webhooks are plain URL-encoded forms; no new dependency needed.
- **Consequences:** Repeated keys collapse to the last value (Twilio voice webhooks don't repeat keys).

## D-010 — Two small modules beyond the SPEC 13 layout
- **Date:** 2026-12-13
- **Phase:** 1
- **Decided by:** Author, proposed by Claude Code
- **Context:** Structured logging and TTS-friendly chunking don't fit an existing module cleanly.
- **Options considered:** A) fold into `main.py` / `relay/session.py` / B) separate modules
- **Decision:** B — `app/observability.py` (JSON logs with call context) and `app/relay/chunker.py` (whole-word chunking). Also `app/bench.py` for the Phase 1 benchmark, and `create_app()` in `main.py` so tests can inject settings and a fake LLM.
- **Why:** Small, single-purpose modules (CLAUDE.md conventions); easier to test.
- **Consequences:** None beyond layout.

## D-011 — Gemini via Vertex AI with ADC (API key kept as an option)
- **Date:** 2026-12-20
- **Phase:** 1
- **Decided by:** Author, proposed by Claude Code
- **Context:** SPEC 4/15 assume `GOOGLE_API_KEY` (Gemini Developer API). The author wants to use a Google Cloud project and authenticate with `gcloud`.
- **Options considered:** A) API key only / B) Vertex only / C) both, selected by `GOOGLE_GENAI_USE_VERTEXAI`
- **Decision:** C, with Vertex as the author's setup in `us-central1`. New env vars `GOOGLE_GENAI_USE_VERTEXAI`, `GOOGLE_CLOUD_PROJECT`, `GOOGLE_CLOUD_LOCATION` (default `us-central1`). Settings are passed to `genai.Client` explicitly (`make_genai_client`), so the SDK's own environment lookup never picks the backend.
- **Why:** No long-lived key in `.env`; the Cloud Run service account works without extra setup; billing goes through the GCP project. Same SDK, so no new dependency. `us-central1` is the project's gcloud default and a natural Cloud Run region.
- **Consequences:** Developers need `gcloud auth application-default login`, the Vertex AI API enabled and the Vertex AI User role. If credentials can't be loaded the server still starts and every turn speaks the fallback line (`llm_unavailable` logged). Model availability and latency vary by region, so the D-006 benchmark runs on Vertex; on Vertex, `python -m app.bench --list` shows Google's publisher catalogue, not what the project can call (`gemini-2.5-flash-lite` is listed but returned 404 in `us-central1` and `global`), so confirm a candidate by benchmarking it.

## D-012 — Warm up the Gemini client at server start
- **Date:** 2026-12-21
- **Phase:** 1
- **Decided by:** Author, proposed by Claude Code
- **Context:** On the first real test call, the first completed turn took 2300 ms to first token, while later turns took 421–640 ms. As in the D-006 benchmark, the first Gemini request in a process pays for connection setup and fetching the ADC credentials.
- **Options considered:** A) do nothing / B) warm up when each call connects (`relay_setup`) / C) one warm-up request at server start
- **Decision:** C. The FastAPI lifespan starts `GeminiClient.warm_up()` as a background task: one tiny request, logged as `llm_warmup` (`ok` with `ms`, or `failed`). It never raises and doesn't delay startup; it is cancelled on shutdown if still running.
- **Why:** Takes the cost off the courier's first sentence at almost no expense (one short request per process start). B would add a request to every call.
- **Consequences:** A call arriving within a few seconds of startup can still pay the cost (warm-up measured 3.9 s against Vertex locally). If the connection goes idle for long, the cost may come back; revisit with Cloud Run in Phase 5 (min instances, keep-alive).

## D-013 — Seed the agent's history with the welcome greeting
- **Date:** 2026-12-21
- **Phase:** 1
- **Decided by:** Author, proposed by Claude Code
- **Context:** Twilio speaks the Conversation Relay `welcomeGreeting` itself, so the greeting never reached the agent's history. On the 2026-12-21 test call the caller said "Yes." over the greeting after hearing "FirstDrop."; Gemini saw only "Yes." and invented "Okay, I'll go ahead and book that for you."
- **Options considered:** A) describe the greeting in the system prompt / B) seed the history with a stand-in caller turn `(call connected)` and the greeting as the agent's turn
- **Decision:** B. `Agent(greeting=...)` starts the history with both turns; the stand-in is needed because Gemini expects a conversation to open with a user turn. Interrupts apply to the greeting like any reply (trimmed to what was heard, dropped if nothing was heard). Trimming keeps the opening. `COURIER_GREETING` lives in `app/agents/base.py` and the TwiML route uses the same constant.
- **Why:** The model knows what it already asked, and the existing interrupt handling covers the greeting with no special case. A could not reflect a cut-off greeting and would mean changing the author-owned prompt.
- **Consequences:** Every courier-leg request carries two extra short turns. Verified on Vertex: a cut-off greeting followed by "Yes." now gets "How can I help you today?". Phase 3 adds a recipient greeting the same way.

## D-014 — Data access: `aiosqlite` with plain SQL (no ORM)
- **Date:** 2026-12-21
- **Phase:** 2
- **Decided by:** Author, proposed by Claude Code
- **Context:** SPEC 4 allows SQLite via `aiosqlite` + plain SQL or `SQLModel`, and asks for one to be picked and recorded.
- **Options considered:** A) `aiosqlite` + plain SQL / B) `SQLModel` (SQLAlchemy async session)
- **Decision:** A. One module (`app/db.py`) with typed functions (e.g. `get_stop()`, `insert_case_event()`) that return pydantic models; schema in one SQL file; a test checks the schema and models match. No migrations: `python -m app.seed --reset` rebuilds the database.
- **Why:** `aiosqlite` is already a dependency; about 15 small tables with simple key lookups and inserts; the pure policy engine needs pydantic models either way; every database round trip stays visible in the call path, avoiding async ORM pitfalls (e.g. lazy-loaded relationships raising at runtime); the schema and queries are easy to review.
- **Consequences:** More hand-written SQL and row mapping; SQL mistakes surface in tests, not the editor; the schema is described twice (SQL and models), guarded by a test. **Scope note:** this is a choice for a hackathon (single process, SQLite, synthetic data, short timeline) and not a recommendation to adopt as-is in an enterprise context. There, a managed database, an ORM or query builder with typed queries, versioned schema migrations (e.g. Alembic), connection pooling and data-retention rules would need to be considered.

## D-015 — Policy gaps in SPEC 7: depot fallback, auto-decide scope, combined restrictions
- **Date:** 2026-12-21
- **Phase:** 2
- **Decided by:** Author, proposed by Claude Code
- **Context:** SPEC 7 lists `RETURN_TO_DEPOT` as an option code but no rule produces it; R4 says "if a pre-authorised option is allowed → `auto_decision`" without saying which options can be pre-authorised; R2 and R3 can both apply to one parcel.
- **Options considered:** per gap, see Decision.
- **Decision:** (1) `RETURN_TO_DEPOT` is never offered to the recipient; it is only the fallback when no other option is possible (e.g. the no-answer default isn't allowed). (2) Only a pre-authorised **safe place** triggers `auto_decision` (S4); no pre-authorised neighbour. (3) Restrictions combine by intersection: an option must be allowed by every rule that applies (R2 + R3 → pickup point or redelivery).
- **Why:** Keeps the recipient's choices to real delivery outcomes; matches S4 exactly; intersection is the safe reading when two rules restrict the same parcel.
- **Consequences:** Encoded in `app/policy/rules.py` (author-owned) with unit tests for each case.

## D-016 — Recipient leg behind a `RecipientChannel` interface
- **Date:** 2026-12-21
- **Phase:** 2
- **Decided by:** Author (approved with the Phase 2 plan), proposed by Claude Code
- **Context:** Phase 2 must run S1–S4 end to end in the text simulator; Phase 3 replaces the simulated recipient with a real outbound call. The orchestrator should not change between the two.
- **Options considered:** A) build the orchestrator around Twilio calls and fake them in the simulator / B) a small interface the orchestrator calls, with a simulator implementation now and a Twilio one in Phase 3
- **Decision:** B. `CaseManager.contact_recipient()` runs `RecipientChannel.contact(case_id, manager)` as a background task; the channel reports `recipient_answered()` / `recipient_unreachable()`; choices go through `select_option()` (always `validate_selection`); returning without a choice is NO_ANSWER. Timers (ring, leg, courier wait cap, progress lines) live in the manager and are cancelled on a decision; the leg itself is cancelled only on timeout, courier hang-up or shutdown, so the recipient can still hear a confirmation.
- **Why:** Same state machine, policy checks and logging in the simulator, the tests and live calls.
- **Consequences:** Phase 3 adds `TwilioRecipientChannel` (outbound call, status callbacks, machine detection) behind this interface. Courier hang-up currently cancels the recipient leg; finishing it politely and sending the SMS (SPEC 6) comes with the Twilio channel in Phase 3.

## D-017 — Agent tools are bound to the call's case (no `case_id` argument)
- **Date:** 2026-12-21
- **Phase:** 2
- **Decided by:** Author, proposed by Claude Code
- **Context:** SPEC 8.2/8.3 list tools such as `get_allowed_options(case_id)` and `select_option(case_id, option_code, params)`.
- **Options considered:** A) the model passes `case_id` / B) tools are created per call and bound to that call's case
- **Decision:** B. Courier tools act on the case opened by `identify_stop`; recipient tools are created for one case. No tool takes a `case_id`.
- **Why:** The model can never read or change another case, and can't get an ID wrong.
- **Consequences:** Tool signatures differ from SPEC 8.2/8.3 by the missing `case_id`.

## D-018 — The server starts the recipient call from `identify_stop`
- **Date:** 2026-12-21
- **Phase:** 2
- **Decided by:** Author, proposed by Claude Code
- **Context:** In the first real-Gemini simulator run the courier agent said "I'll call the recipient" without calling `contact_recipient` (S1, S2; S3 only on the next turn). A prompt change fixed it in 1 of 3 runs.
- **Options considered:** A) prompt wording only / B) start the call in code when `identify_stop` opens a case that policy hasn't already decided
- **Decision:** B. `identify_stop` calls `CaseManager.contact_recipient()` and reports "calling now" (or why it can't); `contact_recipient` is removed from the courier's tools. `courier.md` step 3 now says to tell the courier and wait; step 5 says to lead with "they didn't answer" when that's the outcome (author-approved prompt changes).
- **Why:** "The policy engine decides; the LLM only converses": whether to phone the recipient follows from policy, so it shouldn't depend on the model. Saves a model round trip before the call starts.
- **Consequences:** Deviation from the SPEC 8.2 tool list. After the change, S1–S4 completed end to end with real Gemini (`python -m app.sim --auto`).

## D-019 — Machine detection: 5 s limit, `unknown` treated as a person
- **Date:** 2026-12-24
- **Phase:** 3
- **Decided by:** Author, proposed by Claude Code
- **Context:** SPEC 5.2 asks for `machine_detection="Enable"` (synchronous). Twilio fetches `/twiml/recipient` only after detection finishes, and its default `MachineDetectionTimeout` is 30 s, so the recipient would hear silence after answering. When detection times out, `AnsweredBy` is `unknown`.
- **Options considered:** A) Twilio defaults / B) `MachineDetectionTimeout=5`, `unknown` → connect / C) asynchronous detection (connect at once, hang up later if it was a machine)
- **Decision:** B. `AMD_TIMEOUT_S = 5` in `app/telephony/calls.py`; only `machine_*` and `fax` answers get the voicemail. C stays an option if the delay is noticeable on real calls.
- **Why:** Keeps the delay after "hello" short; a person who says nothing at first is still a person, and a wrongly connected voicemail ends by the leg timeout anyway.
- **Consequences:** Some machines answered as `unknown` will reach the recipient agent; the leg timeout (`RECIPIENT_LEG_MAX_S`) applies. Check the delay on the Phase 3 real-phone runs.

## D-020 — Ring timeout stops once Twilio reports the call answered
- **Date:** 2026-12-24
- **Phase:** 3
- **Decided by:** Author, proposed by Claude Code
- **Context:** The `CaseManager` ring timeout (`RING_TIMEOUT_S`, 25 s) runs from dialling. With synchronous machine detection, a recipient who answers at 22 s is still "dialling" from our side until detection finishes, so the timeout could hang up on a person.
- **Options considered:** A) mark the recipient connected on the `in-progress` status callback / B) a "picked up" flag that only stops the ring timeout
- **Decision:** B. `/twilio/call-status` with `in-progress` calls `CaseManager.recipient_picked_up()`; the case stays `RECIPIENT_DIALING` until `/twiml/recipient` says it is a person.
- **Why:** The courier is only told "they've picked up" for a person, not a voicemail. The courier wait cap (`MAX_COURIER_WAIT_S`) still bounds the wait.
- **Consequences:** Small addition to the D-016 interface (`recipient_picked_up`), unused by the simulator channel.

## D-021 — Prompts read once at startup
- **Date:** 2026-12-24
- **Phase:** 3
- **Decided by:** Author, proposed by Claude Code
- **Context:** `load_prompt()` read the prompt file from disk each time an agent was built, which on live calls happens inside the WebSocket handler (CLAUDE.md: no blocking I/O there).
- **Options considered:** A) read per agent / B) cache with `lru_cache` and load both prompts in `create_app`
- **Decision:** B, as SPEC 8.4 says ("loaded at startup").
- **Why:** No file I/O in the call path.
- **Consequences:** Editing a prompt needs a server restart (uvicorn `--reload` does this).

## D-022 — Courier progress line every 8 s (not 10 s)
- **Date:** 2026-12-24
- **Phase:** 3
- **Decided by:** Author, proposed by Claude Code
- **Context:** Phase 3 AC: the courier never hears more than 10 s of silence. SPEC 6 sets `COURIER_WAIT_UPDATE_S=10`; a line every 10 s, plus the time to speak it, leaves gaps longer than 10 s.
- **Options considered:** A) keep 10 / B) 8 / C) shorter still
- **Decision:** B. Default `COURIER_WAIT_UPDATE_S=8` in `config.py`, `Timeouts` and `.env.example`. The timeout settings are now floats so tests can use sub-second values.
- **Why:** Leaves room for TTS and network delay under 10 s without repeating "Still ringing them" too often.
- **Consequences:** Check the gaps in the logs on the real-phone runs.

## D-023 — Courier hanging up after hearing the outcome closes the case normally
- **Date:** 2026-12-24
- **Phase:** 3
- **Decided by:** Author, proposed by Claude Code
- **Context:** SPEC 6 has `OUTCOME_DECIDED ──courier informed + SMS sent──► CLOSED` and `any ──courier hangs up──► COURIER_GONE`. A courier who hangs up straight after hearing the instruction, without saying "done", matches both.
- **Options considered:** A) any hang-up is COURIER_GONE / B) after the outcome was delivered → CLOSED; before → COURIER_GONE
- **Decision:** B. "Delivered" means the outcome event has been taken off the courier's queue to be spoken (or the policy decided at `identify_stop` and the instruction came back in that reply).
- **Why:** Hanging up after the instruction is the normal end of a call; COURIER_GONE should mean the courier left before knowing what to do, which is what the dashboard should flag.
- **Consequences:** An outcome cut off mid-sentence by the hang-up still counts as delivered.

## D-024 — Keypad stop entry reaches the courier agent as text
- **Date:** 2026-12-24
- **Phase:** 3
- **Decided by:** Author, proposed by Claude Code
- **Context:** SPEC 8.2: accept DTMF `*` + stop digits + `#`.
- **Options considered:** A) look up the stop in code from the digits / B) pass `(typed on keypad) stop 14` to the agent as the caller's words
- **Decision:** B, with one added line in `courier.md` step 1 (author-approved) telling the agent what such a line means. Digits typed before `*` are ignored; at most 6 digits.
- **Why:** The driver number is usually still needed, and the agent already handles that conversation; one path for spoken and typed stops.
- **Consequences:** A model round trip as for speech. Typed lines are kept in the transcript as they were given to the agent.

## D-025 — Outcome when the courier leaves before hearing it
- **Date:** 2026-12-24
- **Phase:** 3
- **Decided by:** Author, proposed by Claude Code
- **Context:** SPEC 6 has `any ──courier hangs up──► COURIER_GONE` but does not say what happens to the parcel, or to a recipient still on the line.
- **Options considered:** A) keep any outcome already chosen / B) always fall back to the policy default / C) keep the chosen outcome only if it doesn't need the courier at the door, otherwise use the policy default (`default_on_no_answer`)
- **Decision:** C. Neighbour and safe place need the courier; redelivery and pickup point don't. The fallback is recorded with `decided_by="courier_gone"`. A recipient on the line hears what happens instead (model-worded, fixed sentence as fallback), choices after that are refused, and the leg is hung up after at most 30 s. A recipient call still ringing is cancelled. A line in `recipient.md` (author-approved, flow step 7) tells the agent how to handle this event.
- **Why:** The recipient and the SMS must only be told what will actually happen to the parcel.
- **Consequences:** The case goes COURIER_GONE → CLOSED; the dashboard can flag it by `decided_by`.

## D-026 — Outcome SMS sent at close, with shorter wording
- **Date:** 2026-12-24
- **Phase:** 3
- **Decided by:** Author, proposed by Claude Code
- **Context:** SPEC 5.4 sends the SMS with the outcome; its example includes a delivery time and "Reply HELP for options".
- **Options considered:** A) send when the outcome is decided / B) send when the case closes (courier said done, or hung up)
- **Decision:** B. The text is built from fixed templates filled from the validated outcome (never model output), to the same allow-listed number as the call, and logged in `sms_log` (a failed send is logged as `failed` and doesn't affect the case). The wording drops the time and "Reply HELP".
- **Why:** If the courier leaves before hearing a neighbour choice, the outcome changes (D-025); sending at close means the text matches what happens. No time: the server has no Amsterdam time zone without adding `tzdata`. No "Reply HELP": replies aren't handled.
- **Consequences:** The text arrives a few seconds after the courier's call ends rather than at decision time.
