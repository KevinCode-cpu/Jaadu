import json
import sqlite3
import time
import unittest

import httpx

from app.core.config import get_settings
from tests.e2e.helpers import (
    TempAuditDB,
    UvicornShimServer,
    parse_sse_lines,
)


class TestTier3Combinations(unittest.TestCase):
    """Tier 3: 8 pairwise cross-feature integration tests over real TCP uvicorn (T3-01 .. T3-08)."""

    def _start_server(self, *, seed_from_prod: bool = False, step_delay: float = 0.06) -> tuple[TempAuditDB, UvicornShimServer]:
        db_ctx = TempAuditDB(seed_from_prod=seed_from_prod)
        db_ctx.__enter__()
        self.addCleanup(db_ctx.__exit__, None, None, None)

        server = UvicornShimServer(db_ctx.db_path, upload_dir=db_ctx.upload_dir, step_delay=step_delay)
        self.addCleanup(server.stop)
        server.start()
        return db_ctx, server

    def test_T3_01_sse_streaming_with_windows_path_citations(self):
        _, server = self._start_server(step_delay=0.07)
        arrived: list[tuple[float, dict]] = []

        with httpx.Client(base_url=server.base_url, timeout=15.0) as client:
            with client.stream(
                "POST",
                "/api/chat/stream",
                json={"question": "How do I connect to the company VPN?"},
            ) as resp:
                self.assertEqual(resp.status_code, 200)
                cur_event = "message"
                cur_data: list[str] = []
                for line in resp.iter_lines():
                    if line == "":
                        if cur_data:
                            arrived.append((time.monotonic(), {"event": cur_event, "data": json.loads("\n".join(cur_data))}))
                            cur_event = "message"
                            cur_data = []
                    elif line.startswith("event:"):
                        cur_event = line[len("event:") :].strip()
                    elif line.startswith("data:"):
                        cur_data.append(line[len("data:") :].lstrip())

        step_arrivals = [t for t, e in arrived if e["event"] == "step"]
        done_arrivals = [(t, e["data"]) for t, e in arrived if e["event"] == "done"]
        self.assertEqual(len(done_arrivals), 1)
        self.assertGreaterEqual(len(step_arrivals), 4)
        # Verify incremental arrival over TCP before done
        self.assertLess(step_arrivals[0], done_arrivals[0][0])
        self.assertGreater(done_arrivals[0][0] - step_arrivals[0], 0.10)

        done_data = done_arrivals[0][1]
        self.assertEqual(done_data["source_used"], "private_kb")
        titles = [c["title"] for c in done_data["citations"]]
        self.assertIn("company_it_handbook.md", titles)
        for c in done_data["citations"]:
            self.assertNotIn("\\", c["title"])
            self.assertTrue(c["snippet"])

    def test_T3_02_sse_multiturn_memory_and_session_reset(self):
        _, server = self._start_server(step_delay=0.03)
        sid = "s-mfa-t3"

        with httpx.Client(base_url=server.base_url, timeout=15.0) as client:
            with client.stream("POST", "/api/chat/stream", json={"question": "I lost my MFA phone", "session_id": sid}) as r1:
                self.assertEqual(r1.status_code, 200)
                _ = parse_sse_lines(r1.iter_lines())

            with client.stream(
                "POST",
                "/api/chat/stream",
                json={"question": "What details do I need to give IT?", "session_id": sid},
            ) as r2:
                self.assertEqual(r2.status_code, 200)
                e2 = parse_sse_lines(r2.iter_lines())

            done2 = e2[-1]["data"]
            self.assertIn("employee ID", done2["answer"])
            self.assertIn("manager's name", done2["answer"])

            reset_res = client.post("/api/session/reset", json={"session_id": sid})
            self.assertEqual(reset_res.status_code, 200)
            self.assertEqual(reset_res.json()["status"], "reset")

            with client.stream(
                "POST",
                "/api/chat/stream",
                json={"question": "What was I just asking about?", "session_id": sid},
            ) as r3:
                self.assertEqual(r3.status_code, 200)
                e3 = parse_sse_lines(r3.iter_lines())

            done3 = e3[-1]["data"]
            self.assertNotIn("employee ID", done3["answer"])
            self.assertNotIn("mfa", done3["answer"].lower())

    def test_T3_03_sse_stream_audit_id_to_feedback(self):
        db_ctx, server = self._start_server(step_delay=0.02)
        with httpx.Client(base_url=server.base_url, timeout=15.0) as client:
            with client.stream("POST", "/api/chat/stream", json={"question": "How do I reset my password?"}) as resp:
                self.assertEqual(resp.status_code, 200)
                events = parse_sse_lines(resp.iter_lines())

            audit_id = events[-1]["data"]["audit_id"]
            self.assertIsInstance(audit_id, int)
            fb_res = client.post(f"/api/audit/{audit_id}/feedback", json={"feedback": "down"})
            self.assertEqual(fb_res.status_code, 200)
            self.assertEqual(fb_res.json(), {"audit_id": audit_id, "feedback": "down"})

        con = sqlite3.connect(str(db_ctx.db_path))
        try:
            fb = con.execute("SELECT feedback FROM query_audit WHERE id = ?", (audit_id,)).fetchone()[0]
            self.assertEqual(fb, "down")
        finally:
            con.close()

    def test_T3_04_chat_downvote_escalate_to_ticket_and_analytics(self):
        _, server = self._start_server(step_delay=0.0)
        with httpx.Client(base_url=server.base_url, timeout=15.0) as client:
            chat = client.post("/api/chat", json={"question": "How do I configure Zscaler X99?", "session_id": "s-t3-04"}).json()
            aid = chat["audit_id"]

            self.assertEqual(client.post(f"/api/audit/{aid}/feedback", json={"feedback": "down"}).status_code, 200)
            tk_res = client.post(
                "/api/tickets",
                json={
                    "question": "How do I configure Zscaler X99?",
                    "answer": chat["answer"],
                    "source_used": chat["source_used"],
                    "audit_id": aid,
                    "session_id": "s-t3-04",
                },
            )
            self.assertEqual(tk_res.status_code, 201)

            analytics = client.get("/api/audit").json()
            self.assertEqual(analytics["total_queries"], 1)
            self.assertEqual([d["id"] for d in analytics["downvoted_answers"]], [aid])
            self.assertEqual(analytics["recent_tickets"][0]["audit_id"], aid)

    def test_T3_05_legacy_prod_db_copy_migration_and_analytics(self):
        _, server = self._start_server(seed_from_prod=True, step_delay=0.0)
        with httpx.Client(base_url=server.base_url, timeout=15.0) as client:
            chat = client.post(
                "/api/chat",
                json={"question": "What is the BIOS unlock code for Rig-Z99?"},
            ).json()
            self.assertEqual(chat["source_used"], "insufficient_evidence")

            fb = client.post(f"/api/audit/{chat['audit_id']}/feedback", json={"feedback": "down"})
            self.assertEqual(fb.status_code, 200)

            analytics = client.get("/api/audit").json()
            self.assertEqual(analytics["total_queries"], 7)
            self.assertEqual(analytics["kb_deflected_count"], 3)
            self.assertEqual(analytics["kb_deflection_rate"], 42.9)
            self.assertTrue(
                any("Rig-Z99" in g["question"] for g in analytics["knowledge_gaps"]),
                f"Expected Rig-Z99 gap in {analytics['knowledge_gaps']}",
            )
            self.assertEqual(len(analytics["downvoted_answers"]), 1)
            self.assertEqual(analytics["downvoted_answers"][0]["id"], chat["audit_id"])

    def test_T3_06_multiturn_memory_to_ticket_escalation(self):
        db_ctx, server = self._start_server(step_delay=0.0)
        sid = "s-laptop-t3"
        with httpx.Client(base_url=server.base_url, timeout=15.0) as client:
            r1 = client.post(
                "/api/chat",
                json={"question": "My company laptop keeps shutting down unexpectedly.", "session_id": sid},
            )
            self.assertEqual(r1.status_code, 200)
            r2 = client.post(
                "/api/chat",
                json={"question": "It is over 4 years old and diagnostics show disk errors.", "session_id": sid},
            ).json()

            tk = client.post(
                "/api/tickets",
                json={
                    "question": "My laptop is over 4 years old and shutting down unexpectedly",
                    "answer": r2["answer"],
                    "source_used": r2["source_used"],
                    "audit_id": r2["audit_id"],
                    "session_id": sid,
                },
            )
            self.assertEqual(tk.status_code, 201)
            ticket = tk.json()
            self.assertEqual(ticket["session_id"], sid)
            self.assertEqual(ticket["assigned_team"], "IT Infrastructure (Tier 2)")
            self.assertEqual(ticket["contact"], "infra@jaadu.com")

        con = sqlite3.connect(str(db_ctx.db_path))
        try:
            row = con.execute("SELECT session_id, contact FROM tickets WHERE id = ?", (ticket["id"],)).fetchone()
            self.assertEqual(row, (sid, "infra@jaadu.com"))
        finally:
            con.close()

    def test_T3_07_ingest_md_doc_and_query_normalized_citation(self):
        _, server = self._start_server(step_delay=0.0)
        admin_key = get_settings().admin_api_key
        doc_bytes = (
            b"# Jaadu Quantum Printer Setup\n"
            b"Connect to print-srv-09.jaadu.internal using driver QP-4200 from portal.jaadu.internal.\n"
        )
        with httpx.Client(base_url=server.base_url, timeout=15.0) as client:
            up = client.post(
                "/api/ingest",
                headers={"X-Admin-Key": admin_key},
                files={"file": ("quantum_printer_guide.md", doc_bytes, "text/markdown")},
            )
            self.assertEqual(up.status_code, 200)

            chat = client.post(
                "/api/chat",
                json={"question": "How do I connect to the Jaadu Quantum Printer?"},
            )
            self.assertEqual(chat.status_code, 200)
            body = chat.json()
            self.assertEqual(body["source_used"], "private_kb")
            self.assertEqual(len(body["citations"]), 1)
            c = body["citations"][0]
            self.assertEqual(c["title"], "quantum_printer_guide.md")
            self.assertNotIn("\\", c["title"])
            self.assertIn("print-srv-09.jaadu.internal", c["snippet"])

    def test_T3_08_feedback_toggle_down_to_up_updates_analytics(self):
        _, server = self._start_server(step_delay=0.0)
        with httpx.Client(base_url=server.base_url, timeout=15.0) as client:
            aid = client.post("/api/chat", json={"question": "How do I reset my password?"}).json()["audit_id"]
            self.assertEqual(client.post(f"/api/audit/{aid}/feedback", json={"feedback": "down"}).status_code, 200)

            a1 = client.get("/api/audit").json()
            self.assertEqual([d["id"] for d in a1["downvoted_answers"]], [aid])

            self.assertEqual(client.post(f"/api/audit/{aid}/feedback", json={"feedback": "up"}).status_code, 200)
            a2 = client.get("/api/audit").json()
            self.assertEqual(a2["downvoted_answers"], [])
            log = next(r for r in a2["recent_logs"] if r["id"] == aid)
            self.assertEqual(log["feedback"], "up")


if __name__ == "__main__":
    unittest.main()
