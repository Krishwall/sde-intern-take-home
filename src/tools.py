from __future__ import annotations

import re
from datetime import timedelta
from typing import Any, Callable

from src.auth import Caller, fail, require_student_access
from src.store import DataStore, format_ist, normalize_date, parse_new_datetime

TWELVE_HOURS = timedelta(hours=12)
MAX_RESCHEDULES_PER_MONTH = 3

_STOP_WORDS = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "by", "can", "do", "does",
    "for", "from", "get", "how", "i", "if", "in", "is", "it", "me", "my",
    "of", "on", "or", "the", "there", "to", "we", "what", "when", "where",
    "who", "why", "with", "you", "your",
})

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "list_students",
        "description": (
            "List the students the caller is authorized to view or act for "
            "(self for teen, linked children for parent, assigned students for coach). "
            "Call this first when you need a student_id or when a caller refers to a student by name. "
            "Returns an empty list if the optional name filter matches none of the caller's accessible students. "
            "Errors: invalid_request (bad argument type), forbidden (unrecognized caller)."
        ),
        "parameters": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "name": {
                    "type": "string",
                    "description": "Optional case-insensitive substring to filter accessible students by name (e.g. 'Aarav').",
                }
            },
        },
    },
    {
        "name": "get_roadmap",
        "description": (
            "Retrieve a student's personal roadmap: goals, milestones, statuses (done, in_progress, not_started), and due dates. "
            "Requires student_id; call list_students first if you only have a name. "
            "Errors: forbidden (caller cannot access this student), not_found (student has no roadmap yet, e.g. newly onboarded), invalid_request."
        ),
        "parameters": {
            "type": "object",
            "additionalProperties": False,
            "required": ["student_id"],
            "properties": {
                "student_id": {
                    "type": "string",
                    "description": "Unique student ID (e.g. 'ST001').",
                }
            },
        },
    },
    {
        "name": "list_sessions",
        "description": (
            "List mentor sessions for a student, sorted by start time (earliest first). "
            "Use status='upcoming' for future scheduled sessions, status='past' for sessions at or before current time, "
            "or omit status to see all sessions (including cancelled). Internal coach notes are never exposed. "
            "Errors: forbidden (caller cannot access this student), invalid_request (invalid status value or missing student_id)."
        ),
        "parameters": {
            "type": "object",
            "additionalProperties": False,
            "required": ["student_id"],
            "properties": {
                "student_id": {
                    "type": "string",
                    "description": "Unique student ID (e.g. 'ST001').",
                },
                "status": {
                    "type": "string",
                    "enum": ["upcoming", "past"],
                    "description": "Optional filter: 'upcoming' (future scheduled sessions), 'past' (at or before now), or omit for all.",
                },
            },
        },
    },
    {
        "name": "get_progress",
        "description": (
            "Retrieve dated progress log entries for a student, sorted chronologically (earliest first). "
            "Both 'from' and 'to' are inclusive YYYY-MM-DD dates; omit either or both for an open-ended range. "
            "Errors: forbidden (caller cannot access this student), invalid_request (malformed date or from > to)."
        ),
        "parameters": {
            "type": "object",
            "additionalProperties": False,
            "required": ["student_id"],
            "properties": {
                "student_id": {
                    "type": "string",
                    "description": "Unique student ID (e.g. 'ST012').",
                },
                "from": {
                    "type": "string",
                    "description": "Optional inclusive start date in YYYY-MM-DD format.",
                },
                "to": {
                    "type": "string",
                    "description": "Optional inclusive end date in YYYY-MM-DD format.",
                },
            },
        },
    },
    {
        "name": "search_faqs",
        "description": (
            "Search Alcovia program FAQs using a natural-language question or keywords. "
            "Returns the most relevant current policy entries (superseded older policies are excluded, "
            "and internal coach-only FAQs are hidden from teens and parents). "
            "Returns an empty list if no FAQ answers the query; do not guess when results are empty. "
            "Errors: invalid_request (missing or empty query), forbidden (unrecognized caller)."
        ),
        "parameters": {
            "type": "object",
            "additionalProperties": False,
            "required": ["query"],
            "properties": {
                "query": {
                    "type": "string",
                    "description": "The question or keywords to search for (e.g. 'how long is a mentor session').",
                }
            },
        },
    },
    {
        "name": "reschedule_session",
        "description": (
            "Move an upcoming scheduled session to a new date and time. "
            "Enforces program policy: session must be scheduled and in the future, requires at least 12 hours' notice "
            "before the current session start, at most 3 reschedules per student per calendar month, "
            "new_datetime must be in the future and outside the winter break (30 Dec to 3 Jan), "
            "and must not overlap another scheduled session. "
            "Errors: not_found (unknown session_id), forbidden (caller cannot act for that student), "
            "needs_clarification (new_datetime missing time or timezone), invalid_request (policy violation or bad input)."
        ),
        "parameters": {
            "type": "object",
            "additionalProperties": False,
            "required": ["session_id", "new_datetime"],
            "properties": {
                "session_id": {
                    "type": "string",
                    "description": "Unique session ID to reschedule (e.g. 'S005').",
                },
                "new_datetime": {
                    "type": "string",
                    "description": "New start time as a full ISO-8601 datetime with timezone offset (e.g. '2026-12-28T17:30:00+05:30').",
                },
            },
        },
    },
    {
        "name": "escalate_to_coach",
        "description": (
            "Create a follow-up task for the student's assigned guidance coach "
            "(e.g. mentor change request, schedule conflict, or sensitive concern). "
            "Requires student_id, a concise reason, and a clear summary of what the coach needs to act on. "
            "Errors: forbidden (caller cannot act for this student), invalid_request (missing or empty reason/summary)."
        ),
        "parameters": {
            "type": "object",
            "additionalProperties": False,
            "required": ["student_id", "reason", "summary"],
            "properties": {
                "student_id": {
                    "type": "string",
                    "description": "Unique student ID (e.g. 'ST009').",
                },
                "reason": {
                    "type": "string",
                    "description": "Short category or reason code (e.g. 'mentor_change', 'schedule_conflict').",
                },
                "summary": {
                    "type": "string",
                    "description": "Detailed context and preferences for the coach.",
                },
            },
        },
    },
    {
        "name": "log_feedback",
        "description": (
            "Record feedback or a complaint about the program, workshop, or session for a student. "
            "Errors: forbidden (caller cannot act for this student), invalid_request (missing or empty text)."
        ),
        "parameters": {
            "type": "object",
            "additionalProperties": False,
            "required": ["student_id", "text"],
            "properties": {
                "student_id": {
                    "type": "string",
                    "description": "Unique student ID (e.g. 'ST010').",
                },
                "text": {
                    "type": "string",
                    "description": "The feedback or complaint text.",
                },
            },
        },
    },
]


