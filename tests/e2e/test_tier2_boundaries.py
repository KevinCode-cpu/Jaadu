import sqlite3
import threading
import unittest
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from langchain_core.documents import Document

from app.core.config import Settings, get_settings
from app.services import audit, session
from tests.e2e.helpers import (
    CDPBrowser,
    TempAuditDB,
    UvicornShimServer,
    get_app,
    install_deterministic_shims,
    parse_sse_lines,
)


class TestTier2Boundaries(unittest.TestCase):
    """Tier 2: 35 boundary, corner, and negative-input tests across F1-F7 (T2-F1-01 .. T2-F7-05)."""

    def _make_client(self, **db_kwargs) -> tuple[TempAuditDB, TestClient]:
        db_ctx = TempAuditDB(**db_kwargs)
        db_ctx.__enter__()
        shim_stack = install_deterministic_shims()
        if shim_stack is not None:
            self.addCleanup(shim_stack.close)
        self.addCleanup(db_ctx.__exit__, None, None, None)
        client = TestClient(get_app())
        return db_ctx, client

    def _start_browser_env(self, *, step_delay: float = 0.02) -> tuple[TempAuditDB, UvicornShimServer, CDPBrowser]:
        db_ctx = TempAuditDB()
        db_ctx.__enter__()
        self.addCleanup(db_ctx.__exit__, None, None, None)

        server = UvicornShimServer(db_ctx.db_path, upload_dir=db_ctx.upload_dir, step_delay=step_delay)
        self.addCleanup(server.stop)
        server.start()

        browser = CDPBrowser()
        self.addCleanup(browser.close)
        browser.start()
        return db_ctx, server, browser

    # ------------------------------------------------------------------
    # F1 Boundaries: SSE & Chat Validation / Error Paths
    # ------------------------------------------------------------------

    def test_T2_F1_01_stream_empty_or_one_char_question_422(self):
        db_ctx, client = self._make_client()
        for q in ("", "a"):
            with self.subTest(q=q):
                res = client.post("/api/chat/stream", json={"question": q})
                self.assertEqual(res.status_code, 422)

        con = sqlite3.connect(str(db_ctx.db_path))
        try:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM query_audit").fetchone()[0], 0)
        finally:
            con.close()

    def test_T2_F1_02_stream_over_max_length_3001_422(self):
        _, client = self._make_client()
        res = client.post("/api/chat/stream", json={"question": "q" * 3001})
        self.assertEqual(res.status_code, 422)

    def test_T2_F1_03_stream_min_length_boundary_2_chars(self):
        _, client = self._make_client()
        with client.stream("POST", "/api/chat/stream", json={"question": "hi"}) as resp:
            self.assertEqual(resp.status_code, 200)
            events = parse_sse_lines(resp.iter_lines())
        self.assertEqual(events[0]["event"], "start")
        self.assertEqual(events[-1]["event"], "done")
        self.assertEqual(events[-1]["data"]["source_used"], "direct")

    def test_T2_F1_04_stream_mid_workflow_exception_emits_error_event(self):
        _, client = self._make_client()

        class FailingAfterRouteLLM:
            def with_structured_output(self, schema, method="json_mode"):
                class _R:
                    def invoke(self, prompt):
                        from app.rag.state import RouteDecision

                        if schema is RouteDecision:
                            return RouteDecision(route="direct")
                        raise RuntimeError("Unexpected grader failure")

                return _R()

            def invoke(self, prompt):
                raise RuntimeError("Simulated mid-stream LLM outage")

        with patch("app.rag.workflow.llm", return_value=FailingAfterRouteLLM()):
            with client.stream("POST", "/api/chat/stream", json={"question": "Hello there"}) as resp:
                self.assertEqual(resp.status_code, 200)
                events = parse_sse_lines(resp.iter_lines())

        err_events = [e for e in events if e["event"] == "error"]
        self.assertEqual(len(err_events), 1)
        self.assertIn("detail", err_events[0]["data"])
        self.assertIn("Simulated mid-stream LLM outage", err_events[0]["data"]["detail"])

    def test_T2_F1_05_stream_retry_exhausted_emits_rewrite_and_insufficient(self):
        _, client = self._make_client()
        with client.stream(
            "POST",
            "/api/chat/stream",
            json={"question": "What is the BIOS unlock code for Rig-Z99?"},
        ) as resp:
            self.assertEqual(resp.status_code, 200)
            events = parse_sse_lines(resp.iter_lines())

        step_events = [e for e in events if e["event"] == "step"]
        nodes = [e["data"]["node"] for e in step_events]
        self.assertIn("rewrite_query", nodes)
        self.assertEqual(nodes[-1], "insufficient")
        self.assertEqual(step_events[-1]["data"]["step"], "06")
        self.assertEqual(step_events[-1]["data"]["status"], "warning")
        self.assertEqual(events[-1]["event"], "done")
        self.assertEqual(events[-1]["data"]["source_used"], "insufficient_evidence")
        self.assertEqual(events[-1]["data"]["citations"], [])

    # ------------------------------------------------------------------
    # F2 Boundaries: Analytics Edge Cases
    # ------------------------------------------------------------------

    def test_T2_F2_01_audit_empty_db_zero_division_safe(self):
        _, client = self._make_client()
        res = client.get("/api/audit")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["total_queries"], 0)
        self.assertEqual(data["kb_deflected_count"], 0)
        self.assertEqual(data["kb_deflection_rate"], 0.0)
        self.assertEqual(data["knowledge_gaps"], [])
        self.assertEqual(data["downvoted_answers"], [])
        self.assertEqual(data["recent_logs"], [])
        self.assertEqual(data["recent_tickets"], [])

    def test_T2_F2_02_audit_null_columns_and_malformed_trace_json(self):
        db_ctx, client = self._make_client()
        con = sqlite3.connect(str(db_ctx.db_path))
        try:
            con.execute(
                "INSERT INTO query_audit(created_at, question, source_used, trace_json, feedback, session_id, answer) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("2026-10-01T00:00:00+00:00", "Legacy null row", "direct", "{malformed-json", None, None, None),
            )
            con.commit()
        finally:
            con.close()

        res = client.get("/api/audit")
        self.assertEqual(res.status_code, 200)
        logs = res.json()["recent_logs"]
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["trace"], [])
        self.assertIsNone(logs[0]["feedback"])

    def test_T2_F2_03_audit_recent_logs_bounded_newest_first(self):
        _, client = self._make_client()
        for i in range(30):
            audit.write_audit(f"Question {i}", "direct", ["step"])

        res = client.get("/api/audit")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["total_queries"], 30)
        self.assertEqual(len(data["recent_logs"]), 25)
        ids = [r["id"] for r in data["recent_logs"]]
        self.assertEqual(ids, sorted(ids, reverse=True))

    def test_T2_F2_04_audit_zero_percent_kb_deflection(self):
        _, client = self._make_client()
        audit.write_audit("Hello", "direct", ["t"])
        audit.write_audit("Latest outage", "web_search", ["t"])
        data = client.get("/api/audit").json()
        self.assertEqual(data["kb_deflected_count"], 0)
        self.assertEqual(data["kb_deflection_rate"], 0.0)

    def test_T2_F2_05_audit_hundred_percent_kb_deflection(self):
        _, client = self._make_client()
        audit.write_audit("VPN?", "private_kb", ["t"])
        audit.write_audit("MFA?", "private_kb", ["t"])
        data = client.get("/api/audit").json()
        self.assertEqual(data["kb_deflected_count"], 2)
        self.assertEqual(data["kb_deflection_rate"], 100.0)

    # ------------------------------------------------------------------
    # F3 Boundaries: Ticket Validation, SLA Enforcement & Injection Safety
    # ------------------------------------------------------------------

    def test_T2_F3_01_ticket_missing_or_empty_question_422(self):
        db_ctx, client = self._make_client()
        for payload in ({}, {"question": ""}, {"question": "   "}):
            with self.subTest(payload=payload):
                res = client.post("/api/tickets", json=payload)
                self.assertEqual(res.status_code, 422)

        con = sqlite3.connect(str(db_ctx.db_path))
        try:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM tickets").fetchone()[0], 0)
        finally:
            con.close()

    def test_T2_F3_02_ticket_enforces_canonical_sla_over_llm_hallucination(self):
        _, client = self._make_client()

        class BogusSLATicketLLM:
            def invoke(self, prompt):
                return type(
                    "R",
                    (),
                    {
                        "content": (
                            '{"priority":"P1","assigned_team":"On-Call Engineer (P1 only)",'
                            '"contact":"wrong@evil.test","sla_response":"30 mins","sla_resolution":"99 days",'
                            '"title":"Core outage","summary":"All systems down."}'
                        )
                    },
                )()

        with patch("app.services.tickets._get_llm", return_value=BogusSLATicketLLM()):
            res = client.post("/api/tickets", json={"question": "Company-wide core outage"})

        self.assertEqual(res.status_code, 201)
        t = res.json()
        self.assertEqual(t["priority"], "P1")
        self.assertEqual(t["sla_response"], "15 minutes")
        self.assertEqual(t["sla_resolution"], "4 hours")
        self.assertEqual(t["contact"], "oncall@jaadu.com / Slack #incidents")

    def test_T2_F3_03_ticket_minimal_payload_defaults(self):
        _, client = self._make_client()
        res = client.post("/api/tickets", json={"question": "VPN broken"})
        self.assertEqual(res.status_code, 201)
        t = res.json()
        self.assertIsNone(t["audit_id"])
        self.assertEqual(t["status"], "open")
        self.assertEqual(t["assistant_answer"], "")

    def test_T2_F3_04_ticket_invalid_llm_output_clean_error_no_partial_row(self):
        db_ctx, client = self._make_client()

        class InvalidTicketLLM:
            def invoke(self, prompt):
                return type("R", (), {"content": '{"priority":"P9","title":"Bad","summary":"Bad"}'})()

        with patch("app.services.tickets._get_llm", return_value=InvalidTicketLLM()):
            res = client.post("/api/tickets", json={"question": "Broken ticket test"})

        self.assertIn(res.status_code, (400, 422, 502))
        con = sqlite3.connect(str(db_ctx.db_path))
        try:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM tickets").fetchone()[0], 0)
        finally:
            con.close()

    def test_T2_F3_05_ticket_xss_and_sql_injection_payload_safe(self):
        nasty_q = 'VPN <img src=x onerror="window.__xss_ticket=1">\'; DROP TABLE tickets;--'
        with TempAuditDB() as db_ctx, install_deterministic_shims():
            client = TestClient(get_app())
            res = client.post(
                "/api/tickets",
                json={"question": nasty_q, "user_notes": '<img src=x onerror="window.__xss_notes=1">'},
            )
            self.assertEqual(res.status_code, 201)
            self.assertEqual(res.json()["user_question"], nasty_q)

            con = sqlite3.connect(str(db_ctx.db_path))
            try:
                count = con.execute("SELECT COUNT(*) FROM tickets").fetchone()[0]
                self.assertEqual(count, 1)
            finally:
                con.close()

        _, server, browser = self._start_browser_env(step_delay=0.02)
        browser.navigate(server.base_url)
        browser.submit_chat(nasty_q)
        browser.wait_for(
            "document.querySelectorAll('#chat .message.assistant:not(.welcome-message):not(.thinking-message)').length >= 1"
        )
        self.assertIsNone(browser.eval_js("window.__xss_ticket"))

        escalated = browser.eval_js(
            """
            const msgs = document.querySelectorAll('#chat .message.assistant:not(.welcome-message):not(.thinking-message)');
            const msg = msgs[msgs.length - 1];
            if (!msg) return false;
            const btns = Array.from(msg.querySelectorAll('button'));
            const target = btns.find(b => /escalate|ticket/i.test((b.textContent || '') + ' ' + (b.getAttribute('aria-label') || '')));
            if (!target) return false;
            target.click();
            return true;
            """
        )
        self.assertTrue(escalated, "Could not find Escalate to IT Ticket button in last assistant message")
        browser.wait_for("document.querySelectorAll('.ticket-card').length >= 1")
        self.assertIsNone(browser.eval_js("window.__xss_ticket"))
        self.assertIsNone(browser.eval_js("window.__xss_notes"))
        self.assertEqual(
            browser.eval_js(
                "document.querySelectorAll('#chat img, #chat script, .ticket-card img, .ticket-card script').length"
            ),
            0,
        )
        chat_text = browser.eval_js("document.getElementById('chat').innerText")
        self.assertIn("<img", chat_text)

        opened = browser.eval_js(
            """
            const btns = Array.from(document.querySelectorAll('.topbar-right button'));
            const ab = btns.find(b => /analytics/i.test((b.textContent || '') + ' ' + (b.title || '') + ' ' + (b.getAttribute('aria-label') || '')));
            if (!ab) return false;
            ab.click();
            return true;
            """
        )
        self.assertTrue(opened, "Could not find Analytics button in .topbar-right")
        browser.wait_for("!document.getElementById('analyticsModal').classList.contains('hidden')")
        browser.wait_for("document.getElementById('analyticsModal').innerText.includes('VPN')")
        self.assertIsNone(browser.eval_js("window.__xss_ticket"))
        self.assertEqual(
            browser.eval_js("document.querySelectorAll('#analyticsModal img, #analyticsModal script').length"),
            0,
        )
        modal_text = browser.eval_js("document.getElementById('analyticsModal').innerText")
        self.assertIn("<img", modal_text)
        browser.assert_no_errors()

    # ------------------------------------------------------------------
    # F4 Boundaries: Citation Normalization & Edge Inputs
    # ------------------------------------------------------------------

    def test_T2_F4_01_citation_deep_windows_backslash_path(self):
        _, client = self._make_client()
        docs = [Document(page_content="Deep policy doc", metadata={"source": r"C:\a\b\c\policy_v2.pdf"})]
        with patch("app.rag.workflow.get_retriever", return_value=type("R", (), {"invoke": lambda self, q: docs})()):
            res = client.post("/api/chat", json={"question": "How do I connect to the company VPN?"}).json()
        self.assertEqual(res["citations"][0]["title"], "policy_v2.pdf")
        self.assertNotIn("\\", res["citations"][0]["title"])

    def test_T2_F4_02_citation_missing_or_empty_source_fallback(self):
        _, client = self._make_client()
        docs = [
            Document(page_content="No source key", metadata={}),
            Document(page_content="Empty source key", metadata={"source": ""}),
        ]
        with patch("app.rag.workflow.get_retriever", return_value=type("R", (), {"invoke": lambda self, q: docs})()):
            res = client.post("/api/chat", json={"question": "How do I connect to the company VPN?"}).json()
        self.assertEqual([c["title"] for c in res["citations"]], ["Private KB", "Private KB"])

    def test_T2_F4_03_citation_xss_snippet_preserved_and_escaped_in_ui_js(self):
        xss_snippet = 'XssMarkerToken <img src=x onerror="window.__xss_cite=1"> VPN instructions'
        with TempAuditDB(), install_deterministic_shims():
            client = TestClient(get_app())
            docs = [Document(page_content=xss_snippet, metadata={"source": r"C:\kb\xss.md"})]
            with patch("app.rag.workflow.get_retriever", return_value=type("R", (), {"invoke": lambda self, q: docs})()):
                res = client.post("/api/chat", json={"question": "How do I connect to the company VPN?"}).json()
            self.assertEqual(res["citations"][0]["snippet"], xss_snippet)

        _, server, browser = self._start_browser_env(step_delay=0.02)
        admin_key = get_settings().admin_api_key
        doc_bytes = f"# XSS Citation Test\n{xss_snippet}\n".encode("utf-8")
        up = httpx.post(
            f"{server.base_url}/api/ingest",
            headers={"X-Admin-Key": admin_key},
            files={"file": ("xss_cite.md", doc_bytes, "text/markdown")},
            timeout=10.0,
        )
        self.assertEqual(up.status_code, 200)

        browser.navigate(server.base_url)
        browser.submit_chat("What is XssMarkerToken?")
        browser.wait_for(
            "document.querySelectorAll('#chat .message.assistant:not(.welcome-message):not(.thinking-message)').length >= 1"
        )
        clicked = browser.eval_js(
            """
            const msgs = document.querySelectorAll('#chat .message.assistant:not(.welcome-message):not(.thinking-message)');
            const chip = msgs[msgs.length - 1]?.querySelector('.citations .cite-chip');
            if (!chip) return false;
            chip.click();
            return true;
            """
        )
        self.assertTrue(clicked, "Could not find .citations .cite-chip to expand")
        browser.wait_for(
            """
            (() => {
              const msgs = document.querySelectorAll('#chat .message.assistant:not(.welcome-message):not(.thinking-message)');
              const c = msgs[msgs.length - 1]?.querySelector('.citations');
              return !!c && c.innerText.includes('XssMarkerToken');
            })()
            """
        )
        self.assertIsNone(browser.eval_js("window.__xss_cite"))
        self.assertEqual(browser.eval_js("document.querySelectorAll('#chat img, #chat script').length"), 0)
        citations_text = browser.eval_js(
            """
            const msgs = document.querySelectorAll('#chat .message.assistant:not(.welcome-message):not(.thinking-message)');
            return msgs[msgs.length - 1].querySelector('.citations').innerText;
            """
        )
        self.assertIn("<img", citations_text)
        browser.assert_no_errors()

    def test_T2_F4_04_empty_citations_on_direct_and_insufficient(self):
        _, client = self._make_client()
        direct = client.post("/api/chat", json={"question": "Hello!"}).json()
        insuff = client.post("/api/chat", json={"question": "Unknown Rig-Z99 unlock code"}).json()
        self.assertEqual(direct["citations"], [])
        self.assertEqual(insuff["citations"], [])

    def test_T2_F4_05_long_multiline_markdown_citation_snippet(self):
        _, client = self._make_client()
        long_md = "# VPN Guide\n" + ("- Step item with `code` and **bold** text.\n" * 30)
        docs = [Document(page_content=long_md, metadata={"source": r"C:\kb\long_guide.md"})]
        with patch("app.rag.workflow.get_retriever", return_value=type("R", (), {"invoke": lambda self, q: docs})()):
            res = client.post("/api/chat", json={"question": "How do I connect to the company VPN?"}).json()
        self.assertEqual(res["citations"][0]["snippet"], long_md)
        self.assertGreater(len(res["citations"][0]["snippet"]), 900)

    # ------------------------------------------------------------------
    # F5 Boundaries: Session Memory Bounds, Reset & Concurrency
    # ------------------------------------------------------------------

    def test_T2_F5_01_empty_session_id_does_not_pollute_global_history(self):
        _, client = self._make_client()
        res = client.post("/api/chat", json={"question": "How do I connect to the company VPN?", "session_id": ""})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(session.get_history(""), [])

    def test_T2_F5_02_turn_window_bounded_at_max_turns(self):
        _, client = self._make_client()
        for i in range(1, 8):
            res = client.post(
                "/api/chat",
                json={"question": f"Hello turn {i}", "session_id": "s-bound"},
            )
            self.assertEqual(res.status_code, 200)

        hist = session.get_history("s-bound")
        self.assertEqual(len(hist), 10)
        self.assertEqual(hist[0]["content"], "Hello turn 3")
        self.assertEqual(hist[-2]["content"], "Hello turn 7")

    def test_T2_F5_03_reset_unknown_session_idempotent_200(self):
        _, client = self._make_client()
        res = client.post("/api/session/reset", json={"session_id": "never-existed"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), {"status": "reset", "session_id": "never-existed"})

    def test_T2_F5_04_reset_missing_or_empty_session_id_422(self):
        _, client = self._make_client()
        for payload in ({}, {"session_id": ""}, {"session_id": "   "}):
            with self.subTest(payload=payload):
                res = client.post("/api/session/reset", json=payload)
                self.assertEqual(res.status_code, 422)

    def test_T2_F5_05_concurrent_session_access_thread_safe(self):
        _, client = self._make_client()
        errors: list[Exception] = []

        def worker(idx: int):
            try:
                for step in range(4):
                    r = client.post(
                        "/api/chat",
                        json={"question": f"Hello {idx}-{step}", "session_id": f"conc-{idx % 2}"},
                    )
                    if r.status_code != 200:
                        raise AssertionError(f"Expected 200, got {r.status_code}: {r.text}")
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        self.assertLessEqual(len(session.get_history("conc-0")), 10)
        self.assertLessEqual(len(session.get_history("conc-1")), 10)

    # ------------------------------------------------------------------
    # F6 Boundaries: Feedback Validation, 404 & Toggle
    # ------------------------------------------------------------------

    def test_T2_F6_01_feedback_nonexistent_audit_id_404(self):
        _, client = self._make_client()
        self.assertEqual(client.get("/api/audit").status_code, 200)
        res = client.post("/api/audit/999999/feedback", json={"feedback": "up"})
        self.assertEqual(res.status_code, 404)

    def test_T2_F6_02_feedback_invalid_value_422(self):
        db_ctx, client = self._make_client()
        audit_id = client.post("/api/chat", json={"question": "Hello!"}).json()["audit_id"]
        for bad in ("neutral", "", "UP", None):
            with self.subTest(bad=bad):
                res = client.post(f"/api/audit/{audit_id}/feedback", json={"feedback": bad})
                self.assertEqual(res.status_code, 422)

        con = sqlite3.connect(str(db_ctx.db_path))
        try:
            self.assertIsNone(con.execute("SELECT feedback FROM query_audit WHERE id = ?", (audit_id,)).fetchone()[0])
        finally:
            con.close()

    def test_T2_F6_03_feedback_non_integer_audit_id_422(self):
        _, client = self._make_client()
        res = client.post("/api/audit/abc/feedback", json={"feedback": "up"})
        self.assertEqual(res.status_code, 422)

    def test_T2_F6_04_idempotent_init_db_preserves_existing_feedback(self):
        db_ctx, client = self._make_client()
        audit_id = client.post("/api/chat", json={"question": "Hello!"}).json()["audit_id"]
        client.post(f"/api/audit/{audit_id}/feedback", json={"feedback": "down"})

        audit.init_db()
        audit.init_db()

        con = sqlite3.connect(str(db_ctx.db_path))
        try:
            fb = con.execute("SELECT feedback FROM query_audit WHERE id = ?", (audit_id,)).fetchone()[0]
            self.assertEqual(fb, "down")
        finally:
            con.close()

    def test_T2_F6_05_flip_down_to_up_removes_from_downvoted_answers(self):
        _, client = self._make_client()
        audit_id = client.post("/api/chat", json={"question": "How do I reset my password?"}).json()["audit_id"]
        client.post(f"/api/audit/{audit_id}/feedback", json={"feedback": "down"})
        self.assertEqual(len(client.get("/api/audit").json()["downvoted_answers"]), 1)

        client.post(f"/api/audit/{audit_id}/feedback", json={"feedback": "up"})
        self.assertEqual(client.get("/api/audit").json()["downvoted_answers"], [])

    # ------------------------------------------------------------------
    # F7 Boundaries: Non-Regression Security, Validation & WAL Concurrency
    # ------------------------------------------------------------------

    def test_T2_F7_01_ingest_missing_or_wrong_admin_key_401(self):
        _, client = self._make_client()
        for hdrs in ({}, {"X-Admin-Key": "wrong-key"}):
            with self.subTest(hdrs=hdrs):
                res = client.post(
                    "/api/ingest",
                    headers=hdrs,
                    files={"file": ("doc.md", b"# Doc\nText", "text/markdown")},
                )
                self.assertEqual(res.status_code, 401)

    def test_T2_F7_02_ingest_unsupported_extension_400(self):
        _, client = self._make_client()
        admin_key = get_settings().admin_api_key
        res = client.post(
            "/api/ingest",
            headers={"X-Admin-Key": admin_key},
            files={"file": ("malware.exe", b"MZ...", "application/octet-stream")},
        )
        self.assertEqual(res.status_code, 400)
        self.assertIn(".md", res.json()["detail"])

    def test_T2_F7_03_chat_whitespace_or_empty_question_422(self):
        _, client = self._make_client()
        for q in ("", " ", "a"):
            with self.subTest(q=q):
                res = client.post("/api/chat", json={"question": q})
                self.assertEqual(res.status_code, 422)

    def test_T2_F7_04_settings_no_new_api_keys_required(self):
        api_key_fields = {name for name in Settings.model_fields if "api_key" in name}
        self.assertEqual(
            api_key_fields,
            {"openai_api_key", "groq_api_key", "tavily_api_key", "pinecone_api_key", "admin_api_key"},
        )

    def test_T2_F7_05_concurrent_wal_sqlite_reads_and_writes(self):
        _, client = self._make_client()
        errors: list[Exception] = []

        def writer(idx: int):
            try:
                r = client.post("/api/chat", json={"question": f"How do I connect to the company VPN? #{idx}"})
                r.raise_for_status()
                aid = r.json()["audit_id"]
                fb = client.post(f"/api/audit/{aid}/feedback", json={"feedback": "down"})
                fb.raise_for_status()
                tk = client.post("/api/tickets", json={"question": f"VPN issue #{idx}", "audit_id": aid})
                tk.raise_for_status()
            except Exception as exc:
                errors.append(exc)

        def reader():
            try:
                for _ in range(5):
                    r = client.get("/api/audit")
                    r.raise_for_status()
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=writer, args=(i,)) for i in range(4)]
        threads += [threading.Thread(target=reader) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
