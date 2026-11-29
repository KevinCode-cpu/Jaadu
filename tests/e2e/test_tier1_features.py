import sqlite3
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from langchain_core.documents import Document

from app.core.config import get_settings
from app.services import audit, session
from tests.e2e.helpers import (
    DeterministicRetriever,
    TempAuditDB,
    get_app,
    install_deterministic_shims,
    parse_sse_lines,
)


class TestTier1Features(unittest.TestCase):
    """Tier 1: 35 isolated happy-path tests across F1-F7 (T1-F1-01 .. T1-F7-05)."""

    def _make_client(self, **db_kwargs) -> tuple[TempAuditDB, TestClient]:
        db_ctx = TempAuditDB(**db_kwargs)
        db_ctx.__enter__()
        shim_stack = install_deterministic_shims()
        if shim_stack is not None:
            self.addCleanup(shim_stack.close)
        self.addCleanup(db_ctx.__exit__, None, None, None)
        client = TestClient(get_app())
        return db_ctx, client

    # ------------------------------------------------------------------
    # F1: Live Streaming Agent Trace (SSE) & Sync Chat Parity
    # ------------------------------------------------------------------

    def test_T1_F1_01_stream_private_kb_events_and_audit(self):
        db_ctx, client = self._make_client()
        with client.stream(
            "POST",
            "/api/chat/stream",
            json={"question": "How do I connect to the company VPN?"},
        ) as resp:
            self.assertEqual(resp.status_code, 200)
            self.assertIn("text/event-stream", resp.headers.get("content-type", ""))
            events = parse_sse_lines(resp.iter_lines())

        event_names = [e["event"] for e in events]
        self.assertEqual(event_names[0], "start")
        self.assertEqual(event_names[-1], "done")
        step_events = [e for e in events if e["event"] == "step"]
        self.assertEqual(
            [e["data"]["step"] for e in step_events],
            ["01", "02", "03", "06"],
        )

        done = events[-1]["data"]
        self.assertEqual(done["source_used"], "private_kb")
        self.assertTrue(done["answer"])
        self.assertIsInstance(done["audit_id"], int)
        self.assertTrue(done["session_id"])

        con = sqlite3.connect(str(db_ctx.db_path))
        try:
            row = con.execute(
                "SELECT question, source_used FROM query_audit WHERE id = ?",
                (done["audit_id"],),
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row[0], "How do I connect to the company VPN?")
            self.assertEqual(row[1], "private_kb")
        finally:
            con.close()

    def test_T1_F1_02_stream_direct_greeting_path(self):
        _, client = self._make_client()
        with client.stream("POST", "/api/chat/stream", json={"question": "Hello!"}) as resp:
            self.assertEqual(resp.status_code, 200)
            events = parse_sse_lines(resp.iter_lines())

        step_events = [e for e in events if e["event"] == "step"]
        self.assertEqual([e["data"]["node"] for e in step_events], ["route_question", "direct_answer"])
        self.assertEqual([e["data"]["step"] for e in step_events], ["01", "06"])
        self.assertEqual(events[-1]["event"], "done")
        self.assertEqual(events[-1]["data"]["source_used"], "direct")

    def test_T1_F1_03_stream_web_fallback_path(self):
        _, client = self._make_client()
        with client.stream(
            "POST",
            "/api/chat/stream",
            json={"question": "What is the latest Microsoft Teams outage guidance?"},
        ) as resp:
            self.assertEqual(resp.status_code, 200)
            events = parse_sse_lines(resp.iter_lines())

        step_events = [e for e in events if e["event"] == "step"]
        self.assertEqual(
            [e["data"]["node"] for e in step_events],
            ["route_question", "retrieve_kb", "grade_kb", "search_web", "grade_web", "generate_from_web"],
        )
        self.assertEqual(events[-1]["event"], "done")
        self.assertEqual(events[-1]["data"]["source_used"], "web_search")

    def test_T1_F1_04_stream_step_payload_schema_and_trace_monotonicity(self):
        _, client = self._make_client()
        with client.stream(
            "POST",
            "/api/chat/stream",
            json={"question": "How do I reset my password?"},
        ) as resp:
            self.assertEqual(resp.status_code, 200)
            events = parse_sse_lines(resp.iter_lines())

        step_events = [e for e in events if e["event"] == "step"]
        self.assertGreaterEqual(len(step_events), 3)
        prev_len = 0
        for ev in step_events:
            data = ev["data"]
            self.assertIn("node", data)
            self.assertIn(data["step"], {"01", "02", "03", "04", "05", "06"})
            self.assertIn(data["status"], {"done", "warning"})
            self.assertTrue(data["trace_item"])
            self.assertIsInstance(data["trace"], list)
            self.assertGreater(len(data["trace"]), prev_len)
            self.assertEqual(data["trace"][-1], data["trace_item"])
            prev_len = len(data["trace"])

    def test_T1_F1_05_sync_chat_parity_and_audit_persistence(self):
        db_ctx, client = self._make_client()
        resp = client.post("/api/chat", json={"question": "How do I reset my password?"})
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        for key in ("answer", "source_used", "trace", "citations", "rewritten_query", "audit_id", "session_id"):
            self.assertIn(key, body)
        self.assertEqual(body["source_used"], "private_kb")
        self.assertIsInstance(body["audit_id"], int)

        con = sqlite3.connect(str(db_ctx.db_path))
        try:
            row = con.execute("SELECT id, source_used FROM query_audit WHERE id = ?", (body["audit_id"],)).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row[1], "private_kb")
        finally:
            con.close()

    # ------------------------------------------------------------------
    # F2: Analytics & KB Gap Dashboard
    # ------------------------------------------------------------------

    def test_T1_F2_01_get_audit_schema_on_migrated_db(self):
        _, client = self._make_client(seed_from_prod=True)
        resp = client.get("/api/audit")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        for key in (
            "total_queries",
            "kb_deflected_count",
            "kb_deflection_rate",
            "source_breakdown",
            "knowledge_gaps",
            "downvoted_answers",
            "recent_logs",
            "recent_tickets",
        ):
            self.assertIn(key, data)
        self.assertEqual(data["total_queries"], 6)

    def test_T1_F2_02_get_audit_deflection_rate_calculation(self):
        _, client = self._make_client()
        client.post("/api/chat", json={"question": "How do I connect to the company VPN?"})
        client.post("/api/chat", json={"question": "How do I reset my password?"})
        client.post("/api/chat", json={"question": "What is the latest Microsoft Teams outage guidance?"})

        resp = client.get("/api/audit")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["total_queries"], 3)
        self.assertEqual(data["kb_deflected_count"], 2)
        self.assertEqual(data["kb_deflection_rate"], 66.7)

    def test_T1_F2_03_get_audit_aggregates_insufficient_knowledge_gaps(self):
        _, client = self._make_client()
        gap_q = "How do I configure Zscaler X99?"
        client.post("/api/chat", json={"question": gap_q})
        client.post("/api/chat", json={"question": gap_q})

        resp = client.get("/api/audit")
        self.assertEqual(resp.status_code, 200)
        gaps = resp.json()["knowledge_gaps"]
        matching = [g for g in gaps if g["question"] == gap_q]
        self.assertEqual(len(matching), 1)
        self.assertEqual(matching[0]["count"], 2)
        self.assertTrue(matching[0]["last_seen"])

    def test_T1_F2_04_get_audit_includes_recent_tickets_and_downvoted_answers(self):
        _, client = self._make_client()
        chat_res = client.post("/api/chat", json={"question": "How do I configure Zscaler X99?"}).json()
        audit_id = chat_res["audit_id"]

        fb_res = client.post(f"/api/audit/{audit_id}/feedback", json={"feedback": "down"})
        self.assertEqual(fb_res.status_code, 200)

        t_res = client.post(
            "/api/tickets",
            json={
                "question": "How do I configure Zscaler X99?",
                "answer": chat_res["answer"],
                "source_used": chat_res["source_used"],
                "audit_id": audit_id,
                "session_id": chat_res["session_id"],
            },
        )
        self.assertEqual(t_res.status_code, 201)

        analytics = client.get("/api/audit").json()
        self.assertTrue(any(d["id"] == audit_id and d["feedback"] == "down" for d in analytics["downvoted_answers"]))
        self.assertTrue(any(t["audit_id"] == audit_id for t in analytics["recent_tickets"]))

    def test_T1_F2_05_ui_analytics_modal_and_endpoint_contract(self):
        _, client = self._make_client()
        html = client.get("/").text
        js = client.get("/static/js/app.js").text
        self.assertIn('id="analyticsModal"', html)
        self.assertIn("topbar-right", html)
        self.assertIn("/api/audit", js)

    # ------------------------------------------------------------------
    # F3: One-Click IT Ticket Escalation
    # ------------------------------------------------------------------

    def test_T1_F3_01_create_ticket_p1_critical_sla_and_persistence(self):
        db_ctx, client = self._make_client()
        resp = client.post(
            "/api/tickets",
            json={"question": "Company-wide email and VPN outage affecting all 3,000 employees"},
        )
        self.assertEqual(resp.status_code, 201)
        ticket = resp.json()
        self.assertEqual(ticket["priority"], "P1")
        self.assertEqual(ticket["sla_response"], "15 minutes")
        self.assertEqual(ticket["sla_resolution"], "4 hours")
        self.assertIn("oncall@jaadu.com", ticket["contact"])
        self.assertEqual(ticket["status"], "open")

        con = sqlite3.connect(str(db_ctx.db_path))
        try:
            row = con.execute("SELECT priority, sla_response, sla_resolution FROM tickets WHERE id = ?", (ticket["id"],)).fetchone()
            self.assertEqual(row, ("P1", "15 minutes", "4 hours"))
        finally:
            con.close()

    def test_T1_F3_02_create_ticket_p2_high_team_blocker(self):
        _, client = self._make_client()
        resp = client.post(
            "/api/tickets",
            json={"question": "Entire Finance team cannot access payroll or M365, no workaround"},
        )
        self.assertEqual(resp.status_code, 201)
        ticket = resp.json()
        self.assertEqual(ticket["priority"], "P2")
        self.assertEqual(ticket["sla_response"], "1 hour")
        self.assertEqual(ticket["sla_resolution"], "8 hours")
        self.assertTrue(ticket["assigned_team"])
        self.assertTrue(ticket["contact"])

    def test_T1_F3_03_create_ticket_p3_medium_individual_vpn(self):
        _, client = self._make_client()
        resp = client.post(
            "/api/tickets",
            json={"question": "My VPN client fails to connect from home, OWA works"},
        )
        self.assertEqual(resp.status_code, 201)
        ticket = resp.json()
        self.assertEqual(ticket["priority"], "P3")
        self.assertEqual(ticket["sla_response"], "4 hours")
        self.assertEqual(ticket["sla_resolution"], "2 business days")
        self.assertIn(ticket["contact"], {"infra@jaadu.com", "helpdesk@jaadu.com"})

    def test_T1_F3_04_create_ticket_p4_low_standard_request(self):
        _, client = self._make_client()
        resp = client.post(
            "/api/tickets",
            json={"question": "Requesting Visio license installation, non-urgent"},
        )
        self.assertEqual(resp.status_code, 201)
        ticket = resp.json()
        self.assertEqual(ticket["priority"], "P4")
        self.assertEqual(ticket["sla_response"], "1 business day")
        self.assertEqual(ticket["sla_resolution"], "5 business days")

    def test_T1_F3_05_create_ticket_linked_to_audit_and_session(self):
        db_ctx, client = self._make_client()
        chat = client.post("/api/chat", json={"question": "How do I connect to the company VPN?", "session_id": "sess-link"}).json()
        resp = client.post(
            "/api/tickets",
            json={
                "question": "How do I connect to the company VPN?",
                "answer": chat["answer"],
                "source_used": chat["source_used"],
                "audit_id": chat["audit_id"],
                "session_id": "sess-link",
            },
        )
        self.assertEqual(resp.status_code, 201)
        ticket = resp.json()
        self.assertEqual(ticket["audit_id"], chat["audit_id"])
        self.assertEqual(ticket["session_id"], "sess-link")
        self.assertEqual(ticket["user_question"], "How do I connect to the company VPN?")
        self.assertEqual(ticket["assistant_answer"], chat["answer"])
        self.assertTrue(ticket["title"])
        self.assertTrue(ticket["summary"])

        con = sqlite3.connect(str(db_ctx.db_path))
        try:
            row = con.execute("SELECT audit_id, session_id FROM tickets WHERE id = ?", (ticket["id"],)).fetchone()
            self.assertEqual(row, (chat["audit_id"], "sess-link"))
        finally:
            con.close()

    # ------------------------------------------------------------------
    # F4: Expandable Source Excerpt Inspector
    # ------------------------------------------------------------------

    def test_T1_F4_01_kb_citation_unix_path_basename_and_snippet(self):
        _, client = self._make_client()
        unix_doc = [
            Document(
                page_content="Install Jaadu Secure VPN from portal.jaadu.internal.",
                metadata={"source": "data/sample_kb/company_it_handbook.md"},
            )
        ]
        with patch("app.rag.workflow.get_retriever", return_value=type("R", (), {"invoke": lambda self, q: unix_doc})()):
            res = client.post("/api/chat", json={"question": "How do I connect to the company VPN?"}).json()

        self.assertEqual(len(res["citations"]), 1)
        c = res["citations"][0]
        self.assertEqual(c["title"], "company_it_handbook.md")
        self.assertEqual(c["type"], "private_kb")
        self.assertEqual(c["snippet"], "Install Jaadu Secure VPN from portal.jaadu.internal.")

    def test_T1_F4_02_kb_citation_windows_backslash_normalized(self):
        _, client = self._make_client()
        win_doc = [
            Document(
                page_content="Page oncall@jaadu.com via #incidents for P1 outages.",
                metadata={"source": r"C:\Users\satya\Desktop\Jaadu\data\sample_kb\service_desk_runbook.md"},
            )
        ]
        with patch("app.rag.workflow.get_retriever", return_value=type("R", (), {"invoke": lambda self, q: win_doc})()):
            res = client.post("/api/chat", json={"question": "How do I connect to the company VPN?"}).json()

        c = res["citations"][0]
        self.assertEqual(c["title"], "service_desk_runbook.md")
        self.assertNotIn("\\", c["title"])
        self.assertNotIn(":", c["title"])
        self.assertEqual(c["snippet"], "Page oncall@jaadu.com via #incidents for P1 outages.")

    def test_T1_F4_03_web_citation_includes_url_title_and_snippet(self):
        _, client = self._make_client()
        res = client.post(
            "/api/chat",
            json={"question": "What is the latest Microsoft Teams outage guidance?"},
        ).json()
        self.assertEqual(res["source_used"], "web_search")
        self.assertGreaterEqual(len(res["citations"]), 1)
        for c in res["citations"]:
            self.assertEqual(c["type"], "web")
            self.assertTrue(c["url"].startswith("https://"))
            self.assertTrue(c["title"])
            self.assertTrue(c["snippet"])

    def test_T1_F4_04_multiple_distinct_chunks_preserved_and_exact_dups_collapsed(self):
        _, client = self._make_client()
        docs = [
            Document(page_content="Chunk one VPN setup", metadata={"source": r"C:\kb\company_it_handbook.md"}),
            Document(page_content="Chunk one VPN setup", metadata={"source": r"data\sample_kb\company_it_handbook.md"}),
            Document(page_content="Chunk two VPN troubleshooting", metadata={"source": r"C:\kb\company_it_handbook.md"}),
        ]
        with patch("app.rag.workflow.get_retriever", return_value=type("R", (), {"invoke": lambda self, q: docs})()):
            res = client.post("/api/chat", json={"question": "How do I connect to the company VPN?"}).json()

        self.assertEqual(len(res["citations"]), 2)
        self.assertEqual(res["citations"][0]["snippet"], "Chunk one VPN setup")
        self.assertEqual(res["citations"][1]["snippet"], "Chunk two VPN troubleshooting")

    def test_T1_F4_05_ui_citation_excerpt_toggle_contract(self):
        _, client = self._make_client()
        js = client.get("/static/js/app.js").text
        self.assertIn("cite-chip", js)
        self.assertIn("snippet", js)

    # ------------------------------------------------------------------
    # F5: Multi-Turn Conversation Memory
    # ------------------------------------------------------------------

    def test_T1_F5_01_sync_multiturn_followup_carries_history(self):
        _, client = self._make_client()
        r1 = client.post(
            "/api/chat",
            json={"question": "How do I connect to the company VPN?", "session_id": "s-vpn-1"},
        )
        self.assertEqual(r1.status_code, 200)

        r2 = client.post(
            "/api/chat",
            json={"question": "What if it fails after three attempts?", "session_id": "s-vpn-1"},
        )
        self.assertEqual(r2.status_code, 200)
        body2 = r2.json()
        self.assertIn("helpdesk.jaadu.internal", body2["answer"])
        self.assertIn("vpn", body2["answer"].lower())

    def test_T1_F5_02_stream_multiturn_shares_session_store(self):
        _, client = self._make_client()
        with client.stream(
            "POST",
            "/api/chat/stream",
            json={"question": "I lost my MFA phone", "session_id": "s-mfa-stream"},
        ) as r1:
            self.assertEqual(r1.status_code, 200)
            _ = parse_sse_lines(r1.iter_lines())

        with client.stream(
            "POST",
            "/api/chat/stream",
            json={"question": "What details do I need to give IT?", "session_id": "s-mfa-stream"},
        ) as r2:
            self.assertEqual(r2.status_code, 200)
            events2 = parse_sse_lines(r2.iter_lines())

        done2 = events2[-1]["data"]
        self.assertIn("employee ID", done2["answer"])
        self.assertIn("manager's name", done2["answer"])
        self.assertEqual(len(session.get_history("s-mfa-stream")), 4)

    def test_T1_F5_03_session_reset_clears_history(self):
        _, client = self._make_client()
        client.post("/api/chat", json={"question": "I lost my MFA phone", "session_id": "s-123"})
        self.assertEqual(len(session.get_history("s-123")), 2)

        reset_res = client.post("/api/session/reset", json={"session_id": "s-123"})
        self.assertEqual(reset_res.status_code, 200)
        self.assertEqual(reset_res.json(), {"status": "reset", "session_id": "s-123"})
        self.assertEqual(session.get_history("s-123"), [])

    def test_T1_F5_04_session_isolation_between_users(self):
        _, client = self._make_client()
        client.post("/api/chat", json={"question": "I lost my MFA phone", "session_id": "alice"})
        bob_res = client.post(
            "/api/chat",
            json={"question": "What was I just asking about?", "session_id": "bob"},
        ).json()
        self.assertNotIn("employee ID", bob_res["answer"])
        self.assertNotIn("mfa", bob_res["answer"].lower())

    def test_T1_F5_05_ui_new_chat_calls_session_reset_contract(self):
        _, client = self._make_client()
        html = client.get("/").text
        js = client.get("/static/js/app.js").text
        self.assertIn('id="clearChat"', html)
        self.assertIn("/api/session/reset", js)

    # ------------------------------------------------------------------
    # F6: Feedback Loop (👍 / 👎)
    # ------------------------------------------------------------------

    def test_T1_F6_01_feedback_up_persists_in_sqlite(self):
        db_ctx, client = self._make_client()
        audit_id = client.post("/api/chat", json={"question": "How do I connect to the company VPN?"}).json()["audit_id"]
        res = client.post(f"/api/audit/{audit_id}/feedback", json={"feedback": "up"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), {"audit_id": audit_id, "feedback": "up"})

        con = sqlite3.connect(str(db_ctx.db_path))
        try:
            fb = con.execute("SELECT feedback FROM query_audit WHERE id = ?", (audit_id,)).fetchone()[0]
            self.assertEqual(fb, "up")
        finally:
            con.close()

    def test_T1_F6_02_feedback_down_appears_in_analytics(self):
        _, client = self._make_client()
        audit_id = client.post("/api/chat", json={"question": "How do I reset my password?"}).json()["audit_id"]
        res = client.post(f"/api/audit/{audit_id}/feedback", json={"feedback": "down"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), {"audit_id": audit_id, "feedback": "down"})

        analytics = client.get("/api/audit").json()
        self.assertEqual([d["id"] for d in analytics["downvoted_answers"]], [audit_id])

    def test_T1_F6_03_feedback_overwrite_up_to_down(self):
        _, client = self._make_client()
        audit_id = client.post("/api/chat", json={"question": "What is our MFA policy?"}).json()["audit_id"]
        self.assertEqual(client.post(f"/api/audit/{audit_id}/feedback", json={"feedback": "up"}).status_code, 200)
        self.assertEqual(client.post(f"/api/audit/{audit_id}/feedback", json={"feedback": "down"}).status_code, 200)

        analytics = client.get("/api/audit").json()
        self.assertEqual([d["id"] for d in analytics["downvoted_answers"]], [audit_id])

    def test_T1_F6_04_legacy_pre_migration_db_migration_preserves_rows(self):
        db_ctx, client = self._make_client(legacy_pre_migration=True)
        analytics = client.get("/api/audit").json()
        self.assertEqual(analytics["total_queries"], 6)
        self.assertEqual(analytics["kb_deflected_count"], 3)
        self.assertEqual(analytics["downvoted_answers"], [])

        con = sqlite3.connect(str(db_ctx.db_path))
        try:
            cols = {r[1] for r in con.execute("PRAGMA table_info(query_audit)").fetchall()}
            self.assertTrue({"feedback", "session_id", "answer"}.issubset(cols))
            rows = con.execute("SELECT id, feedback FROM query_audit ORDER BY id").fetchall()
            self.assertEqual(len(rows), 6)
            self.assertTrue(all(r[1] is None for r in rows))
        finally:
            con.close()

    def test_T1_F6_05_ui_feedback_controls_contract(self):
        _, client = self._make_client()
        js = client.get("/static/js/app.js").text
        self.assertIn("/feedback", js)

    # ------------------------------------------------------------------
    # F7: Non-Regression, Migration & Stack Compliance
    # ------------------------------------------------------------------

    def test_T1_F7_01_health_endpoint(self):
        _, client = self._make_client()
        res = client.get("/api/health")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), {"status": "ok", "service": "Jaadu"})

    def test_T1_F7_02_root_html_renders_existing_elements(self):
        _, client = self._make_client()
        res = client.get("/")
        self.assertEqual(res.status_code, 200)
        self.assertIn("text/html", res.headers.get("content-type", ""))
        html = res.text
        for marker in ("flow-steps", "01", "06", 'id="chatForm"', 'id="trace"', 'id="clearChat"', 'id="uploadModal"'):
            self.assertIn(marker, html)

    def test_T1_F7_03_ingest_md_with_valid_admin_key(self):
        _, client = self._make_client()
        admin_key = get_settings().admin_api_key
        res = client.post(
            "/api/ingest",
            headers={"X-Admin-Key": admin_key},
            files={"file": ("printer_setup.md", b"# Printer Setup\nConnect to print-srv-01.jaadu.internal.", "text/markdown")},
        )
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(body["message"], "Document indexed")
        self.assertEqual(body["file"], "printer_setup.md")
        self.assertGreater(body["chunks"], 0)
        self.assertGreater(body["ids_created"], 0)

    def test_T1_F7_04_legacy_chat_payload_without_session_id(self):
        _, client = self._make_client()
        res = client.post("/api/chat", json={"question": "Hello!"})
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(body["source_used"], "direct")
        self.assertTrue(body["answer"])
        self.assertIsInstance(body["trace"], list)
        self.assertIsInstance(body["citations"], list)

    def test_T1_F7_05_sqlite_wal_mode_and_tables_after_init(self):
        db_ctx, _ = self._make_client(seed_from_prod=True)
        con = sqlite3.connect(str(db_ctx.db_path))
        try:
            mode = con.execute("PRAGMA journal_mode").fetchone()[0]
            self.assertEqual(mode.lower(), "wal")
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            self.assertTrue({"query_audit", "tickets"}.issubset(tables))
            count = con.execute("SELECT COUNT(*) FROM query_audit").fetchone()[0]
            self.assertEqual(count, 6)
        finally:
            con.close()


if __name__ == "__main__":
    unittest.main()
