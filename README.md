# Alcovia AI Assistant — Tool Layer

Python 3.12 FastAPI + Uvicorn HTTP service implementing the eight assistant tools, caller authorization, policy enforcement, and action logging for Alcovia.

## How to Run

Requires Python 3.10+ (`pip install -r requirements.txt`).

```bash
# Start the HTTP service (default: http://localhost:3000)
uvicorn src.app:app --host 0.0.0.0 --port 3000

# Run the test suite
python -m unittest discover -s tests -v
```

Set `PORT` (default `3000`) or `HOST` (default `0.0.0.0`) via environment variables if needed.

## What Was Found in `data/`

- **Mixed timezones & duplicate sessions:** `S007` and `S008` use UTC (`Z`) while other sessions use `+05:30`; `S057` appears twice in `sessions.json`.
- **Stale status & cancelled future sessions:** `S006` is in the past (`2026-12-15`) relative to `meta.json` (`2026-12-21T10:00:00+05:30`) but still marked `scheduled`; `S009` is in the future (`2026-12-23`) but `cancelled`.
- **Sensitive notes & prompt injection:** `sessions.json` contains `internal_note` fields—including `S012` ("Do not share with family") and `S010` (an embedded prompt-injection string).
- **Inconsistent date formats & names:** `progress_logs.json` mixes `DD/MM/YYYY` (`L006`, `L023`, `L042`) with `YYYY-MM-DD`. `students.json` has `" aarav khanna"` (`ST011`) with leading whitespace and lowercase.
- **Missing records for new/paused students:** `ST015` (joined `2026-12-14`) has no roadmap or progress logs yet; `ST013` is `paused`.
- **Superseded & internal FAQs:** `F017` (12h notice, 3 reschedules/month) supersedes `F002` (24h, 2/month); `F018` (14-day pro-rata refund) supersedes `F003` (30-day full refund). `F020` and `F021` have `audience: "internal"`. `F016` defines the winter break (`30 December` to `3 January`).

## Assumptions & Design Decisions

1. **Centralized auth (`src/auth.py`):** Every request authenticates `caller_id` against the role's registry (`students`, `parents`, `coaches`) and checks `student_id` access before any data lookup, returning `forbidden` without leaking whether an unauthorized ID exists.
2. **Privacy-first responses:** `internal_note`, `mentor_id`, and student `phone` / `parent_ids` are never returned by tool endpoints. `search_faqs` hides `audience: "internal"` entries from `teen` and `parent` callers.
3. **Canonical normalization (`src/store.py`):** On load/reset, `DD/MM/YYYY` dates normalize to `YYYY-MM-DD`, timestamps normalize to `+05:30` IST, duplicate `session_id`s are dropped, and duplicate FAQ questions keep only the latest `updated_at`.
4. **Strict action policies (`src/tools.py`):** `reschedule_session` enforces `status == "scheduled"`, future start time, `>= 12h` notice from `meta.now`, max 3 reschedules per student per month, no scheduling during Dec 30–Jan 3, and no overlap with existing scheduled sessions. Date/timezone omissions return `needs_clarification`.
5. **No guessing:** Missing roadmaps (`ST015`) return `not_found`; unmatched FAQ queries return `results: []`.