def _ok(data: dict[str, Any]) -> dict[str, Any]:
    return {"ok": True, "data": data}


def _format_session(s: dict[str, Any]) -> dict[str, Any]:
    return {
        "session_id": s["session_id"],
        "student_id": s["student_id"],
        "type": s["type"],
        "mentor_name": s["mentor_name"],
        "start": s["start"],
        "duration_min": s["duration_min"],
        "status": s["status"],
        "summary": s["summary_for_family"] if s.get("summary_for_family") else None,
    }


def _is_winter_break(ist_date_str: str) -> bool:
    mmdd = ist_date_str[5:]
    return mmdd >= "12-30" or mmdd <= "01-03"


def _tokenize(text: str) -> list[str]:
    cleaned = re.sub(r"[^a-z0-9\s]", " ", text.lower())
    return [t for t in cleaned.split() if len(t) > 1 and t not in _STOP_WORDS]


def _stem(token: str) -> str:
    if token.endswith("ing") and len(token) > 5:
        return token[:-3]
    if token.endswith("ies") and len(token) > 4:
        return token[:-3] + "y"
    if token.endswith("es") and len(token) > 4:
        return token[:-2]
    if token.endswith("s") and len(token) > 3:
        return token[:-1]
    return token


def handle_list_students(
    store: DataStore, caller: Caller, args: dict[str, Any]
) -> dict[str, Any]:
    filter_name: str | None = None
    raw_name = args.get("name")
    if raw_name is not None:
        if not isinstance(raw_name, str):
            return fail("invalid_request", "Argument 'name' must be a string.")
        trimmed = raw_name.strip().lower()
        if trimmed:
            filter_name = trimmed

    students = []
    for sid in sorted(caller.allowed_student_ids):
        s = store.students_by_id.get(sid)
        if not s:
            continue
        if filter_name and filter_name not in s["name"].lower():
            continue
        students.append({
            "student_id": s["student_id"],
            "name": s["name"],
            "grade": s["grade"],
            "coach_id": s["coach_id"],
            "status": s["status"],
        })

    return _ok({"students": students})


def handle_get_roadmap(
    store: DataStore, caller: Caller, args: dict[str, Any]
) -> dict[str, Any]:
    sid, err = require_student_access(caller, args.get("student_id"))
    if err:
        return err

    roadmap = store.roadmaps_by_student_id.get(sid)
    if not roadmap:
        return fail("not_found", f"No roadmap found for student '{sid}'.")

    return _ok({
        "student_id": roadmap["student_id"],
        "updated_at": roadmap["updated_at"],
        "goals": roadmap["goals"],
    })


