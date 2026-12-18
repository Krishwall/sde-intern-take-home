from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from src.store import DataStore

VALID_ROLES = {"teen", "parent", "coach"}


def fail(code: str, message: str) -> dict[str, Any]:
    return {"ok": False, "error": {"code": code, "message": message}}


@dataclass(frozen=True)
class Caller:
    caller_id: str
    role: str
    allowed_student_ids: frozenset[str]


def authenticate_caller(
    store: DataStore, caller_id: Any, role: Any
) -> tuple[Caller | None, dict[str, Any] | None]:
    """Verify caller_id against the role registry and compute allowed student IDs."""
    if not isinstance(caller_id, str) or not caller_id.strip():
        return None, fail("invalid_request", "Missing or invalid caller_id.")
    if not isinstance(role, str) or role not in VALID_ROLES:
        return None, fail(
            "invalid_request",
            "Invalid role. Expected one of: 'teen', 'parent', 'coach'.",
        )

    cid = caller_id.strip()

    if role == "teen":
        student = store.students_by_id.get(cid)
        if not student:
            return None, fail("forbidden", f"Caller '{cid}' is not recognized as a student.")
        return Caller(cid, role, frozenset([student["student_id"]])), None

    if role == "parent":
        parent = store.parents_by_id.get(cid)
        if not parent:
            return None, fail("forbidden", f"Caller '{cid}' is not recognized as a parent.")
        return Caller(cid, role, frozenset(parent["student_ids"])), None

    coach = store.coaches_by_id.get(cid)
    if not coach:
        return None, fail("forbidden", f"Caller '{cid}' is not recognized as a coach.")
    return Caller(cid, role, frozenset(coach["student_ids"])), None


def require_student_access(
    caller: Caller, student_id: Any
) -> tuple[str | None, dict[str, Any] | None]:
    """Enforce student-level access control before any data lookup or mutation."""
    if not isinstance(student_id, str) or not student_id.strip():
        return None, fail("invalid_request", "Missing or invalid student_id.")

    sid = student_id.strip()
    if sid not in caller.allowed_student_ids:
        return None, fail(
            "forbidden",
            f"Caller '{caller.caller_id}' ({caller.role}) is not authorized for student '{sid}'.",
        )
    return sid, None
