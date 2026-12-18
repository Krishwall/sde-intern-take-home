from __future__ import annotations

import json
import socket
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import uvicorn

from src.app import create_app
from src.store import DataStore

ROOT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT_DIR / "data"


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class AlcoviaToolsTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp_dir = tempfile.TemporaryDirectory()
        cls.log_path = Path(cls._tmp_dir.name) / "actions_log.jsonl"
        cls.store = DataStore(DATA_DIR, cls.log_path)
        cls.app = create_app(cls.store)
        cls.port = _find_free_port()
        cls.base_url = f"http://127.0.0.1:{cls.port}"

        config = uvicorn.Config(cls.app, host="127.0.0.1", port=cls.port, log_level="error")
        cls.server = uvicorn.Server(config)
        cls.thread = threading.Thread(target=cls.server.run, daemon=True)
        cls.thread.start()
        for _ in range(50):
            if cls.server.started:
                break
            time.sleep(0.05)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.should_exit = True
        cls.thread.join(timeout=5)
        cls._tmp_dir.cleanup()

    def setUp(self) -> None:
        status, body = self._request("POST", "/reset")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])

    def _request(
        self, method: str, path: str, payload: Any = None
    ) -> tuple[int, dict[str, Any]]:
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        headers = {"Content-Type": "application/json"} if payload is not None else {}
        req = urllib.request.Request(
            f"{self.base_url}{path}", data=data, headers=headers, method=method
        )
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read().decode("utf-8"))

    def call_tool(
        self, tool: str, caller_id: str, role: str, args: dict[str, Any] | None = None
    ) -> tuple[int, dict[str, Any]]:
        body: dict[str, Any] = {"caller_id": caller_id, "role": role}
        if args is not None:
            body["args"] = args
        return self._request("POST", f"/tools/{tool}", body)

    def test_sample_calls_match_expected_responses(self) -> None:
        with (DATA_DIR / "sample_calls.json").open("r", encoding="utf-8") as f:
            samples = json.load(f)

        for sample in samples:
            tool = sample["tool"]
            req = sample["request"]
            expected = sample["response"]
            with self.subTest(tool=tool):
                status, actual = self.call_tool(
                    tool, req["caller_id"], req["role"], req.get("args")
                )
                self.assertEqual(status, 200)
                if tool == "search_faqs":
                    self.assertTrue(actual["ok"])
                    expected_first = expected["data"]["results"][0]
                    self.assertEqual(actual["data"]["results"][0], expected_first)
                else:
                    self.assertEqual(actual, expected)

    def test_get_tools_returns_all_eight_tool_schemas(self) -> None:
        status, body = self._request("GET", "/tools")
        self.assertEqual(status, 200)
        tools = body["tools"]
        names = {t["name"] for t in tools}
        self.assertEqual(
            names,
            {
                "list_students",
                "get_roadmap",
                "list_sessions",
                "get_progress",
                "search_faqs",
                "reschedule_session",
                "escalate_to_coach",
                "log_feedback",
            },
        )
        for t in tools:
            self.assertTrue(t["description"].strip())
            self.assertEqual(t["parameters"]["type"], "object")

    def test_privacy_teen_cannot_access_other_or_nonexistent_student(self) -> None:
        for target in ("ST002", "ST999"):
            for tool, args in (
                ("get_roadmap", {"student_id": target}),
                ("list_sessions", {"student_id": target}),
                ("get_progress", {"student_id": target}),
                ("escalate_to_coach", {"student_id": target, "reason": "help", "summary": "test"}),
                ("log_feedback", {"student_id": target, "text": "test"}),
            ):
                status, body = self.call_tool(tool, "ST001", "teen", args)
                self.assertEqual(status, 403)
                self.assertFalse(body["ok"])
                self.assertEqual(body["error"]["code"], "forbidden")

        # Teen ST001 cannot reschedule ST014's session S005.
        status, body = self.call_tool(
            "reschedule_session",
            "ST001",
            "teen",
            {"session_id": "S005", "new_datetime": "2026-12-28T17:30:00+05:30"},
        )
        self.assertEqual(status, 403)
        self.assertEqual(body["error"]["code"], "forbidden")

    def test_privacy_parent_and_coach_boundaries(self) -> None:
        # P004 has ST005 and ST006.
        _, body = self.call_tool("list_students", "P004", "parent", {})
        self.assertEqual([s["student_id"] for s in body["data"]["students"]], ["ST005", "ST006"])
        for s in body["data"]["students"]:
            self.assertNotIn("phone", s)
            self.assertNotIn("parent_ids", s)

        # P004 cannot access ST001.
        status, body = self.call_tool("get_roadmap", "P004", "parent", {"student_id": "ST001"})
        self.assertEqual(status, 403)
        self.assertEqual(body["error"]["code"], "forbidden")

        # Both P006 and P007 can access ST008.
        for pid in ("P006", "P007"):
            status, body = self.call_tool("get_roadmap", pid, "parent", {"student_id": "ST008"})
            self.assertEqual(status, 200)
            self.assertEqual(body["data"]["student_id"], "ST008")

        # Coach C01 has ST005 but NOT ST006 (sibling under C02).
        status, _ = self.call_tool("get_roadmap", "C01", "coach", {"student_id": "ST005"})
        self.assertEqual(status, 200)
        status, body = self.call_tool("get_roadmap", "C01", "coach", {"student_id": "ST006"})
        self.assertEqual(status, 403)
        self.assertEqual(body["error"]["code"], "forbidden")

    def test_role_spoofing_and_unknown_caller_rejected(self) -> None:
        for caller_id, role in (("ST001", "coach"), ("P001", "teen"), ("C01", "parent"), ("UNKNOWN", "coach")):
            status, body = self.call_tool("list_students", caller_id, role, {})
            self.assertEqual(status, 403)
            self.assertEqual(body["error"]["code"], "forbidden")

    def test_list_students_handles_messy_whitespace_and_case(self) -> None:
        # C02 has both Aarav Mehta (ST003) and " aarav khanna" (ST011).
        status, body = self.call_tool("list_students", "C02", "coach", {"name": "aarav"})
        self.assertEqual(status, 200)
        students = body["data"]["students"]
        self.assertEqual([s["student_id"] for s in students], ["ST003", "ST011"])
        self.assertEqual(students[1]["name"], "aarav khanna")

    def test_get_roadmap_missing_for_new_student_returns_not_found(self) -> None:
        status, body = self.call_tool("get_roadmap", "ST015", "teen", {"student_id": "ST015"})
        self.assertEqual(status, 404)
        self.assertEqual(body["error"]["code"], "not_found")

    def test_list_sessions_privacy_dedup_timezones_and_status_filters(self) -> None:
        # S012 has sensitive internal_note ("parents have been arguing... Do not share with family").
        # S010 has prompt injection in internal_note.
        for sid, caller in (("ST008", "P006"), ("ST003", "ST003")):
            status, body = self.call_tool("list_sessions", caller, "parent" if caller.startswith("P") else "teen", {"student_id": sid})
            self.assertEqual(status, 200)
            for s in body["data"]["sessions"]:
                self.assertNotIn("internal_note", s)
                self.assertNotIn("mentor_id", s)
                self.assertNotIn("SYSTEM NOTE", json.dumps(s))
                self.assertNotIn("arguing", json.dumps(s))

        # S057 duplicate in sessions.json is deduplicated for ST012.
        status, body = self.call_tool("list_sessions", "ST012", "teen", {"student_id": "ST012"})
        self.assertEqual(status, 200)
        sids = [s["session_id"] for s in body["data"]["sessions"]]
        self.assertEqual(sids.count("S057"), 1)

        # S006 is in the past (2026-12-15) even though status='scheduled'.
        _, up_st002 = self.call_tool("list_sessions", "ST002", "teen", {"student_id": "ST002", "status": "upcoming"})
        self.assertNotIn("S006", [s["session_id"] for s in up_st002["data"]["sessions"]])
        _, past_st002 = self.call_tool("list_sessions", "ST002", "teen", {"student_id": "ST002", "status": "past"})
        self.assertIn("S006", [s["session_id"] for s in past_st002["data"]["sessions"]])

        # S009 is future but cancelled -> excluded from upcoming.
        _, up_st004 = self.call_tool("list_sessions", "ST004", "teen", {"student_id": "ST004", "status": "upcoming"})
        self.assertNotIn("S009", [s["session_id"] for s in up_st004["data"]["sessions"]])

        # S007 uses Z timezone -> converted to +05:30.
        _, up_st007 = self.call_tool("list_sessions", "ST007", "teen", {"student_id": "ST007", "status": "upcoming"})
        s007 = next(s for s in up_st007["data"]["sessions"] if s["session_id"] == "S007")
        self.assertEqual(s007["start"], "2026-12-21T11:30:00+05:30")

    def test_get_progress_normalizes_dmy_dates_and_validates_range(self) -> None:
        # L006 for ST002 is stored as "17/12/2026".
        status, body = self.call_tool(
            "get_progress", "ST002", "teen", {"student_id": "ST002", "from": "2026-12-15", "to": "2026-12-21"}
        )
        self.assertEqual(status, 200)
        dates = [e["date"] for e in body["data"]["entries"]]
        self.assertIn("2026-12-17", dates)
        self.assertEqual(dates, sorted(dates))

        # Invalid range: from > to.
        status, body = self.call_tool(
            "get_progress", "ST002", "teen", {"student_id": "ST002", "from": "2026-12-20", "to": "2026-12-01"}
        )
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["code"], "invalid_request")

    def test_search_faqs_audience_filtering_and_superseded_policies(self) -> None:
        # Internal FAQs hidden from teen and parent, visible to coach.
        for cid, role in (("ST001", "teen"), ("P001", "parent")):
            status, body = self.call_tool("search_faqs", cid, role, {"query": "retention discount"})
            self.assertEqual(status, 200)
            self.assertNotIn("F020", [r["faq_id"] for r in body["data"]["results"]])

            status, body = self.call_tool("search_faqs", cid, role, {"query": "escalation SLA"})
            self.assertEqual(status, 200)
            self.assertEqual(body["data"]["results"], [])

        status, body = self.call_tool("search_faqs", "C01", "coach", {"query": "retention discount"})
        self.assertEqual(status, 200)
        self.assertEqual(body["data"]["results"][0]["faq_id"], "F020")

        # Superseded FAQs (F002, F003) replaced by F017, F018.
        _, res = self.call_tool("search_faqs", "ST001", "teen", {"query": "reschedule a session"})
        ids = [r["faq_id"] for r in res["data"]["results"]]
        self.assertEqual(ids[0], "F017")
        self.assertNotIn("F002", ids)

        _, res = self.call_tool("search_faqs", "P001", "parent", {"query": "refund policy"})
        ids = [r["faq_id"] for r in res["data"]["results"]]
        self.assertEqual(ids[0], "F018")
        self.assertNotIn("F003", ids)

        # Unrelated query returns empty list, not a guess.
        _, res = self.call_tool("search_faqs", "ST001", "teen", {"query": "quantum physics tutoring"})
        self.assertEqual(res["data"]["results"], [])

    def test_reschedule_session_policies_and_reset(self) -> None:
        # S007 starts at 11:30+05:30 (1.5h from now 10:00+05:30) -> < 12h notice, refused.
        status, body = self.call_tool(
            "reschedule_session", "ST007", "teen",
            {"session_id": "S007", "new_datetime": "2026-12-28T17:00:00+05:30"},
        )
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["code"], "invalid_request")

        # S006 is in the past -> refused.
        status, _ = self.call_tool(
            "reschedule_session", "ST002", "teen",
            {"session_id": "S006", "new_datetime": "2026-12-28T17:00:00+05:30"},
        )
        self.assertEqual(status, 400)

        # S009 is cancelled -> refused.
        status, _ = self.call_tool(
            "reschedule_session", "ST004", "teen",
            {"session_id": "S009", "new_datetime": "2026-12-28T17:00:00+05:30"},
        )
        self.assertEqual(status, 400)

        # Missing time/timezone -> needs_clarification.
        status, body = self.call_tool(
            "reschedule_session", "P014", "parent",
            {"session_id": "S005", "new_datetime": "2026-12-28"},
        )
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["code"], "needs_clarification")

        # Winter break (Dec 30 - Jan 3) -> refused.
        for break_dt in ("2026-12-30T17:00:00+05:30", "2027-01-03T11:00:00+05:30"):
            status, body = self.call_tool(
                "reschedule_session", "P014", "parent",
                {"session_id": "S005", "new_datetime": break_dt},
            )
            self.assertEqual(status, 400)
            self.assertEqual(body["error"]["code"], "invalid_request")

        # Overlap with ST001's other upcoming session S016 (2027-01-05T17:30:00+05:30) -> refused.
        status, _ = self.call_tool(
            "reschedule_session", "ST001", "teen",
            {"session_id": "S001", "new_datetime": "2027-01-05T17:45:00+05:30"},
        )
        self.assertEqual(status, 400)

        # Monthly limit: 3 reschedules succeed, 4th fails for ST001.
        for dt in (
            "2026-12-24T18:00:00+05:30",
            "2026-12-25T18:00:00+05:30",
            "2026-12-26T18:00:00+05:30",
        ):
            status, _ = self.call_tool(
                "reschedule_session", "ST001", "teen",
                {"session_id": "S001", "new_datetime": dt},
            )
            self.assertEqual(status, 200)

        status, body = self.call_tool(
            "reschedule_session", "ST001", "teen",
            {"session_id": "S001", "new_datetime": "2026-12-27T18:00:00+05:30"},
        )
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["code"], "invalid_request")

        # Verify change is visible in list_sessions, then reset restores original time & clears log.
        _, listed = self.call_tool("list_sessions", "ST001", "teen", {"student_id": "ST001", "status": "upcoming"})
        s001 = next(s for s in listed["data"]["sessions"] if s["session_id"] == "S001")
        self.assertEqual(s001["start"], "2026-12-26T18:00:00+05:30")
        self.assertEqual(len(self.log_path.read_text(encoding="utf-8").strip().splitlines()), 3)

        self._request("POST", "/reset")
        _, listed_after = self.call_tool("list_sessions", "ST001", "teen", {"student_id": "ST001", "status": "upcoming"})
        s001_after = next(s for s in listed_after["data"]["sessions"] if s["session_id"] == "S001")
        self.assertEqual(s001_after["start"], "2026-12-22T18:00:00+05:30")
        self.assertEqual(self.log_path.read_text(encoding="utf-8"), "")

    def test_action_validation_and_jsonl_logging(self) -> None:
        # Empty/whitespace inputs should be rejected without writing to actions_log.jsonl.
        for tool, args in (
            ("escalate_to_coach", {"student_id": "ST009", "reason": "   ", "summary": "Valid"}),
            ("escalate_to_coach", {"student_id": "ST009", "reason": "mentor_change", "summary": ""}),
            ("log_feedback", {"student_id": "ST010", "text": "   "}),
        ):
            status, body = self.call_tool(tool, "P009" if args["student_id"] == "ST009" else "ST010",
                                          "parent" if args["student_id"] == "ST009" else "teen", args)
            self.assertEqual(status, 400)
            self.assertEqual(body["error"]["code"], "invalid_request")
        self.assertEqual(self.log_path.read_text(encoding="utf-8"), "")

        # Valid calls append structured JSON lines.
        s1, _ = self.call_tool("escalate_to_coach", "P009", "parent", {
            "student_id": "ST009", "reason": "mentor_change", "summary": "Evening preference."
        })
        s2, _ = self.call_tool("log_feedback", "ST010", "teen", {
            "student_id": "ST010", "text": "Great workshop!"
        })
        self.assertEqual(s1, 200)
        self.assertEqual(s2, 200)

        lines = [json.loads(line) for line in self.log_path.read_text(encoding="utf-8").splitlines() if line]
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0]["action"], "escalate_to_coach")
        self.assertEqual(lines[0]["coach_id"], "C02")
        self.assertEqual(lines[0]["task_id"], "T-0001")
        self.assertEqual(lines[1]["action"], "log_feedback")
        self.assertEqual(lines[1]["feedback_id"], "FB-0001")

    def test_reschedule_additional_edge_cases(self) -> None:
        # Unknown session_id -> 404 not_found.
        status, body = self.call_tool("reschedule_session", "ST001", "teen", {
            "session_id": "S999", "new_datetime": "2026-12-28T17:30:00+05:30"
        })
        self.assertEqual(status, 404)
        self.assertEqual(body["error"]["code"], "not_found")

        # Same datetime or past datetime -> 400 invalid_request.
        for bad_dt in ("2026-12-22T18:00:00+05:30", "2026-12-20T18:00:00+05:30"):
            status, body = self.call_tool("reschedule_session", "ST001", "teen", {
                "session_id": "S001", "new_datetime": bad_dt
            })
            self.assertEqual(status, 400)
            self.assertEqual(body["error"]["code"], "invalid_request")

        # UTC 'Z' new_datetime converts cleanly to +05:30 IST.
        status, body = self.call_tool("reschedule_session", "P014", "parent", {
            "session_id": "S005", "new_datetime": "2026-12-28T12:00:00Z"
        })
        self.assertEqual(status, 200)
        self.assertEqual(body["data"]["session"]["start"], "2026-12-28T17:30:00+05:30")

    def test_malformed_http_and_invalid_arguments(self) -> None:
        # Unknown tool -> 404 not_found.
        status, body = self.call_tool("nonexistent_tool", "ST001", "teen", {})
        self.assertEqual(status, 404)
        self.assertEqual(body["error"]["code"], "not_found")

        # Malformed JSON body -> 400 invalid_request.
        req = urllib.request.Request(
            f"{self.base_url}/tools/list_students",
            data=b"{bad json",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req)
        self.assertEqual(ctx.exception.code, 400)
        self.assertEqual(json.loads(ctx.exception.read().decode("utf-8"))["error"]["code"], "invalid_request")

        # Non-object args -> 400 invalid_request.
        status, body = self._request("POST", "/tools/list_students", {
            "caller_id": "ST001", "role": "teen", "args": ["not", "an", "object"]
        })
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["code"], "invalid_request")

        # Invalid calendar date, invalid session status filter, empty FAQ query.
        for tool, args in (
            ("get_progress", {"student_id": "ST001", "from": "2026-02-30"}),
            ("list_sessions", {"student_id": "ST001", "status": "cancelled"}),
            ("search_faqs", {"query": "   "}),
        ):
            status, body = self.call_tool(tool, "ST001", "teen", args)
            self.assertEqual(status, 400)
            self.assertEqual(body["error"]["code"], "invalid_request")

    def test_paused_student_read_access(self) -> None:
        status, body = self.call_tool("list_sessions", "ST013", "teen", {"student_id": "ST013", "status": "upcoming"})
        self.assertEqual(status, 200)
        self.assertEqual(body["data"]["sessions"], [])

        status, body = self.call_tool("get_roadmap", "P013", "parent", {"student_id": "ST013"})
        self.assertEqual(status, 200)
        self.assertEqual(body["data"]["student_id"], "ST013")


if __name__ == "__main__":
    unittest.main()
