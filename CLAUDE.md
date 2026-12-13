# CLAUDE.md

## Project
FirstDrop — Twilio Voice AI Hackathon entry. [SPEC.md](SPEC.md) is the source of truth for scope.
Work **phase by phase** (SPEC section 12): re-read the relevant sections, propose a short plan, wait
for approval, implement, and don't start the next phase until the current phase's acceptance
criteria pass.

## Commands (Windows PowerShell 5.1 — no `&&`; use `;`)
All Python commands run from `backend/` with the venv active.

```powershell
cd backend
python -m venv .venv                # create venv (once)
.\.venv\Scripts\Activate.ps1        # activate
pip install -e ".[dev]"             # install app + dev tools
ruff check . ; ruff format .        # lint + format
pytest                              # tests
uvicorn app.main:app --port 8080    # run server
python -m app.sim --scenario S1     # text simulator (Phase 2+)
python -m app.seed                  # seed DB (Phase 2+)
ngrok http 8080                     # dev tunnel (separate terminal)
```

## Conventions
- Async everywhere in the call path; no blocking I/O in WebSocket handlers (wrap the sync `twilio` SDK in `asyncio.to_thread`).
- Type hints everywhere; pydantic models for all external messages (Twilio, Conversation Relay, API).
- Small modules, following the layout in SPEC section 13.
- Policy code (`app/policy/`) is pure (no I/O) and fully unit-tested, including negative cases.
- Use `pathlib` for paths; no bash-only scripts.

## Rules
- Never put secrets in code, logs or commits. `.env` is git-ignored; keep `.env.example` in sync with `app/config.py`.
- Never let LLM output choose a phone number or bypass `validate_selection`. Recipient numbers always come from the database.
- Run `pytest` and `ruff check .` before declaring a phase done.
- Don't add dependencies outside SPEC section 4 without asking.

## Decision log
Whenever you deviate from SPEC, choose between alternatives, or find an API behaving differently from
SPEC, **propose** an entry for [docs/decisions.md](docs/decisions.md) (template in SPEC 16.2) and ask
the author to confirm. Don't record it as decided until they do.

## Author-owned files
- Prompts (`backend/app/prompts/*.md`) and policy rules (`backend/app/policy/rules.py`): propose changes and call them out explicitly; never change them silently.
- Do not copy code from the earlier Parcel Exception Decision Layer POC. If the author asks to reuse any, record it in [docs/prior-work.md](docs/prior-work.md).
- Keep the README "How this was built" section accurate as the project evolves.

## Git
- Never commit directly to `main`. Do each feature/phase on a branch (`feature/phase-N-<short-name>`), push the branch, and merge it into `main` only when the feature is done (acceptance criteria pass), then push `main`. After merging, delete the feature branch locally and on GitHub (`git branch -d <branch>; git push origin --delete <branch>`).
- Commit messages per phase: `phase-N: …`. Keep the `Co-Authored-By` trailer.
- PowerShell 5.1 splits native-command arguments at embedded double quotes: write commit messages to a file and use `git commit -F <file>`.