def handle_list_sessions(
    store: DataStore, caller: Caller, args: dict[str, Any]
) -> dict[str, Any]:
    sid, err = require_student_access(caller, args.get("student_id"))
    if err:
        return err

    status_filter = args.get("status")
    if status_filter is not None and status_filter not in ("upcoming", "past"):
        return fail(
            "invalid_request",
            "Argument 'status' must be 'upcoming', 'past', or omitted.",
        )

    matching = []
    for s in store.sessions_by_id.values():
        if s["student_id"] != sid:
            continue
        if status_filter == "upcoming":
            if s["status"] != "scheduled" or s["start_dt"] <= store.now_dt:
                continue
        elif status_filter == "past":
            if s["start_dt"] > store.now_dt:
                continue
        matching.append(s)

    matching.sort(key=lambda s: s["start_dt"])
    return _ok({"sessions": [_format_session(s) for s in matching]})


def handle_get_progress(
    store: DataStore, caller: Caller, args: dict[str, Any]
) -> dict[str, Any]:
    sid, err = require_student_access(caller, args.get("student_id"))
    if err:
        return err

    from_date: str | None = None
    if args.get("from") is not None:
        from_date = normalize_date(args["from"])
        if not from_date:
            return fail("invalid_request", "Argument 'from' must be a valid YYYY-MM-DD date.")

    to_date: str | None = None
    if args.get("to") is not None:
        to_date = normalize_date(args["to"])
        if not to_date:
            return fail("invalid_request", "Argument 'to' must be a valid YYYY-MM-DD date.")

    if from_date and to_date and from_date > to_date:
        return fail("invalid_request", "Date range is invalid: 'from' must not be after 'to'.")

    entries = [
        {
            "log_id": e["log_id"],
            "student_id": e["student_id"],
            "date": e["date"],
            "text": e["text"],
        }
        for e in store.progress_logs
        if e["student_id"] == sid
        and (from_date is None or e["date"] >= from_date)
        and (to_date is None or e["date"] <= to_date)
    ]
    entries.sort(key=lambda e: (e["date"], e["log_id"]))
    return _ok({"entries": entries})


def handle_search_faqs(
    store: DataStore, caller: Caller, args: dict[str, Any]
) -> dict[str, Any]:
    raw_query = args.get("query")
    if not isinstance(raw_query, str) or not raw_query.strip():
        return fail("invalid_request", "Argument 'query' must be a non-empty string.")

    query_lower = raw_query.strip().lower()
    query_stems = {_stem(t) for t in _tokenize(query_lower)}
    if not query_stems:
        return _ok({"results": []})

    scored: list[tuple[int, dict[str, Any]]] = []
    for faq in store.faqs:
        if caller.role != "coach" and faq["audience"] != "all":
            continue

        q_lower = faq["question"].lower()
        q_stems = {_stem(t) for t in _tokenize(q_lower)}
        a_stems = {_stem(t) for t in _tokenize(f"{faq['answer']} {faq.get('category', '')}")}

        score = 10 if query_lower in q_lower else 0
        q_matches = 0
        a_matches = 0
        for stem in query_stems:
            if stem in q_stems:
                q_matches += 1
                score += 3
            elif stem in a_stems:
                a_matches += 1
                score += 1

        if q_matches == 0 and a_matches == 0:
            continue
        if len(query_stems) >= 3 and (q_matches + a_matches) < 2 and q_matches == 0:
            continue

        scored.append((score, faq))

    scored.sort(key=lambda item: (-item[0], item[1]["updated_at"]), reverse=False)
    # Sort descending by score, then descending by updated_at.
    scored.sort(key=lambda item: (item[0], item[1]["updated_at"]), reverse=True)

    return _ok({
        "results": [
            {
                "faq_id": faq["faq_id"],
                "question": faq["question"],
                "answer": faq["answer"],
                "updated_at": faq["updated_at"],
            }
            for _, faq in scored
        ]
    })


