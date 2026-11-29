import asyncio
import json
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import openai
from fastapi.testclient import TestClient

from app.api import routes
from app.main import app
from app.services import audit, session, tickets


def _parse_sse_lines(lines) -> list[dict]:
    events: list[dict] = []
    current_event = "message"
    data_lines: list[str] = []

    def _flush() -> None:
        nonlocal current_event, data_lines
        if not data_lines:
            return
        raw_data = "\n".join(data_lines)
        try:
            parsed = json.loads(raw_data)
        except json.JSONDecodeError:
            parsed = raw_data
        events.append({"event": current_event, "data": parsed})
        current_event = "message"
        data_lines = []

    for raw_line in lines:
        line = raw_line.decode("utf-8") if isinstance(raw_line, (bytes, bytearray)) else str(raw_line)
        line = line.rstrip("\r\n")
        if line == "":
            _flush()
            continue
        if line.startswith(":"):
            continue
        if line.startswith("event:"):
            current_event = line[len("event:") :].strip()
        elif line.startswith("data:"):
            data_lines.append(line[len("data:") :].lstrip())

    _flush()
    return events


class TestApiRoutes(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self._tmpdir.name) / "test_api_audit.db")
        self.upload_dir = str(Path(self._tmpdir.name) / "uploads")
        self._db_patch = patch.object(audit.settings, "audit_db_path", self.db_path)
        self._upload_patch = patch.object(routes.settings, "upload_dir", self.upload_dir)
        self._db_patch.start()
        self._upload_patch.start()
        audit.init_db()
        with session._lock:
            session._sessions.clear()
        self.client = TestClient(app)

    def tearDown(self) -> None:
        self.client.close()
        with session._lock:
            session._sessions.clear()
        self._upload_patch.stop()
        self._db_patch.stop()
        self._tmpdir.cleanup()

    def _query_audit_rows(self) -> list[sqlite3.Row]:
        con = sqlite3.connect(self.db_path)
        con.row_factory = sqlite3.Row
        try:
            return con.execute("SELECT * FROM query_audit ORDER BY id ASC").fetchall()
        finally:
            con.close()

    def test_home_health_and_ingest_non_regression(self) -> None:
        home_resp = self.client.get("/")
        self.assertEqual(home_resp.status_code, 200)
        self.assertIn("text/html", home_resp.headers.get("content-type", ""))
        self.assertIn(routes.settings.app_name, home_resp.text)

        health_resp = self.client.get("/api/health")
        self.assertEqual(health_resp.status_code, 200)
        self.assertEqual(
            health_resp.json(),
            {"status": "ok", "service": routes.settings.app_name},
        )

        # Ingest: 401 unauthorized
        bad_key_resp = self.client.post(
            "/api/ingest",
            headers={"x-admin-key": "wrong-key"},
            files={"file": ("policy.txt", b"VPN guide", "text/plain")},
        )
        self.assertEqual(bad_key_resp.status_code, 401)

        # Ingest: 400 unsupported file extension
        bad_ext_resp = self.client.post(
            "/api/ingest",
            headers={"x-admin-key": routes.settings.admin_api_key},
            files={"file": ("malware.exe", b"binary", "application/octet-stream")},
        )
        self.assertEqual(bad_ext_resp.status_code, 400)

        # Ingest: 200 valid .txt file with mocked vectorstore add_documents
        captured_chunks = []

        def fake_add_documents(chunks):
            captured_chunks.extend(chunks)
            return [f"id-{i}" for i in range(len(chunks))]

        with patch.object(routes, "add_documents", side_effect=fake_add_documents):
            ok_resp = self.client.post(
                "/api/ingest",
                headers={"x-admin-key": routes.settings.admin_api_key},
                files={"file": ("vpn_notes.txt", b"Connect to vpn.company.com with MFA.", "text/plain")},
            )

        self.assertEqual(ok_resp.status_code, 200)
        body = ok_resp.json()
        self.assertEqual(body["message"], "Document indexed")
        self.assertEqual(body["file"], "vpn_notes.txt")
        self.assertEqual(body["chunks"], len(captured_chunks))
        self.assertEqual(body["ids_created"], len(captured_chunks))
        self.assertTrue((Path(self.upload_dir) / "vpn_notes.txt").exists())

    def test_chat_backward_compatible_and_multi_turn_memory(self) -> None:
        recorded_calls: list[dict] = []

        def fake_ask(question: str, session_id: str = "", chat_history=None):
            recorded_calls.append(
                {
                    "question": question,
                    "session_id": session_id,
                    "chat_history": list(chat_history or []),
                }
            )
            if len(recorded_calls) == 1:
                return {
                    "answer": "Download Cisco AnyConnect from the portal.",
                    "source_used": "private_kb",
                    "trace": ["Router -> KB", "Answer generation -> PRIVATE KB"],
                    "citations": [{"title": "vpn.md", "url": "", "type": "private_kb", "snippet": "Use portal."}],
                    "current_query": "",
                }
            return {
                "answer": "On macOS, open the DMG and sign in with SSO.",
                "source_used": "private_kb",
                "trace": ["Router -> KB"],
                "citations": [],
                "current_query": "Cisco AnyConnect macOS installation",
            }

        with patch.object(routes, "ask", side_effect=fake_ask):
            resp1 = self.client.post("/api/chat", json={"question": "  How do I install VPN?  "})
            self.assertEqual(resp1.status_code, 200)
            data1 = resp1.json()
            sid = data1["session_id"]
            self.assertTrue(sid)
            self.assertIsInstance(data1["audit_id"], int)
            self.assertEqual(data1["answer"], "Download Cisco AnyConnect from the portal.")
            self.assertEqual(data1["source_used"], "private_kb")
            self.assertEqual(data1["rewritten_query"], "How do I install VPN?")
            self.assertEqual(recorded_calls[0]["chat_history"], [])

            resp2 = self.client.post(
                "/api/chat",
                json={"question": "What about on macOS?", "session_id": sid},
            )
            self.assertEqual(resp2.status_code, 200)
            data2 = resp2.json()
            self.assertEqual(data2["session_id"], sid)
            self.assertEqual(data2["rewritten_query"], "Cisco AnyConnect macOS installation")
            self.assertEqual(
                recorded_calls[1]["chat_history"],
                [
                    {"role": "user", "content": "How do I install VPN?"},
                    {"role": "assistant", "content": "Download Cisco AnyConnect from the portal."},
                ],
            )

            # Whitespace session_id should generate a fresh non-empty session_id
            resp3 = self.client.post(
                "/api/chat",
                json={"question": "Hello", "session_id": "   "},
            )
            self.assertEqual(resp3.status_code, 200)
            self.assertTrue(resp3.json()["session_id"].strip())
            self.assertNotEqual(resp3.json()["session_id"], sid)

            # Leading/trailing whitespace around a 200-char session_id should strip before length check
            padded_sid = "  " + ("s" * 200) + "  "
            resp4 = self.client.post(
                "/api/chat",
                json={"question": "Hello again", "session_id": padded_sid},
            )
            self.assertEqual(resp4.status_code, 200)
            self.assertEqual(resp4.json()["session_id"], "s" * 200)

        rows = self._query_audit_rows()
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows[0]["session_id"], sid)
        self.assertEqual(rows[0]["answer"], "Download Cisco AnyConnect from the portal.")

    def test_chat_validation_and_error_handling(self) -> None:
        for bad_payload in (
            {},
            {"question": ""},
            {"question": "   \t\n  "},
            {"question": " a "},
            {"question": "x" * 3001},
            {"question": "Valid question", "session_id": "s" * 201},
        ):
            with self.subTest(bad_payload=bad_payload):
                resp = self.client.post("/api/chat", json=bad_payload)
                self.assertEqual(resp.status_code, 422)

        with patch.object(
            routes,
            "ask",
            return_value={
                "answer": "Handled null lists.",
                "source_used": "direct",
                "trace": None,
                "citations": None,
                "current_query": "",
            },
        ):
            null_lists_resp = self.client.post("/api/chat", json={"question": "Null list fields?"})
        self.assertEqual(null_lists_resp.status_code, 200)
        self.assertEqual(null_lists_resp.json()["trace"], [])
        self.assertEqual(null_lists_resp.json()["citations"], [])

        with patch.object(routes, "ask", side_effect=RuntimeError("LLM unavailable")):
            err_resp = self.client.post("/api/chat", json={"question": "How do I reset MFA?"})
        self.assertEqual(err_resp.status_code, 500)
        self.assertIn("LLM unavailable", err_resp.json()["detail"])
        self.assertEqual(len(self._query_audit_rows()), 1)

    def test_chat_stream_sse_ordering_worker_thread_and_persistence(self) -> None:
        handler_thread_id = threading.get_ident()
        worker_thread_ids: list[int] = []

        def fake_stream_ask(question: str, session_id: str = "", chat_history=None):
            worker_thread_ids.append(threading.get_ident())
            yield {
                "event": "step",
                "data": {
                    "node": "route_question",
                    "step": "01",
                    "label": "Route question",
                    "status": "done",
                    "trace_item": "Router -> KB",
                    "trace": ["Router -> KB"],
                },
            }
            yield {
                "event": "step",
                "data": {
                    "node": "retrieve_kb",
                    "step": "02",
                    "label": "Retrieve private KB",
                    "status": "done",
                    "trace_item": "Private KB retrieval -> 1 chunks",
                    "trace": ["Router -> KB", "Private KB retrieval -> 1 chunks"],
                },
            }
            yield {
                "event": "step",
                "data": {
                    "node": "generate_from_kb",
                    "step": "06",
                    "label": "Grounded answer",
                    "status": "done",
                    "trace_item": "Answer generation -> PRIVATE KB",
                    "trace": [
                        "Router -> KB",
                        "Private KB retrieval -> 1 chunks",
                        "Answer generation -> PRIVATE KB",
                    ],
                },
            }
            yield {
                "event": "final_state",
                "data": {
                    "question": question,
                    "current_query": "VPN reset portal",
                    "answer": "Reset your VPN token at https://id.company.local.",
                    "source_used": "private_kb",
                    "trace": [
                        "Router -> KB",
                        "Private KB retrieval -> 1 chunks",
                        "Answer generation -> PRIVATE KB",
                    ],
                    "citations": [
                        {
                            "title": "company_it_handbook.md",
                            "url": "",
                            "type": "private_kb",
                            "snippet": "Visit https://id.company.local to reset VPN.",
                        }
                    ],
                    "session_id": session_id,
                    "chat_history": list(chat_history or []),
                },
            }

        with patch.object(routes, "stream_ask", side_effect=fake_stream_ask):
            with self.client.stream("POST", "/api/chat/stream", json={"question": "  Reset VPN token  "}) as resp:
                self.assertEqual(resp.status_code, 200)
                self.assertIn("text/event-stream", resp.headers.get("content-type", ""))
                self.assertEqual(resp.headers.get("cache-control"), "no-cache")
                self.assertEqual(resp.headers.get("x-accel-buffering"), "no")
                events = _parse_sse_lines(resp.iter_lines())

        self.assertEqual([e["event"] for e in events], ["start", "step", "step", "step", "done"])
        sid = events[0]["data"]["session_id"]
        self.assertTrue(sid)
        self.assertEqual([e["data"]["step"] for e in events[1:4]], ["01", "02", "06"])

        done_data = events[-1]["data"]
        self.assertEqual(done_data["session_id"], sid)
        self.assertEqual(done_data["answer"], "Reset your VPN token at https://id.company.local.")
        self.assertEqual(done_data["source_used"], "private_kb")
        self.assertEqual(done_data["rewritten_query"], "VPN reset portal")
        self.assertEqual(done_data["citations"][0]["title"], "company_it_handbook.md")
        self.assertIsInstance(done_data["audit_id"], int)

        # Worker thread should differ from caller test thread (TestClient runs ASGI in its portal thread)
        self.assertEqual(len(worker_thread_ids), 1)
        self.assertNotEqual(worker_thread_ids[0], handler_thread_id)

        rows = self._query_audit_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], done_data["audit_id"])
        self.assertEqual(rows[0]["session_id"], sid)
        self.assertEqual(rows[0]["answer"], "Reset your VPN token at https://id.company.local.")
        self.assertEqual(
            session.get_history(sid),
            [
                {"role": "user", "content": "Reset VPN token"},
                {"role": "assistant", "content": "Reset your VPN token at https://id.company.local."},
            ],
        )

    def test_chat_stream_cross_endpoint_memory_and_session_reset(self) -> None:
        ask_histories: list[list[dict]] = []
        stream_histories: list[list[dict]] = []

        def fake_ask(question: str, session_id: str = "", chat_history=None):
            ask_histories.append(list(chat_history or []))
            return {
                "answer": f"Ask reply to: {question}",
                "source_used": "private_kb",
                "trace": ["Router -> KB"],
                "citations": [],
                "current_query": question,
            }

        def fake_stream_ask(question: str, session_id: str = "", chat_history=None):
            stream_histories.append(list(chat_history or []))
            yield {
                "event": "final_state",
                "data": {
                    "answer": f"Stream reply to: {question}",
                    "source_used": "private_kb",
                    "trace": ["Router -> KB"],
                    "citations": [],
                    "current_query": question,
                },
            }

        with (
            patch.object(routes, "ask", side_effect=fake_ask),
            patch.object(routes, "stream_ask", side_effect=fake_stream_ask),
        ):
            r1 = self.client.post("/api/chat", json={"question": "First question", "session_id": "shared-sess"})
            self.assertEqual(r1.status_code, 200)

            with self.client.stream(
                "POST",
                "/api/chat/stream",
                json={"question": "Follow up stream", "session_id": "shared-sess"},
            ) as r2:
                self.assertEqual(r2.status_code, 200)
                stream_events = _parse_sse_lines(r2.iter_lines())
            self.assertEqual(stream_events[-1]["event"], "done")

            r3 = self.client.post("/api/chat", json={"question": "Third turn", "session_id": "shared-sess"})
            self.assertEqual(r3.status_code, 200)

            reset_resp = self.client.post("/api/session/reset", json={"session_id": "  shared-sess  "})
            self.assertEqual(reset_resp.status_code, 200)
            self.assertEqual(reset_resp.json(), {"status": "reset", "session_id": "shared-sess"})

            r4 = self.client.post("/api/chat", json={"question": "Fresh turn", "session_id": "shared-sess"})
            self.assertEqual(r4.status_code, 200)

        self.assertEqual(ask_histories[0], [])
        self.assertEqual(
            stream_histories[0],
            [
                {"role": "user", "content": "First question"},
                {"role": "assistant", "content": "Ask reply to: First question"},
            ],
        )
        self.assertEqual(len(ask_histories[1]), 4)
        self.assertEqual(ask_histories[1][-1]["content"], "Stream reply to: Follow up stream")
        self.assertEqual(ask_histories[2], [])

        # Resetting non-existent session is idempotent, blank session_id returns 422
        self.assertEqual(
            self.client.post("/api/session/reset", json={"session_id": "never-existed"}).status_code,
            200,
        )
        self.assertEqual(
            self.client.post("/api/session/reset", json={"session_id": "   "}).status_code,
            422,
        )

    def test_chat_stream_error_missing_final_state_and_validation(self) -> None:
        # 422 before opening SSE stream
        bad_resp = self.client.post("/api/chat/stream", json={"question": "   "})
        self.assertEqual(bad_resp.status_code, 422)
        self.assertIn("application/json", bad_resp.headers.get("content-type", ""))

        # Mid-stream exception
        def failing_stream(question: str, session_id: str = "", chat_history=None):
            yield {
                "event": "step",
                "data": {
                    "node": "route_question",
                    "step": "01",
                    "label": "Route question",
                    "status": "done",
                    "trace_item": "Router -> KB",
                    "trace": ["Router -> KB"],
                },
            }
            raise RuntimeError("Tavily API timeout")

        with patch.object(routes, "stream_ask", side_effect=failing_stream):
            with self.client.stream(
                "POST",
                "/api/chat/stream",
                json={"question": "Why is VPN failing?", "session_id": "err-sess"},
            ) as resp:
                self.assertEqual(resp.status_code, 200)
                events = _parse_sse_lines(resp.iter_lines())

        self.assertEqual([e["event"] for e in events], ["start", "step", "error"])
        self.assertIn("Tavily API timeout", events[-1]["data"]["detail"])
        self.assertEqual(self._query_audit_rows(), [])
        self.assertEqual(session.get_history("err-sess"), [])

        # Missing final_state
        def no_final_stream(question: str, session_id: str = "", chat_history=None):
            yield {
                "event": "step",
                "data": {
                    "node": "route_question",
                    "step": "01",
                    "label": "Route question",
                    "status": "done",
                    "trace_item": "Router -> KB",
                    "trace": ["Router -> KB"],
                },
            }

        with patch.object(routes, "stream_ask", side_effect=no_final_stream):
            with self.client.stream(
                "POST",
                "/api/chat/stream",
                json={"question": "Missing final state?", "session_id": "nofinal-sess"},
            ) as resp:
                events = _parse_sse_lines(resp.iter_lines())

        self.assertEqual([e["event"] for e in events], ["start", "step", "error"])
        self.assertIn("final_state", events[-1]["data"]["detail"])
        self.assertEqual(self._query_audit_rows(), [])
        self.assertEqual(session.get_history("nofinal-sess"), [])

    def test_chat_stream_early_close_invokes_generator_close_without_audit(self) -> None:
        closed_flag = threading.Event()

        def slow_gen(question: str, session_id: str = "", chat_history=None):
            try:
                yield {
                    "event": "step",
                    "data": {
                        "node": "route_question",
                        "step": "01",
                        "label": "Route question",
                        "status": "done",
                        "trace_item": "Router -> KB",
                        "trace": ["Router -> KB"],
                    },
                }
                yield {
                    "event": "final_state",
                    "data": {
                        "answer": "Should not be reached",
                        "source_used": "private_kb",
                        "trace": [],
                        "citations": [],
                    },
                }
            finally:
                closed_flag.set()

        async def _consume_partially_and_close() -> list[str]:
            resp = await routes.chat_stream(
                routes.ChatRequest(question="Partial read test", session_id="abort-sess")
            )
            received: list[str] = []
            try:
                async for chunk in resp.body_iterator:
                    text = chunk.decode("utf-8") if isinstance(chunk, (bytes, bytearray)) else str(chunk)
                    received.append(text)
                    if "event: step" in text:
                        break
            finally:
                await resp.body_iterator.aclose()
            return received

        with patch.object(routes, "stream_ask", side_effect=slow_gen):
            chunks = asyncio.run(_consume_partially_and_close())

        self.assertEqual(len(chunks), 2)
        self.assertIn("event: start", chunks[0])
        self.assertIn("event: step", chunks[1])
        self.assertTrue(closed_flag.is_set())
        self.assertEqual(self._query_audit_rows(), [])
        self.assertEqual(session.get_history("abort-sess"), [])

    def test_chat_stream_handles_null_trace_and_citations_in_final_state(self) -> None:
        def null_fields_stream(question: str, session_id: str = "", chat_history=None):
            yield {
                "event": "final_state",
                "data": {
                    "answer": "Null list fields handled cleanly.",
                    "source_used": "direct",
                    "trace": None,
                    "citations": None,
                    "current_query": None,
                },
            }

        with patch.object(routes, "stream_ask", side_effect=null_fields_stream):
            with self.client.stream(
                "POST",
                "/api/chat/stream",
                json={"question": "Handle null final_state lists?", "session_id": "null-list-sess"},
            ) as resp:
                self.assertEqual(resp.status_code, 200)
                events = _parse_sse_lines(resp.iter_lines())

        self.assertEqual([e["event"] for e in events], ["start", "done"])
        done_data = events[-1]["data"]
        self.assertEqual(done_data["answer"], "Null list fields handled cleanly.")
        self.assertEqual(done_data["trace"], [])
        self.assertEqual(done_data["citations"], [])
        self.assertEqual(done_data["rewritten_query"], "Handle null final_state lists?")
        self.assertIsInstance(done_data["audit_id"], int)

    def test_audit_analytics_and_feedback_endpoints(self) -> None:
        empty_resp = self.client.get("/api/audit")
        self.assertEqual(empty_resp.status_code, 200)
        empty_data = empty_resp.json()
        self.assertEqual(empty_data["total_queries"], 0)
        self.assertEqual(empty_data["kb_deflection_rate"], 0.0)
        self.assertEqual(empty_data["knowledge_gaps"], [])
        self.assertEqual(empty_data["downvoted_answers"], [])
        self.assertEqual(empty_data["recent_logs"], [])
        self.assertEqual(empty_data["recent_tickets"], [])

        id1 = audit.write_audit("VPN setup?", "private_kb", ["t1"], session_id="s1", answer="Use AnyConnect.")
        id2 = audit.write_audit("Unknown legacy printer?", "insufficient_evidence", ["t2"], session_id="s1", answer="No info.")
        audit.write_audit("Unknown legacy printer?", "insufficient_evidence", ["t3"], session_id="s2", answer="No info.")

        # Feedback: 200 up/down, 404 missing, 422 invalid
        up_resp = self.client.post(f"/api/audit/{id1}/feedback", json={"feedback": "up"})
        self.assertEqual(up_resp.status_code, 200)
        self.assertEqual(up_resp.json(), {"audit_id": id1, "feedback": "up"})

        down_resp = self.client.post(f"/api/audit/{id2}/feedback", json={"feedback": "down"})
        self.assertEqual(down_resp.status_code, 200)
        self.assertEqual(down_resp.json(), {"audit_id": id2, "feedback": "down"})

        self.assertEqual(
            self.client.post("/api/audit/999999/feedback", json={"feedback": "up"}).status_code,
            404,
        )
        for missing_id in (0, -1, 2**63 - 1, -(2**63)):
            with self.subTest(missing_id=missing_id):
                self.assertEqual(
                    self.client.post(f"/api/audit/{missing_id}/feedback", json={"feedback": "up"}).status_code,
                    404,
                )
        for overflow_id in (2**63, 10**20, -(2**63) - 1):
            with self.subTest(overflow_id=overflow_id):
                self.assertEqual(
                    self.client.post(f"/api/audit/{overflow_id}/feedback", json={"feedback": "up"}).status_code,
                    422,
                )
        self.assertEqual(
            self.client.post(f"/api/audit/{id1}/feedback", json={"feedback": "meh"}).status_code,
            422,
        )

        # Populated analytics & limit bounds
        pop_resp = self.client.get("/api/audit")
        self.assertEqual(pop_resp.status_code, 200)
        pop_data = pop_resp.json()
        self.assertEqual(pop_data["total_queries"], 3)
        self.assertEqual(pop_data["kb_deflected_count"], 1)
        self.assertEqual(pop_data["kb_deflection_rate"], 33.3)
        self.assertEqual(pop_data["knowledge_gaps"][0]["question"], "Unknown legacy printer?")
        self.assertEqual(pop_data["knowledge_gaps"][0]["count"], 2)
        self.assertEqual(len(pop_data["downvoted_answers"]), 1)
        self.assertEqual(pop_data["downvoted_answers"][0]["id"], id2)
        self.assertEqual(len(pop_data["recent_logs"]), 3)

        limited_resp = self.client.get("/api/audit?limit=1")
        self.assertEqual(limited_resp.status_code, 200)
        self.assertEqual(len(limited_resp.json()["recent_logs"]), 1)

        self.assertEqual(self.client.get("/api/audit?limit=0").status_code, 422)
        self.assertEqual(self.client.get("/api/audit?limit=501").status_code, 422)

    def test_tickets_endpoint_end_to_end_validation_and_error_mapping(self) -> None:
        audit_id = audit.write_audit(
            "Company-wide Okta outage blocking all logins",
            "insufficient_evidence",
            ["Router -> KB", "Stopped -> insufficient"],
            session_id="sess-ticket",
            answer="Could not resolve.",
        )

        llm_json = json.dumps(
            {
                "priority": "P1",
                "assigned_team": "On-Call Engineer (P1 only)",
                "contact": "ignored@example.com",
                "title": "Company-wide Okta SSO outage",
                "summary": "All users are unable to authenticate via Okta SSO.",
                "recommended_actions": ["Page on-call engineer", "Check Okta status page"],
            }
        )
        fake_llm = MagicMock()
        fake_llm.invoke.return_value = SimpleNamespace(content=llm_json)

        with patch.object(tickets, "_get_llm", return_value=fake_llm):
            create_resp = self.client.post(
                "/api/tickets",
                json={
                    "question": "Company-wide Okta outage blocking all logins",
                    "answer": None,
                    "source_used": None,
                    "audit_id": audit_id,
                    "session_id": "  sess-ticket  ",
                    "user_notes": None,
                },
            )

        self.assertEqual(create_resp.status_code, 201)
        created = create_resp.json()
        self.assertEqual(created["priority"], "P1")
        self.assertEqual(created["sla_response"], "15 minutes")
        self.assertEqual(created["sla_resolution"], "4 hours")
        self.assertEqual(created["assigned_team"], "On-Call Engineer (P1 only)")
        self.assertEqual(created["contact"], "oncall@jaadu.com / Slack #incidents")
        self.assertEqual(created["audit_id"], audit_id)
        self.assertEqual(created["session_id"], "sess-ticket")
        self.assertEqual(created["status"], "open")

        analytics_resp = self.client.get("/api/audit")
        self.assertEqual(analytics_resp.status_code, 200)
        self.assertEqual(len(analytics_resp.json()["recent_tickets"]), 1)
        self.assertEqual(analytics_resp.json()["recent_tickets"][0]["id"], created["id"])

        # 422 on blank question and out-of-range audit_id without calling tickets._get_llm
        self.assertEqual(self.client.post("/api/tickets", json={"question": "   "}).status_code, 422)
        with patch.object(tickets, "_get_llm") as uncalled_llm:
            for bad_audit_id in (0, -1, 2**63, 10**20):
                with self.subTest(bad_audit_id=bad_audit_id):
                    bad_audit_resp = self.client.post(
                        "/api/tickets",
                        json={"question": "Printer broken", "audit_id": bad_audit_id},
                    )
                    self.assertEqual(bad_audit_resp.status_code, 422)
            uncalled_llm.assert_not_called()

        # 400 on ValueError from draft_and_create_ticket
        with patch.object(routes, "draft_and_create_ticket", side_effect=ValueError("Invalid ticket draft")):
            bad_draft = self.client.post("/api/tickets", json={"question": "Broken ticket"})
        self.assertEqual(bad_draft.status_code, 400)
        self.assertIn("Invalid ticket draft", bad_draft.json()["detail"])

        # 502 on OpenAIError and httpx.HTTPError
        req = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
        openai_err_llm = MagicMock()
        openai_err_llm.invoke.side_effect = openai.APIConnectionError(request=req)
        with patch.object(tickets, "_get_llm", return_value=openai_err_llm):
            resp_502_openai = self.client.post("/api/tickets", json={"question": "VPN issue"})
        self.assertEqual(resp_502_openai.status_code, 502)

        httpx_err_llm = MagicMock()
        httpx_err_llm.invoke.side_effect = httpx.ConnectError("upstream down", request=req)
        with patch.object(tickets, "_get_llm", return_value=httpx_err_llm):
            resp_502_httpx = self.client.post("/api/tickets", json={"question": "VPN issue"})
        self.assertEqual(resp_502_httpx.status_code, 502)

        # 500 on RuntimeError from ticket service (e.g., missing LLM key)
        with patch.object(tickets, "_get_llm", side_effect=RuntimeError("LLM configuration missing")):
            resp_500 = self.client.post("/api/tickets", json={"question": "VPN issue"})
        self.assertEqual(resp_500.status_code, 500)
        self.assertIn("LLM configuration missing", resp_500.json()["detail"])


if __name__ == "__main__":
    unittest.main()
