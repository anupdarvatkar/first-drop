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
