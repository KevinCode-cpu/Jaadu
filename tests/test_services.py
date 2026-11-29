import json
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from app.services import audit, session, tickets


class TestAuditService(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self._tmpdir.name) / "test_audit.db")
        self._db_patch = patch.object(audit.settings, "audit_db_path", self.db_path)
        self._db_patch.start()

    def tearDown(self) -> None:
        self._db_patch.stop()
        self._tmpdir.cleanup()

    def test_legacy_db_migration_and_idempotent_init(self) -> None:
        con = sqlite3.connect(self.db_path)
        try:
            con.execute(
                """CREATE TABLE query_audit (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    question TEXT NOT NULL,
                    source_used TEXT NOT NULL,
                    trace_json TEXT NOT NULL
                )"""
            )
            con.execute(
                "INSERT INTO query_audit(created_at, question, source_used, trace_json) VALUES (?, ?, ?, ?)",
                (
                    "2026-09-03T15:01:12.273976+00:00",
                    "How do I connect to the company VPN?",
                    "private_kb",
                    json.dumps(["Router -> KB", "KB evidence grade -> GOOD"]),
                ),
            )
            con.execute(
                "INSERT INTO query_audit(created_at, question, source_used, trace_json) VALUES (?, ?, ?, ?)",
                (
                    "2026-09-03T15:02:28.147711+00:00",
                    "What is our password reset policy?",
                    "private_kb",
                    json.dumps(["Router -> KB"]),
                ),
            )
            con.commit()
        finally:
            con.close()

        audit.init_db()
        audit.init_db()

        con = sqlite3.connect(self.db_path)
        try:
            journal_mode = con.execute("PRAGMA journal_mode").fetchone()[0]
            self.assertEqual(journal_mode.lower(), "wal")

            cols = {row[1] for row in con.execute("PRAGMA table_info(query_audit)").fetchall()}
            self.assertTrue({"feedback", "session_id", "answer"}.issubset(cols))

            tables = {
                row[0]
                for row in con.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            self.assertIn("tickets", tables)

            rows = con.execute(
                "SELECT id, created_at, question, source_used, trace_json, feedback FROM query_audit ORDER BY id"
            ).fetchall()
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0][2], "How do I connect to the company VPN?")
            self.assertEqual(rows[1][2], "What is our password reset policy?")
            self.assertIsNone(rows[0][5])
            self.assertIsNone(rows[1][5])
        finally:
            con.close()

    def test_write_audit_backward_compatible_and_extended(self) -> None:
        audit.init_db()
        legacy_id = audit.write_audit("VPN setup?", "private_kb", ["step 1"])
        extended_id = audit.write_audit(
            "MFA lost",
            "web_search",
            ["step 1", "step 2"],
            session_id="sess-42",
            answer="Contact IT Service Desk.",
        )

        self.assertIsInstance(legacy_id, int)
        self.assertEqual(legacy_id, 1)
        self.assertEqual(extended_id, 2)

        con = sqlite3.connect(self.db_path)
        try:
            row = con.execute(
                "SELECT session_id, answer, feedback FROM query_audit WHERE id = ?",
                (extended_id,),
            ).fetchone()
            self.assertEqual(row[0], "sess-42")
            self.assertEqual(row[1], "Contact IT Service Desk.")
            self.assertIsNone(row[2])
        finally:
            con.close()

    def test_update_feedback_validation_and_persistence(self) -> None:
        audit.init_db()
        audit_id = audit.write_audit("Reset password?", "private_kb", ["trace"])

        self.assertTrue(audit.update_feedback(audit_id, "up"))
        self.assertTrue(audit.update_feedback(audit_id, "down"))
        self.assertFalse(audit.update_feedback(99999, "up"))

        with self.assertRaises(ValueError):
            audit.update_feedback(audit_id, "meh")  # type: ignore[arg-type]

        con = sqlite3.connect(self.db_path)
        try:
            feedback = con.execute(
                "SELECT feedback FROM query_audit WHERE id = ?", (audit_id,)
            ).fetchone()[0]
            self.assertEqual(feedback, "down")
        finally:
            con.close()

    def test_get_audit_analytics_empty_db(self) -> None:
        audit.init_db()
        analytics = audit.get_audit_analytics()

        self.assertEqual(analytics["total_queries"], 0)
        self.assertEqual(analytics["kb_deflected_count"], 0)
        self.assertEqual(analytics["kb_deflection_rate"], 0.0)
        self.assertEqual(
            analytics["source_breakdown"],
            {
                "private_kb": 0,
                "web_search": 0,
                "direct": 0,
                "insufficient_evidence": 0,
            },
        )
        self.assertEqual(analytics["knowledge_gaps"], [])
        self.assertEqual(analytics["downvoted_answers"], [])
        self.assertEqual(analytics["recent_logs"], [])
        self.assertEqual(analytics["recent_tickets"], [])

    def test_get_audit_analytics_populated_and_malformed_trace(self) -> None:
        audit.init_db()
        id1 = audit.write_audit("VPN help", "private_kb", ["t1"], session_id="s1", answer="Use gateway A.")
        id2 = audit.write_audit("Hello", "direct", ["t2"], session_id="s1", answer="Hi!")
        audit.write_audit("Linux printer driver?", "insufficient_evidence", ["t3"])
        audit.write_audit("Linux printer driver?", "insufficient_evidence", ["t4"])
        audit.write_audit("Legacy mainframe access?", "insufficient_evidence", ["t5"])
        id6 = audit.write_audit("Teams outage?", "web_search", ["t6"], answer="Check status page.")

        audit.update_feedback(id1, "up")
        audit.update_feedback(id6, "down")

        con = sqlite3.connect(self.db_path)
        try:
            con.execute(
                "UPDATE query_audit SET trace_json = ? WHERE id = ?",
                ("{not-valid-json", id2),
            )
            con.commit()
        finally:
            con.close()

        audit.create_ticket(
            {
                "audit_id": id6,
                "session_id": "s1",
                "priority": "P2",
                "sla_response": "1 hour",
                "sla_resolution": "8 hours",
                "assigned_team": "Microsoft 365 Admin",
                "contact": "m365admin@jaadu.com",
                "title": "Teams outage check",
                "summary": "Users cannot send messages.",
                "user_question": "Teams outage?",
                "assistant_answer": "Check status page.",
            }
        )

        analytics = audit.get_audit_analytics(limit=10)
        self.assertEqual(analytics["total_queries"], 6)
        self.assertEqual(analytics["kb_deflected_count"], 1)
        self.assertEqual(analytics["kb_deflection_rate"], 16.7)
        self.assertEqual(analytics["source_breakdown"]["insufficient_evidence"], 3)

        self.assertEqual(len(analytics["knowledge_gaps"]), 2)
        self.assertEqual(analytics["knowledge_gaps"][0]["question"], "Linux printer driver?")
        self.assertEqual(analytics["knowledge_gaps"][0]["count"], 2)
        self.assertEqual(analytics["knowledge_gaps"][1]["question"], "Legacy mainframe access?")
        self.assertEqual(analytics["knowledge_gaps"][1]["count"], 1)

        self.assertEqual(len(analytics["downvoted_answers"]), 1)
        self.assertEqual(analytics["downvoted_answers"][0]["id"], id6)
        self.assertEqual(analytics["downvoted_answers"][0]["answer"], "Check status page.")

        self.assertEqual(len(analytics["recent_logs"]), 6)
        self.assertEqual(analytics["recent_logs"][0]["id"], id6)
        malformed_entry = next(r for r in analytics["recent_logs"] if r["id"] == id2)
        self.assertEqual(malformed_entry["trace"], [])

        self.assertEqual(len(analytics["recent_tickets"]), 1)
        self.assertEqual(analytics["recent_tickets"][0]["title"], "Teams outage check")

    def test_get_audit_analytics_null_json_trace_returns_empty_list(self) -> None:
        audit.init_db()
        row_id = audit.write_audit("Null trace query", "direct", ["placeholder"])

        con = sqlite3.connect(self.db_path)
        try:
            con.execute(
                "UPDATE query_audit SET trace_json = ? WHERE id = ?",
                ("null", row_id),
            )
            con.commit()
        finally:
            con.close()

        analytics = audit.get_audit_analytics(limit=10)
        self.assertEqual(len(analytics["recent_logs"]), 1)
        self.assertEqual(analytics["recent_logs"][0]["trace"], [])

    def test_create_and_list_tickets(self) -> None:
        audit.init_db()
        t1 = audit.create_ticket(
            {
                "priority": "P3",
                "sla_response": "4 hours",
                "sla_resolution": "2 business days",
                "assigned_team": "IT Service Desk (Tier 1)",
                "contact": "helpdesk@jaadu.com",
                "title": "First ticket",
                "summary": "Summary 1",
                "user_question": "Question 1",
            }
        )
        t2 = audit.create_ticket(
            {
                "audit_id": 42,
                "session_id": "sess-9",
                "priority": "P1",
                "sla_response": "15 minutes",
                "sla_resolution": "4 hours",
                "assigned_team": "On-Call Engineer (P1 only)",
                "contact": "oncall@jaadu.com / Slack #incidents",
                "title": "Second ticket",
                "summary": "Summary 2",
                "user_question": "Question 2",
                "assistant_answer": "Answer 2",
            }
        )

        self.assertEqual(t1["status"], "open")
        self.assertIsNone(t1["audit_id"])
        self.assertEqual(t2["audit_id"], 42)
        self.assertEqual(t2["session_id"], "sess-9")

        tickets_list = audit.list_tickets(limit=10)
        self.assertEqual([t["id"] for t in tickets_list], [t2["id"], t1["id"]])

    def test_create_ticket_missing_required_field_raises(self) -> None:
        audit.init_db()
        with self.assertRaises(ValueError):
            audit.create_ticket({"priority": "P3", "user_question": "Help"})