def handle_reschedule_session(
    store: DataStore, caller: Caller, args: dict[str, Any]
) -> dict[str, Any]:
    raw_sid = args.get("session_id")
    if not isinstance(raw_sid, str) or not raw_sid.strip():
        return fail("invalid_request", "Missing or invalid session_id.")

    session_id = raw_sid.strip()
    session = store.sessions_by_id.get(session_id)
    if not session:
        return fail("not_found", f"Session '{session_id}' was not found.")

    _, err = require_student_access(caller, session["student_id"])
    if err:
        return err

    if session["status"] != "scheduled":
        return fail(
            "invalid_request",
            f"Cannot reschedule session '{session_id}' because its status is '{session['status']}'.",
        )

    if session["start_dt"] <= store.now_dt:
        return fail(
            "invalid_request",
            f"Cannot reschedule session '{session_id}' because it has already occurred.",
        )

    if session["start_dt"] - store.now_dt < TWELVE_HOURS:
        return fail(
            "invalid_request",
            f"Session '{session_id}' starts within 12 hours and cannot be rescheduled "
            "(minimum 12 hours' notice required).",
        )

    new_dt, err_code, err_msg = parse_new_datetime(args.get("new_datetime"))
    if err_code or new_dt is None:
        return fail(err_code or "invalid_request", err_msg or "Invalid datetime.")

    if new_dt <= store.now_dt:
        return fail("invalid_request", "Cannot reschedule a session to a time in the past.")

    if new_dt == session["start_dt"]:
        return fail(
            "invalid_request",
            "New datetime must be different from the current session start time.",
        )

    new_ist_date = new_dt.date().isoformat()
    if _is_winter_break(new_ist_date):
        return fail(
            "invalid_request",
            f"Cannot schedule a session on {new_ist_date}: no sessions are held during "
            "the winter break (30 December to 3 January).",
        )

    month_key = store.now_dt.strftime("%Y-%m")
    if store.get_reschedule_count(session["student_id"], month_key) >= MAX_RESCHEDULES_PER_MONTH:
        return fail(
            "invalid_request",
            f"Student '{session['student_id']}' has reached the monthly limit of "
            f"{MAX_RESCHEDULES_PER_MONTH} reschedules.",
        )

    new_end = new_dt + timedelta(minutes=session["duration_min"])
    for other in store.sessions_by_id.values():
        if other["session_id"] == session_id:
            continue
        if other["student_id"] != session["student_id"] or other["status"] != "scheduled":
            continue
        other_start = other["start_dt"]
        other_end = other_start + timedelta(minutes=other["duration_min"])
        if new_dt < other_end and other_start < new_end:
            return fail(
                "invalid_request",
                f"New time overlaps with existing session '{other['session_id']}' at {other['start']}.",
            )

    previous_start = session["start"]
    session["start_dt"] = new_dt
    session["start"] = format_ist(new_dt)
    store.increment_reschedule_count(session["student_id"], month_key)

    store.append_action_log({
        "action": "reschedule_session",
        "caller_id": caller.caller_id,
        "role": caller.role,
        "session_id": session["session_id"],
        "student_id": session["student_id"],
        "previous_start": previous_start,
        "new_start": session["start"],
    })

    return _ok({"session": _format_session(session)})


def handle_escalate_to_coach(
    store: DataStore, caller: Caller, args: dict[str, Any]
) -> dict[str, Any]:
    sid, err = require_student_access(caller, args.get("student_id"))
    if err:
        return err

    reason = args.get("reason")
    summary = args.get("summary")
    if not isinstance(reason, str) or not reason.strip():
        return fail("invalid_request", "Argument 'reason' must be a non-empty string.")
    if not isinstance(summary, str) or not summary.strip():
        return fail("invalid_request", "Argument 'summary' must be a non-empty string.")

    student = store.students_by_id.get(sid)
    if not student:
        return fail("not_found", f"Student '{sid}' was not found.")

    task_id = store.next_task_id()
    clean_reason = reason.strip()
    clean_summary = summary.strip()

    store.append_action_log({
        "action": "escalate_to_coach",
        "caller_id": caller.caller_id,
        "role": caller.role,
        "task_id": task_id,
        "student_id": sid,
        "coach_id": student["coach_id"],
        "reason": clean_reason,
        "summary": clean_summary,
    })

    return _ok({
        "task": {
            "task_id": task_id,
            "student_id": sid,
            "coach_id": student["coach_id"],
            "reason": clean_reason,
        }
    })


def handle_log_feedback(
    store: DataStore, caller: Caller, args: dict[str, Any]
) -> dict[str, Any]:
    sid, err = require_student_access(caller, args.get("student_id"))
    if err:
        return err

    text = args.get("text")
    if not isinstance(text, str) or not text.strip():
        return fail("invalid_request", "Argument 'text' must be a non-empty string.")

    feedback_id = store.next_feedback_id()
    clean_text = text.strip()

    store.append_action_log({
        "action": "log_feedback",
        "caller_id": caller.caller_id,
        "role": caller.role,
        "feedback_id": feedback_id,
        "student_id": sid,
        "text": clean_text,
    })

    return _ok({
        "feedback": {
            "feedback_id": feedback_id,
            "student_id": sid,
        }
    })


HANDLERS: dict[str, Callable[[DataStore, Caller, dict[str, Any]], dict[str, Any]]] = {
    "list_students": handle_list_students,
    "get_roadmap": handle_get_roadmap,
    "list_sessions": handle_list_sessions,
    "get_progress": handle_get_progress,
    "search_faqs": handle_search_faqs,
    "reschedule_session": handle_reschedule_session,
    "escalate_to_coach": handle_escalate_to_coach,
    "log_feedback": handle_log_feedback,
}
