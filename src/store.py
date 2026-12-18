from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

IST = timezone(timedelta(hours=5, minutes=30))

_DATE_YMD_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_DATE_DMY_RE = re.compile(r"^(\d{2})/(\d{2})/(\d{4})$")
_ISO_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ISO_NO_TZ_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d+)?)?$")
_ISO_WITH_TZ_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:\d{2})$"
)


def normalize_date(raw: Any) -> str | None:
    """Parse YYYY-MM-DD or DD/MM/YYYY and return canonical YYYY-MM-DD, or None if invalid."""
    if not isinstance(raw, str):
        return None
    trimmed = raw.strip()
    m = _DATE_YMD_RE.match(trimmed)
    if m:
        year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
    else:
        m = _DATE_DMY_RE.match(trimmed)
        if not m:
            return None
        day, month, year = int(m.group(1)), int(m.group(2)), int(m.group(3))

    try:
        parsed = date(year, month, day)
    except ValueError:
        return None
    return parsed.isoformat()


def parse_iso_to_ist(raw: str) -> datetime:
    """Parse an ISO-8601 datetime string (including trailing 'Z') and convert to IST."""
    normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    return datetime.fromisoformat(normalized).astimezone(IST)


def format_ist(dt: datetime) -> str:
    """Format a timezone-aware datetime in +05:30 (Asia/Kolkata) with second precision."""
    return dt.astimezone(IST).replace(microsecond=0).isoformat()


def parse_new_datetime(raw: Any) -> tuple[datetime | None, str | None, str | None]:
    """Validate and parse new_datetime for rescheduling.

    Returns (dt_ist, error_code, error_message).
    """
    if not isinstance(raw, str) or not raw.strip():
        return None, "invalid_request", "Datetime must be a non-empty ISO-8601 string."

    trimmed = raw.strip()
    if _ISO_DATE_ONLY_RE.match(trimmed):
        return (
            None,
            "needs_clarification",
            f"Date '{trimmed}' is missing a time and timezone. "
            f"Please provide a full ISO-8601 datetime, e.g. {trimmed}T17:30:00+05:30.",
        )

    if _ISO_NO_TZ_RE.match(trimmed):
        return (
            None,
            "needs_clarification",
            f"Datetime '{trimmed}' is missing a timezone offset (e.g. +05:30). "
            "Please specify the timezone.",
        )

    if not _ISO_WITH_TZ_RE.match(trimmed):
        return (
            None,
            "invalid_request",
            f"Invalid datetime format '{trimmed}'. "
            "Expected ISO-8601 with timezone, e.g. 2026-12-28T17:30:00+05:30.",
        )

    try:
        dt = parse_iso_to_ist(trimmed)
    except ValueError:
        return None, "invalid_request", f"Unparseable datetime '{trimmed}'."

    return dt, None, None


class DataStore:
    """In-memory data store backed by data/*.json and actions_log.jsonl."""

    def __init__(self, data_dir: Path, log_path: Path) -> None:
        self.data_dir = Path(data_dir)
        self.log_path = Path(log_path)
        self.now_iso: str = ""
        self.now_dt: datetime = datetime.now(IST)
        self.students_by_id: dict[str, dict[str, Any]] = {}
        self.parents_by_id: dict[str, dict[str, Any]] = {}
        self.coaches_by_id: dict[str, dict[str, Any]] = {}
        self.roadmaps_by_student_id: dict[str, dict[str, Any]] = {}
        self.sessions_by_id: dict[str, dict[str, Any]] = {}
        self.progress_logs: list[dict[str, Any]] = []
        self.faqs: list[dict[str, Any]] = []
        self.reschedule_counts: dict[tuple[str, str], int] = {}
        self.task_seq: int = 0
        self.feedback_seq: int = 0
        self.reset()

    def _read_json(self, filename: str) -> Any:
        with (self.data_dir / filename).open("r", encoding="utf-8") as f:
            return json.load(f)

    def reset(self) -> None:
        meta = self._read_json("meta.json")
        self.now_iso = meta["now"]
        self.now_dt = parse_iso_to_ist(meta["now"])

        self.students_by_id = {
            s["student_id"]: {**s, "name": s["name"].strip()}
            for s in self._read_json("students.json")
        }
        self.parents_by_id = {
            p["parent_id"]: p for p in self._read_json("parents.json")
        }
        self.coaches_by_id = {
            c["coach_id"]: c for c in self._read_json("coaches.json")
        }
        self.roadmaps_by_student_id = {
            r["student_id"]: r for r in self._read_json("roadmaps.json")
        }

        # Deduplicate sessions by session_id and normalize timestamps to +05:30.
        self.sessions_by_id = {}
        for s in self._read_json("sessions.json"):
            sid = s["session_id"]
            if sid in self.sessions_by_id:
                continue
            start_dt = parse_iso_to_ist(s["start"])
            self.sessions_by_id[sid] = {
                **s,
                "start_dt": start_dt,
                "start": format_ist(start_dt),
            }

        # Normalize progress log dates (some entries use DD/MM/YYYY).
        self.progress_logs = []
        for entry in self._read_json("progress_logs.json"):
            self.progress_logs.append({
                **entry,
                "date": normalize_date(entry["date"]) or entry["date"],
            })

        # Deduplicate FAQs by normalized question, keeping the latest updated_at.
        latest_faq: dict[str, dict[str, Any]] = {}
        for faq in self._read_json("faqs.json"):
            key = faq["question"].strip().lower()
            existing = latest_faq.get(key)
            if existing is None or faq["updated_at"] > existing["updated_at"]:
                latest_faq[key] = faq
        self.faqs = list(latest_faq.values())

        self.reschedule_counts = {}
        self.task_seq = 0
        self.feedback_seq = 0
        self.log_path.write_text("", encoding="utf-8")

    def get_reschedule_count(self, student_id: str, month_key: str) -> int:
        return self.reschedule_counts.get((student_id, month_key), 0)

    def increment_reschedule_count(self, student_id: str, month_key: str) -> None:
        key = (student_id, month_key)
        self.reschedule_counts[key] = self.reschedule_counts.get(key, 0) + 1

    def next_task_id(self) -> str:
        self.task_seq += 1
        return f"T-{self.task_seq:04d}"

    def next_feedback_id(self) -> str:
        self.feedback_seq += 1
        return f"FB-{self.feedback_seq:04d}"

    def append_action_log(self, entry: dict[str, Any]) -> None:
        payload = {"timestamp": self.now_iso, **entry}
        with self.log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(payload) + "\n")