class TestSessionService(unittest.TestCase):
    def setUp(self) -> None:
        with session._lock:
            session._sessions.clear()

    def tearDown(self) -> None:
        with session._lock:
            session._sessions.clear()

    def test_empty_and_whitespace_session_id_noops(self) -> None:
        session.append_turn("", "q1", "a1")
        session.append_turn("   ", "q2", "a2")
        self.assertEqual(session.get_history(""), [])
        self.assertEqual(session.get_history("   "), [])
        self.assertFalse(session.clear_session(""))
        self.assertFalse(session.clear_session("   "))

    def test_append_turn_max_messages_and_copy_isolation(self) -> None:
        for i in range(1, 8):
            session.append_turn("  sess-1  ", f"Q{i}", f"A{i}")

        history = session.get_history("sess-1")
        self.assertEqual(len(history), 10)
        self.assertEqual(history[0], {"role": "user", "content": "Q3"})
        self.assertEqual(history[-1], {"role": "assistant", "content": "A7"})

        history[0]["content"] = "MUTATED"
        history.append({"role": "user", "content": "EXTRA"})

        fresh = session.get_history("sess-1")
        self.assertEqual(len(fresh), 10)
        self.assertEqual(fresh[0]["content"], "Q3")

    def test_clear_session(self) -> None:
        session.append_turn("sess-clear", "Hello", "Hi")
        self.assertTrue(session.clear_session("sess-clear"))
        self.assertEqual(session.get_history("sess-clear"), [])
        self.assertFalse(session.clear_session("sess-clear"))

    def test_multithreaded_concurrent_access(self) -> None:
        errors: list[Exception] = []

        def worker(idx: int) -> None:
            sid = f"thread-sess-{idx % 4}"
            try:
                for step in range(25):
                    session.append_turn(sid, f"q-{idx}-{step}", f"a-{idx}-{step}")
                    hist = session.get_history(sid)
                    self.assertLessEqual(len(hist), 10)
                    if step == 12:
                        session.clear_session(sid)
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        for idx in range(4):
            self.assertLessEqual(len(session.get_history(f"thread-sess-{idx}")), 10)


class TestTicketService(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self._tmpdir.name) / "test_tickets.db")
        self._db_patch = patch.object(audit.settings, "audit_db_path", self.db_path)
        self._key_patch = patch.object(tickets.settings, "openai_api_key", "test-openai-key")
        self._groq_patch = patch.object(tickets.settings, "groq_api_key", "")
        self._db_patch.start()
        self._key_patch.start()
        self._groq_patch.start()
        audit.init_db()

    def tearDown(self) -> None:
        self._groq_patch.stop()
        self._key_patch.stop()
        self._db_patch.stop()
        self._tmpdir.cleanup()

    def test_draft_and_create_ticket_enforces_canonical_p1_to_p4_slas(self) -> None:
        cases = [
            ("P1", "15 minutes", "4 hours", "On-Call Engineer (P1 only)", "oncall@jaadu.com / Slack #incidents"),
            ("P2", "1 hour", "8 hours", "IT Infrastructure (Tier 2)", "infra@jaadu.com"),
            ("P3", "4 hours", "2 business days", "IT Service Desk (Tier 1)", "helpdesk@jaadu.com"),
            ("P4", "1 business day", "5 business days", "IT Security", "security@jaadu.com"),
        ]
        for priority, expected_resp, expected_res, team, expected_contact in cases:
            with self.subTest(priority=priority):
                payload = json.dumps(
                    {
                        "priority": priority.lower(),
                        "assigned_team": team,
                        "contact": "wrong@example.com",
                        "sla_response": "99 years",
                        "sla_resolution": "never",
                        "title": f"{priority} escalation",
                        "summary": "User impacted.",
                        "recommended_actions": ["Check logs", "Contact user"],
                    }
                )
                mock_llm = MagicMock()
                mock_llm.invoke.return_value = SimpleNamespace(content=payload)

                with patch.object(tickets, "ChatOpenAI", return_value=mock_llm):
                    created = tickets.draft_and_create_ticket(
                        question=f"Issue for {priority}",
                        answer="Initial triage",
                        source_used="insufficient_evidence",
                        audit_id=10,
                        session_id="sess-t",
                        user_notes="Urgent",
                    )

                self.assertEqual(created["priority"], priority)
                self.assertEqual(created["sla_response"], expected_resp)
                self.assertEqual(created["sla_resolution"], expected_res)
                self.assertEqual(created["assigned_team"], team)
                self.assertEqual(created["contact"], expected_contact)
                self.assertIn("Recommended actions: Check logs; Contact user", created["summary"])
                self.assertEqual(created["user_question"], f"Issue for {priority}")
                self.assertEqual(created["assistant_answer"], "Initial triage")
                self.assertEqual(created["audit_id"], 10)
                self.assertEqual(created["session_id"], "sess-t")

        self.assertEqual(len(audit.list_tickets()), 4)

    def test_draft_and_create_ticket_handles_fenced_json_and_unknown_team(self) -> None:
        fenced = """```json
        {
            "priority": "P2",
            "assigned_team": "Unknown Mystery Team",
            "contact": "nobody@example.com",
            "title": "Department VPN down",
            "summary": "Finance team cannot reach VPN.",
            "recommended_actions": []
        }
        ```"""
        mock_llm = MagicMock()
        mock_llm.invoke.return_value = SimpleNamespace(content=fenced)

        with patch.object(tickets, "ChatOpenAI", return_value=mock_llm):
            created = tickets.draft_and_create_ticket("Finance VPN outage")

        self.assertEqual(created["priority"], "P2")
        self.assertEqual(created["assigned_team"], "IT Infrastructure (Tier 2)")
        self.assertEqual(created["contact"], "infra@jaadu.com")
        self.assertEqual(created["sla_response"], "1 hour")
        self.assertEqual(created["sla_resolution"], "8 hours")

    def test_draft_and_create_ticket_missing_runbook_fallback(self) -> None:
        empty_kb_dir = str(Path(self._tmpdir.name) / "missing_kb")
        payload = json.dumps(
            {
                "priority": "P1",
                "assigned_team": "On-Call Engineer (P1 only)",
                "contact": "ignored@example.com",
                "title": "Global outage",
                "summary": "All services unreachable.",
            }
        )
        mock_llm = MagicMock()
        mock_llm.invoke.return_value = SimpleNamespace(content=payload)

        with (
            patch.object(tickets.settings, "sample_kb_dir", empty_kb_dir),
            patch.object(tickets, "ChatOpenAI", return_value=mock_llm),
        ):
            created = tickets.draft_and_create_ticket("Everything is down!")

        self.assertEqual(created["sla_response"], "15 minutes")
        self.assertEqual(created["sla_resolution"], "4 hours")
        self.assertEqual(created["contact"], "oncall@jaadu.com / Slack #incidents")

    def test_draft_and_create_ticket_malformed_json_and_invalid_priority_raises(self) -> None:
        bad_outputs = (
            "not json at all",
            "Here is the ticket:\n```json\n{not-valid-json}\n```",
            json.dumps([1, 2, 3]),
            json.dumps({"priority": "P9", "title": "Bad", "summary": "Bad"}),
            json.dumps({"priority": "P3", "title": "   ", "summary": "Valid summary"}),
            json.dumps({"priority": "P3", "title": "Valid title", "summary": "   "}),
        )
        for bad_output in bad_outputs:
            mock_llm = MagicMock()
            mock_llm.invoke.return_value = SimpleNamespace(content=bad_output)
            with patch.object(tickets, "ChatOpenAI", return_value=mock_llm):
                with self.assertRaises(ValueError):
                    tickets.draft_and_create_ticket("Broken output test")

        self.assertEqual(audit.list_tickets(), [])

    def test_normalize_team_word_boundaries_and_precedence(self) -> None:
        cases = [
            ("Chrome OS Support", "P3", "IT Service Desk (Tier 1)", "helpdesk@jaadu.com"),
            ("Three-Tier Support", "P3", "IT Service Desk (Tier 1)", "helpdesk@jaadu.com"),
            ("IT Service Desk Teams", "P3", "IT Service Desk (Tier 1)", "helpdesk@jaadu.com"),
            ("Third Party Vendor", "P4", "IT Service Desk (Tier 1)", "helpdesk@jaadu.com"),
            ("Microsoft Teams", "P3", "Microsoft 365 Admin", "m365admin@jaadu.com"),
            ("M365 Support", "P3", "Microsoft 365 Admin", "m365admin@jaadu.com"),
            ("SharePoint & Outlook", "P3", "Microsoft 365 Admin", "m365admin@jaadu.com"),
            ("Exchange Admin", "P3", "Microsoft 365 Admin", "m365admin@jaadu.com"),
            ("Slack #incidents", "P1", "On-Call Engineer (P1 only)", "oncall@jaadu.com / Slack #incidents"),
            ("HR Team", "P3", "HR (for identity verification)", "hr@jaadu.com"),
        ]
        for raw_team, priority, expected_team, expected_contact in cases:
            with self.subTest(raw_team=raw_team, priority=priority):
                team, contact = tickets._normalize_team_and_contact(raw_team, priority)
                self.assertEqual(team, expected_team)
                self.assertEqual(contact, expected_contact)

    def test_draft_and_create_ticket_team_routing_and_nullable_fields(self) -> None:
        scenarios = [
            (
                "Chrome OS Support",
                None,
                "Restart Chromebook",
                "IT Service Desk (Tier 1)",
                "helpdesk@jaadu.com",
                "Recommended actions: Restart Chromebook",
            ),
            (
                "IT Service Desk Teams",
                "ignored@example.com",
                None,
                "IT Service Desk (Tier 1)",
                "helpdesk@jaadu.com",
                None,
            ),
            (
                None,
                None,
                ["  Check VPN logs ", "", None, "Reset token  "],
                "IT Service Desk (Tier 1)",
                "helpdesk@jaadu.com",
                "Recommended actions: Check VPN logs; Reset token",
            ),
        ]
        for raw_team, raw_contact, raw_actions, expected_team, expected_contact, expected_action_text in scenarios:
            with self.subTest(raw_team=raw_team, raw_actions=raw_actions):
                payload = json.dumps(
                    {
                        "priority": "P3",
                        "assigned_team": raw_team,
                        "contact": raw_contact,
                        "title": "Endpoint support request",
                        "summary": "User cannot complete sign-in.",
                        "recommended_actions": raw_actions,
                    }
                )
                mock_llm = MagicMock()
                mock_llm.invoke.return_value = SimpleNamespace(content=payload)

                with patch.object(tickets, "ChatOpenAI", return_value=mock_llm):
                    created = tickets.draft_and_create_ticket("Need login help")

                self.assertEqual(created["assigned_team"], expected_team)
                self.assertEqual(created["contact"], expected_contact)
                if expected_action_text is not None:
                    self.assertIn(expected_action_text, created["summary"])
                else:
                    self.assertNotIn("Recommended actions:", created["summary"])

    def test_draft_and_create_ticket_prose_wrapped_fenced_json(self) -> None:
        prose_wrapped = (
            "Here is the structured escalation ticket:\n"
            "```json\n"
            "{\n"
            '  "priority": "P3",\n'
            '  "assigned_team": "IT Service Desk Teams",\n'
            '  "contact": null,\n'
            '  "title": "VPN client timeout",\n'
            '  "summary": "Client disconnects after 30 seconds.",\n'
            '  "recommended_actions": "Restart VPN client"\n'
            "}\n"
            "```\n"
            "Let me know if you need adjustments."
        )
        mock_llm = MagicMock()
        mock_llm.invoke.return_value = SimpleNamespace(content=prose_wrapped)

        with patch.object(tickets, "ChatOpenAI", return_value=mock_llm):
            created = tickets.draft_and_create_ticket("VPN disconnects")

        self.assertEqual(created["priority"], "P3")
        self.assertEqual(created["assigned_team"], "IT Service Desk (Tier 1)")
        self.assertEqual(created["contact"], "helpdesk@jaadu.com")
        self.assertIn("Recommended actions: Restart VPN client", created["summary"])

    def test_draft_and_create_ticket_missing_api_key_raises(self) -> None:
        with patch.object(tickets.settings, "openai_api_key", ""), patch.object(
            tickets.settings, "groq_api_key", ""
        ):
            with self.assertRaises(RuntimeError):
                tickets.draft_and_create_ticket("Need help")

        self.assertEqual(audit.list_tickets(), [])

    def test_draft_and_create_ticket_uses_groq_when_configured(self) -> None:
        payload = json.dumps(
            {
                "priority": "P3",
                "assigned_team": "IT Service Desk (Tier 1)",
                "contact": "helpdesk@jaadu.com",
                "title": "Groq drafted ticket",
                "summary": "User needs VPN help.",
                "recommended_actions": [],
            }
        )
        mock_llm = MagicMock()
        mock_llm.invoke.return_value = SimpleNamespace(content=payload)

        with patch.object(tickets.settings, "groq_api_key", "test-groq-key"), patch.object(
            tickets.settings, "groq_model", "openai/gpt-oss-20b"
        ), patch.object(tickets, "ChatOpenAI", return_value=mock_llm) as mock_chat_cls:
            created = tickets.draft_and_create_ticket("Need VPN help")

        self.assertEqual(created["title"], "Groq drafted ticket")
        call_kwargs = mock_chat_cls.call_args.kwargs
        self.assertEqual(call_kwargs["model"], "openai/gpt-oss-20b")
        self.assertEqual(call_kwargs["api_key"], "test-groq-key")
        self.assertEqual(call_kwargs["base_url"], "https://api.groq.com/openai/v1")


if __name__ == "__main__":
    unittest.main()
