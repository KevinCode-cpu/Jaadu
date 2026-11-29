import argparse
import asyncio
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import httpx
import uvicorn
import websockets
from langchain_core.documents import Document

from app.core.config import get_settings
from app.rag.state import EvidenceGrade, RouteDecision

PROJECT_ROOT = Path(__file__).resolve().parents[2]
PROD_AUDIT_DB = PROJECT_ROOT / "data" / "audit.db"
EDGE_PATH = Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")
CHROME_PATH = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")

# Mutable in-process registry for documents uploaded via /api/ingest during E2E tests.
_INGESTED_DOCS: list[Document] = []


def snapshot_prod_db() -> tuple[int, int, int]:
    """Capture (size_bytes, mtime_ns, row_count) of production data/audit.db read-only."""
    if not PROD_AUDIT_DB.exists():
        return (0, 0, -1)
    st = PROD_AUDIT_DB.stat()
    con = sqlite3.connect(f"file:{PROD_AUDIT_DB.as_posix()}?immutable=1", uri=True)
    try:
        row_count = int(con.execute("SELECT COUNT(*) FROM query_audit").fetchone()[0])
    finally:
        con.close()
    return (st.st_size, st.st_mtime_ns, row_count)


def assert_prod_db_untouched(before: tuple[int, int, int]) -> None:
    after = snapshot_prod_db()
    if before != after:
        raise AssertionError(
            f"Production data/audit.db was modified during E2E test! before={before}, after={after}"
        )


def create_legacy_pre_migration_db(db_path: Path) -> None:
    """Create a pre-enhancement query_audit DB (no feedback/session_id/answer, no tickets)."""
    legacy_rows = [
        (
            "2026-09-03T15:01:12.273976+00:00",
            "How do I connect to the company VPN?",
            "private_kb",
            json.dumps(["Router -> KB", "Private KB retrieval -> 4 chunks", "KB evidence grade -> GOOD"]),
        ),
        (
            "2026-09-03T15:02:28.147711+00:00",
            "What is our password reset policy?",
            "private_kb",
            json.dumps(["Router -> KB", "KB evidence grade -> GOOD"]),
        ),
        (
            "2026-09-03T15:03:05.000000+00:00",
            "What is the latest Zoom security update?",
            "web_search",
            json.dumps(["Router -> KB", "KB evidence grade -> WEAK", "Web fallback -> Tavily search"]),
        ),
        (
            "2026-09-03T15:04:10.000000+00:00",
            "Hello!",
            "direct",
            json.dumps(["Router -> DIRECT"]),
        ),
        (
            "2026-09-03T15:05:20.000000+00:00",
            "What is our MFA policy?",
            "private_kb",
            json.dumps(["Router -> KB", "KB evidence grade -> GOOD"]),
        ),
        (
            "2026-09-03T15:06:30.000000+00:00",
            "Thanks!",
            "direct",
            json.dumps(["Router -> DIRECT"]),
        ),
    ]
    con = sqlite3.connect(str(db_path))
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
        con.executemany(
            "INSERT INTO query_audit(created_at, question, source_used, trace_json) VALUES (?, ?, ?, ?)",
            legacy_rows,
        )
        con.commit()
    finally:
        con.close()


class TempAuditDB:
    """Strict SQLite + upload_dir + session isolation for E2E tests."""

    def __init__(
        self,
        *,
        seed_from_prod: bool = False,
        legacy_pre_migration: bool = False,
        auto_init: bool = True,
    ) -> None:
        self.seed_from_prod = seed_from_prod
        self.legacy_pre_migration = legacy_pre_migration
        self.auto_init = auto_init
        self._tmpdir: tempfile.TemporaryDirectory[str] | None = None
        self.db_path: Path = Path()
        self.upload_dir: Path = Path()
        self._before_prod: tuple[int, int, int] = (0, 0, -1)
        self._prev_audit_env: str | None = None
        self._prev_upload_env: str | None = None
        self._stack = ExitStack()

    def __enter__(self) -> "TempAuditDB":
        self._before_prod = snapshot_prod_db()
        self._tmpdir = tempfile.TemporaryDirectory(prefix="jaadu_e2e_db_")
        base = Path(self._tmpdir.name)
        self.db_path = base / "audit.db"
        self.upload_dir = base / "uploads"
        self.upload_dir.mkdir(parents=True, exist_ok=True)

        if self.seed_from_prod and PROD_AUDIT_DB.exists():
            shutil.copy2(PROD_AUDIT_DB, self.db_path)
            wal = Path(f"{PROD_AUDIT_DB}-wal")
            if wal.exists() and wal.stat().st_size > 0:
                shutil.copy2(wal, Path(f"{self.db_path}-wal"))
        elif self.legacy_pre_migration:
            create_legacy_pre_migration_db(self.db_path)

        self._prev_audit_env = os.environ.get("AUDIT_DB_PATH")
        self._prev_upload_env = os.environ.get("UPLOAD_DIR")
        os.environ["AUDIT_DB_PATH"] = str(self.db_path)
        os.environ["UPLOAD_DIR"] = str(self.upload_dir)
        get_settings.cache_clear()

        from app.services import audit, session

        with session._lock:
            session._sessions.clear()
        _INGESTED_DOCS.clear()

        self._stack.enter_context(patch.object(audit.settings, "audit_db_path", str(self.db_path)))

        # Import app.main only AFTER AUDIT_DB_PATH and get_settings cache are isolated.
        import app.main  # noqa: F401
        from app.api import routes

        self._stack.enter_context(patch.object(routes.settings, "upload_dir", str(self.upload_dir)))
        self._stack.enter_context(patch.object(routes.settings, "audit_db_path", str(self.db_path)))

        if self.auto_init:
            audit.init_db()

        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        try:
            self._stack.close()
            _INGESTED_DOCS.clear()
            from app.services import session

            with session._lock:
                session._sessions.clear()

            if self._prev_audit_env is None:
                os.environ.pop("AUDIT_DB_PATH", None)
            else:
                os.environ["AUDIT_DB_PATH"] = self._prev_audit_env

            if self._prev_upload_env is None:
                os.environ.pop("UPLOAD_DIR", None)
            else:
                os.environ["UPLOAD_DIR"] = self._prev_upload_env

            get_settings.cache_clear()
        finally:
            if self._tmpdir is not None:
                self._tmpdir.cleanup()
            assert_prod_db_untouched(self._before_prod)


def get_app():
    """Return FastAPI app (must be called inside TempAuditDB so AUDIT_DB_PATH is already isolated)."""
    import app.main as main_mod

    return main_mod.app


def _extract_prompt_parts(prompt: str) -> tuple[str, str]:
    """Extract (question, history_block) from a workflow LLM prompt."""
    history = ""
    hist_match = re.search(r"Recent conversation history:\n(.*?)\nQuestion:", prompt, flags=re.DOTALL)
    if hist_match:
        history = hist_match.group(1).strip()
    q_match = re.search(r"Question:\s*(.+?)(?:\n|$)", prompt)
    if q_match:
        question = q_match.group(1).strip()
    else:
        resp_match = re.search(r"Respond briefly and naturally to:\s*(.+)", prompt, flags=re.DOTALL)
        question = resp_match.group(1).strip() if resp_match else prompt.strip()
    return question, history


def _is_insufficient_query(q_lower: str) -> bool:
    return any(
        kw in q_lower
        for kw in ("rig-z99", "zscaler x99", "unknown", "insufficient", "bios unlock", "obscure_proto")
    )


def _is_web_query(q_lower: str) -> bool:
    return any(kw in q_lower for kw in ("teams outage", "latest", "web fallback", "zoom security"))


def _is_direct_query(q_lower: str, history: str) -> bool:
    if re.match(r"^(hello|hi|hey|thanks|thank you)\b", q_lower):
        return True
    if "what was i just asking about" in q_lower and not history:
        return True
    return False


class _DeterministicStructuredRunnable:
    def __init__(self, schema: Any, delay: float) -> None:
        self.schema = schema
        self.delay = delay

    def invoke(self, prompt: str) -> Any:
        if self.delay > 0:
            time.sleep(self.delay)
        question, history = _extract_prompt_parts(prompt)
        q_lower = question.lower()
        h_lower = history.lower()

        if self.schema is RouteDecision:
            if _is_direct_query(q_lower, history):
                return RouteDecision(route="direct")
            return RouteDecision(route="kb")

        if self.schema is EvidenceGrade:
            if "Web evidence:" in prompt:
                if _is_insufficient_query(q_lower):
                    return EvidenceGrade(grade="weak")
                return EvidenceGrade(grade="good")

            # KB grading
            if _is_insufficient_query(q_lower) or _is_web_query(q_lower):
                return EvidenceGrade(grade="weak")
            if "General office hours are 9 AM to 7 PM IST." in prompt and not history:
                # Only weak if no ingested docs matched either
                if "Private company KB evidence:\nSource:" in prompt and len(prompt.splitlines()) < 10:
                    return EvidenceGrade(grade="weak")
            if "what was i just asking about" in q_lower and history:
                return EvidenceGrade(grade="good")
            if any(
                kw in q_lower or kw in h_lower
                for kw in (
                    "vpn",
                    "password",
                    "mfa",
                    "authenticator",
                    "figma",
                    "software",
                    "visio",
                    "laptop",
                    "shutdown",
                    "email",
                    "outlook",
                    "three attempts",
                    "verify my identity",
                    "details",
                    "4 years",
                )
            ):
                return EvidenceGrade(grade="good")
            # Check if custom ingested doc content was retrieved
            if _INGESTED_DOCS and any(
                d.page_content[:25] in prompt for d in _INGESTED_DOCS if d.page_content
            ):
                return EvidenceGrade(grade="good")
            return EvidenceGrade(grade="weak")

        raise ValueError(f"Unsupported structured schema: {self.schema}")


class DeterministicWorkflowLLM:
    def __init__(self, delay: float = 0.0) -> None:
        self.delay = delay

    def with_structured_output(self, schema: Any, method: str = "json_mode") -> _DeterministicStructuredRunnable:
        return _DeterministicStructuredRunnable(schema, self.delay)

    def invoke(self, prompt: str) -> SimpleNamespace:
        if self.delay > 0:
            time.sleep(self.delay)
        question, history = _extract_prompt_parts(prompt)
        q_lower = question.lower()
        h_lower = history.lower()

        if "Rewrite this IT support question" in prompt:
            if "three attempts" in q_lower and "vpn" in h_lower:
                return SimpleNamespace(content="Jaadu Secure VPN fails after three attempts escalation")
            if ("details" in q_lower or "verify" in q_lower) and "mfa" in h_lower:
                return SimpleNamespace(content="lost MFA device employee ID manager name verification")
            return SimpleNamespace(content=f"{question} IT support documentation")

        if "Private KB:" in prompt:
            if _INGESTED_DOCS:
                for doc in _INGESTED_DOCS:
                    if doc.page_content and doc.page_content in prompt:
                        return SimpleNamespace(
                            content=f"From the company's private knowledge base: {doc.page_content}"
                        )

            if "what was i just asking about" in q_lower and history:
                if "mfa" in h_lower:
                    return SimpleNamespace(
                        content="From the company's private knowledge base: You were asking about your lost MFA device and identity verification (employee ID and manager's name)."
                    )
                return SimpleNamespace(
                    content=f"From the company's private knowledge base: Earlier in this session you asked about: {history.splitlines()[0]}"
                )

            if ("three attempts" in q_lower or "fails" in q_lower) and ("vpn" in h_lower or "vpn" in q_lower):
                return SimpleNamespace(
                    content=(
                        "From the company's private knowledge base: If Jaadu Secure VPN still fails after three attempts, "
                        "do not disable your firewall or antivirus; raise a ticket at helpdesk.jaadu.internal with a screenshot of the error."
                    )
                )

            if "vpn" in q_lower:
                return SimpleNamespace(
                    content=(
                        "From the company's private knowledge base: Install Jaadu Secure VPN from portal.jaadu.internal, "
                        "sign in with your company email and password, complete MFA, and choose the nearest corporate gateway. "
                        "If it fails after three attempts, raise a ticket at helpdesk.jaadu.internal."
                    )
                )

            if "password" in q_lower:
                return SimpleNamespace(
                    content=(
                        "From the company's private knowledge base: Passwords must be at least 14 characters and expire every 90 days. "
                        "Reset self-service via identity.jaadu.internal ('Forgot Password'); 5 failed attempts trigger a 15-minute lockout."
                    )
                )

            if "mfa" in q_lower or "authenticator" in q_lower or "lost my phone" in q_lower or (
                ("verify" in q_lower or "details" in q_lower) and "mfa" in h_lower
            ):
                return SimpleNamespace(
                    content=(
                        "From the company's private knowledge base: For a lost MFA device, contact the IT Service Desk at "
                        "helpdesk.jaadu.internal or +91-XXXX-XXXXXX and provide your employee ID and manager's name so IT can "
                        "temporarily disable MFA while you re-enrol at identity.jaadu.internal/mfa."
                    )
                )

            if "figma" in q_lower or "software" in q_lower or "visio" in q_lower:
                return SimpleNamespace(
                    content=(
                        "From the company's private knowledge base: For software not listed in portal.jaadu.internal, "
                        "submit a ticket with manager approval for IT Security compliance review (5 business days SLA)."
                    )
                )

            if "email" in q_lower or "outlook" in q_lower:
                return SimpleNamespace(
                    content=(
                        "From the company's private knowledge base: For multi-user email outages, check status.microsoft.com "
                        "and #it-alerts and escalate immediately as P1 or P2. Do not ask affected users to reinstall Outlook."
                    )
                )

            if "laptop" in q_lower or "shutdown" in q_lower or "4 years" in q_lower or "4 years" in h_lower:
                return SimpleNamespace(
                    content=(
                        "From the company's private knowledge base: Repeated unexpected laptop shutdowns or devices older than 4 years "
                        "should be escalated to IT Infrastructure (infra@jaadu.com). Never disable the endpoint security agent."
                    )
                )

            return SimpleNamespace(content="From the company's private knowledge base: Follow IT handbook guidelines.")

        if "Web evidence:" in prompt:
            return SimpleNamespace(
                content=(
                    "Based on external web sources (please validate with the IT team before making changes): "
                    "Check status.microsoft.com/servicehealth for active Microsoft Teams incidents and review #it-alerts."
                )
            )

        # Direct answer
        if "what was i just asking about" in q_lower:
            if history:
                return SimpleNamespace(content=f"Earlier you asked: {history}")
            return SimpleNamespace(
                content="I have no prior conversation history in this fresh session. How can I help you today?"
            )
        return SimpleNamespace(content="Hello! I am Jaadu, your IT Support Assistant. How can I help today?")


class DeterministicRetriever:
    def __init__(self, delay: float = 0.0) -> None:
        self.delay = delay

    def invoke(self, query: str) -> list[Document]:
        if self.delay > 0:
            time.sleep(self.delay)
        q_lower = (query or "").lower()

        # Check ingested docs first
        if _INGESTED_DOCS:
            q_tokens = {tok for tok in re.findall(r"[a-z0-9]{4,}", q_lower)}
            matched = [
                doc
                for doc in _INGESTED_DOCS
                if q_tokens & set(re.findall(r"[a-z0-9]{4,}", doc.page_content.lower()))
            ]
            if matched:
                return matched

        if _is_insufficient_query(q_lower) or _is_web_query(q_lower):
            return [
                Document(
                    page_content="General office hours are 9 AM to 7 PM IST.",
                    metadata={"source": r"C:\Users\satya\Desktop\Jaadu\data\sample_kb\company_it_handbook.md"},
                )
            ]

        if "vpn" in q_lower or "three attempts" in q_lower:
            return [
                Document(
                    page_content=(
                        "Install Jaadu Secure VPN from portal.jaadu.internal. Sign in with company email, password, and MFA, "
                        "then select the nearest corporate gateway. If it fails after three attempts, raise a ticket at helpdesk.jaadu.internal."
                    ),
                    metadata={"source": r"C:\Users\satya\Desktop\Jaadu\data\sample_kb\company_it_handbook.md"},
                ),
                Document(
                    page_content="Do not disable firewall/antivirus or run VPN as Admin unless Tier 2 instructs.",
                    metadata={"source": r"data\sample_kb\service_desk_runbook.md"},
                ),
            ]

        if "password" in q_lower:
            return [
                Document(
                    page_content=(
                        "Passwords require minimum 14 characters, expire every 90 days, and 5 failed attempts cause a 15-minute lockout. "
                        "Reset via identity.jaadu.internal."
                    ),
                    metadata={"source": r"C:\Users\satya\Desktop\Jaadu\data\sample_kb\company_it_handbook.md"},
                )
            ]

        if any(kw in q_lower for kw in ("mfa", "authenticator", "lost my phone", "verify", "details")):
            return [
                Document(
                    page_content=(
                        "If you lose your MFA device, contact helpdesk.jaadu.internal or +91-XXXX-XXXXXX and provide your "
                        "employee ID and manager's name. IT will temporarily disable MFA while you re-enrol at identity.jaadu.internal/mfa."
                    ),
                    metadata={"source": r"C:\Users\satya\Desktop\Jaadu\data\sample_kb\company_it_handbook.md"},
                ),
                Document(
                    page_content="Verify employee ID and manager's name with HR before temporary MFA disablement.",
                    metadata={"source": r"C:\Users\satya\Desktop\Jaadu\data\sample_kb\service_desk_runbook.md"},
                ),
            ]

        if any(kw in q_lower for kw in ("figma", "software", "visio")):
            return [
                Document(
                    page_content=(
                        "Software not in portal.jaadu.internal requires manager approval and a ticket assigned to IT Security "
                        "for compliance review (5 business days SLA)."
                    ),
                    metadata={"source": r"C:\Users\satya\Desktop\Jaadu\data\sample_kb\service_desk_runbook.md"},
                )
            ]

        if any(kw in q_lower for kw in ("email", "outlook")):
            return [
                Document(
                    page_content=(
                        "Email troubleshooting: check status.microsoft.com and #it-alerts. If multiple users are affected, "
                        "escalate immediately as P1 or P2. Do not tell users to reinstall."
                    ),
                    metadata={"source": r"C:\Users\satya\Desktop\Jaadu\data\sample_kb\service_desk_runbook.md"},
                )
            ]

        if any(kw in q_lower for kw in ("laptop", "shutdown", "4 years")):
            return [
                Document(
                    page_content=(
                        "Escalate laptop issues if diagnostics report disk/RAM failure, repeated unexpected shutdowns, "
                        "or device >4 years old. Never disable endpoint security agent."
                    ),
                    metadata={"source": r"C:\Users\satya\Desktop\Jaadu\data\sample_kb\service_desk_runbook.md"},
                )
            ]

        return [
            Document(
                page_content="General office hours are 9 AM to 7 PM IST.",
                metadata={"source": r"C:\Users\satya\Desktop\Jaadu\data\sample_kb\company_it_handbook.md"},
            )
        ]


class DeterministicWebSearch:
    def __init__(self, delay: float = 0.0) -> None:
        self.delay = delay

    def invoke(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self.delay > 0:
            time.sleep(self.delay)
        q_lower = str(payload.get("query") or "").lower()
        if _is_insufficient_query(q_lower):
            return {
                "answer": "",
                "results": [
                    {
                        "title": "Unrelated Forum Post",
                        "url": "https://forum.example.com/misc",
                        "content": "No official documentation found for this prototype.",
                    }
                ],
            }
        return {
            "answer": "Review Microsoft 365 Service Health for active Teams advisories.",
            "results": [
                {
                    "title": "Microsoft 365 Service Health",
                    "url": "https://status.microsoft.com/servicehealth",
                    "content": "Check active Microsoft Teams advisories and incident updates in the M365 admin center.",
                },
                {
                    "title": "Teams Troubleshooting Guide",
                    "url": "https://learn.microsoft.com/microsoftteams/troubleshoot",
                    "content": "Verify connectivity and #it-alerts before reinstalling the desktop client.",
                },
            ],
        }


class DeterministicTicketLLM:
    @staticmethod
    def _extract_request_block(prompt: str) -> str:
        match = re.search(r"(User Question:.*?)(?:\n\s*Return ONLY|\Z)", prompt, flags=re.DOTALL)
        return match.group(1) if match else prompt

    @staticmethod
    def _extract_user_question(request_block: str) -> str:
        match = re.search(
            r"User Question:\s*(.+?)(?:\nAssistant Answer:|\n|$)",
            request_block,
            flags=re.DOTALL,
        )
        return match.group(1).strip() if match else ""

    def invoke(self, prompt: str) -> SimpleNamespace:
        request_block = self._extract_request_block(prompt)
        p_lower = request_block.lower()
        user_q = self._extract_user_question(request_block)
        q_suffix = f" ({user_q[:140]})" if user_q else ""
        if any(kw in p_lower for kw in ("company-wide", "all 3,000", "global outage", "p1 critical")):
            payload = {
                "priority": "P1",
                "assigned_team": "On-Call Engineer (P1 only)",
                "contact": "oncall@jaadu.com / Slack #incidents",
                "title": "P1 Critical Company-Wide Outage",
                "summary": f"Company-wide service outage impacting all employees; immediate on-call escalation required.{q_suffix}",
                "recommended_actions": ["Page on-call via #incidents", "Email oncall@jaadu.com"],
            }
        elif any(
            kw in p_lower
            for kw in (
                "entire finance",
                "whole team",
                "department",
                "no one can send or receive",
                "multiple users",
                "email outage",
            )
        ):
            team = "Microsoft 365 Admin" if ("email" in p_lower or "outlook" in p_lower or "m365" in p_lower) else "IT Infrastructure (Tier 2)"
            payload = {
                "priority": "P2",
                "assigned_team": team,
                "contact": "m365admin@jaadu.com" if team == "Microsoft 365 Admin" else "infra@jaadu.com",
                "title": "Department Service Outage (P2 High)",
                "summary": f"Multiple users or an entire department blocked with no workaround.{q_suffix}",
                "recommended_actions": ["Check status.microsoft.com", "Check #it-alerts"],
            }
        elif any(
            kw in p_lower
            for kw in ("figma", "visio", "not in the software portal", "not in the portal", "non-urgent", "standard request")
        ):
            is_unapproved = any(kw in p_lower for kw in ("figma", "not in the software portal", "not in the portal", "unapproved"))
            team = "IT Security" if is_unapproved else "IT Service Desk (Tier 1)"
            payload = {
                "priority": "P4",
                "assigned_team": team,
                "contact": "security@jaadu.com" if team == "IT Security" else "helpdesk@jaadu.com",
                "title": "Software Installation / Standard Request",
                "summary": f"Software installation or standard low-priority request pending review.{q_suffix}",
                "recommended_actions": ["Verify manager approval", "Complete compliance review"],
            }
        elif any(kw in p_lower for kw in ("vpn", "laptop", "shutdown", "4 years", "hardware")):
            payload = {
                "priority": "P3",
                "assigned_team": "IT Infrastructure (Tier 2)",
                "contact": "infra@jaadu.com",
                "title": "Infrastructure / Device Escalation",
                "summary": f"Individual user experiencing VPN or laptop hardware issue requiring Tier 2 escalation.{q_suffix}",
                "recommended_actions": ["Collect diagnostics/logs", "Route to Tier 2 Infrastructure"],
            }
        else:
            payload = {
                "priority": "P3",
                "assigned_team": "IT Service Desk (Tier 1)",
                "contact": "helpdesk@jaadu.com",
                "title": "IT Service Desk Escalation",
                "summary": f"User issue escalated for Tier 1 triage and follow-up.{q_suffix}",
                "recommended_actions": ["Review user question", "Follow up via helpdesk@jaadu.com"],
            }
        return SimpleNamespace(content=json.dumps(payload))


def _fake_add_documents(chunks: list[Document]) -> list[str]:
    _INGESTED_DOCS.extend(chunks)
    return [f"e2e-doc-{idx}" for idx in range(len(chunks))]


def install_deterministic_shims(stack: ExitStack | None = None) -> ExitStack | None:
    """
    Patch ONLY external API boundaries when JAADU_E2E_LIVE != '1':
      - app.rag.workflow.llm
      - app.rag.workflow.get_retriever
      - app.rag.workflow.web_search_tool
      - app.services.tickets._get_llm
      - app.api.routes.add_documents
    """
    if os.environ.get("JAADU_E2E_LIVE") == "1":
        return stack

    delay = float(os.environ.get("JAADU_E2E_STEP_DELAY", "0") or 0)
    owned_stack = stack is None
    active_stack = stack or ExitStack()

    from app.api import routes
    from app.rag import workflow
    from app.services import tickets

    fake_llm = DeterministicWorkflowLLM(delay=delay)
    fake_retriever = DeterministicRetriever(delay=delay)
    fake_web = DeterministicWebSearch(delay=delay)
    fake_ticket_llm = DeterministicTicketLLM()

    active_stack.enter_context(patch.object(workflow, "llm", return_value=fake_llm))
    active_stack.enter_context(patch.object(workflow, "get_retriever", return_value=fake_retriever))
    active_stack.enter_context(patch.object(workflow, "web_search_tool", return_value=fake_web))
    active_stack.enter_context(patch.object(tickets, "_get_llm", return_value=fake_ticket_llm))
    active_stack.enter_context(patch.object(routes, "add_documents", side_effect=_fake_add_documents))
    return active_stack if owned_stack else None


def parse_sse_lines(lines: list[str] | Any) -> list[dict[str, Any]]:
    """Parse SSE text lines into [{'event': str, 'data': dict|str}, ...]."""
    events: list[dict[str, Any]] = []
    cur_event = "message"
    cur_data: list[str] = []

    def _flush() -> None:
        nonlocal cur_event, cur_data
        if not cur_data:
            return
        raw = "\n".join(cur_data)
        try:
            parsed: Any = json.loads(raw)
        except json.JSONDecodeError:
            parsed = raw
        events.append({"event": cur_event, "data": parsed})
        cur_event = "message"
        cur_data = []

    for raw_line in lines:
        line = raw_line.decode("utf-8") if isinstance(raw_line, (bytes, bytearray)) else str(raw_line)
        line = line.rstrip("\r\n")
        if line == "":
            _flush()
            continue
        if line.startswith(":"):
            continue
        if line.startswith("event:"):
            cur_event = line[len("event:") :].strip()
        elif line.startswith("data:"):
            cur_data.append(line[len("data:") :].lstrip())

    _flush()
    return events


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _kill_pid_tree(pid: int) -> None:
    if sys.platform == "win32":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    else:
        try:
            os.kill(pid, 9)
        except OSError:
            pass


class UvicornShimServer:
    """Real subprocess uvicorn server over loopback TCP with isolated DB and offline shims."""

    def __init__(self, db_path: Path, upload_dir: Path | None = None, step_delay: float = 0.08) -> None:
        self.db_path = Path(db_path)
        self.upload_dir = Path(upload_dir) if upload_dir else (self.db_path.parent / "uploads")
        self.upload_dir.mkdir(parents=True, exist_ok=True)
        self.step_delay = step_delay
        self.port = find_free_port()
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._proc: subprocess.Popen[bytes] | None = None
        self._log_file = None
        self._log_path = self.db_path.parent / f"uvicorn_{self.port}.log"

    def start(self, timeout: float = 15.0) -> "UvicornShimServer":
        env = os.environ.copy()
        env["AUDIT_DB_PATH"] = str(self.db_path)
        env["UPLOAD_DIR"] = str(self.upload_dir)
        env["JAADU_E2E_STEP_DELAY"] = str(self.step_delay)
        env["PYTHONUNBUFFERED"] = "1"

        self._log_file = open(self._log_path, "wb")
        try:
            self._proc = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "tests.e2e.helpers",
                    "--serve",
                    "--port",
                    str(self.port),
                ],
                cwd=str(PROJECT_ROOT),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=self._log_file,
                stderr=subprocess.STDOUT,
                close_fds=True,
            )

            deadline = time.monotonic() + timeout
            last_err: Exception | None = None
            while time.monotonic() < deadline:
                if self._proc.poll() is not None:
                    log_text = self.read_logs()
                    rc = self._proc.returncode
                    self.stop()
                    raise RuntimeError(
                        f"UvicornShimServer exited early with code {rc}:\n{log_text}"
                    )
                try:
                    resp = httpx.get(f"{self.base_url}/api/health", timeout=1.5)
                    if resp.status_code == 200:
                        return self
                except Exception as exc:
                    last_err = exc
                time.sleep(0.15)

            log_text = self.read_logs()
            self.stop()
            raise TimeoutError(f"UvicornShimServer did not become healthy ({last_err}). Logs:\n{log_text}")
        except Exception:
            self.stop()
            raise

    def read_logs(self) -> str:
        if self._log_file:
            try:
                self._log_file.flush()
            except Exception:
                pass
        if self._log_path.exists():
            return self._log_path.read_text(encoding="utf-8", errors="replace")
        return ""

    def stop(self) -> None:
        if self._proc is not None:
            _kill_pid_tree(self._proc.pid)
            try:
                self._proc.wait(timeout=5)
            except Exception:
                pass
            self._proc = None
        if self._log_file is not None:
            try:
                self._log_file.close()
            except Exception:
                pass
            self._log_file = None

    def __enter__(self) -> "UvicornShimServer":
        return self.start()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.stop()


def _find_browser_binary() -> Path:
    if EDGE_PATH.exists():
        return EDGE_PATH
    if CHROME_PATH.exists():
        return CHROME_PATH
    raise FileNotFoundError("Neither msedge.exe nor chrome.exe was found on this host.")


class CDPBrowser:
    """Headless Microsoft Edge / Chrome driver over Chrome DevTools Protocol (WebSocket)."""

    def __init__(self) -> None:
        self.binary = _find_browser_binary()
        self._profile_dir = tempfile.TemporaryDirectory(prefix="jaadu_e2e_cdp_")
        self._proc: subprocess.Popen[bytes] | None = None
        self._loop = asyncio.new_event_loop()
        self._ws = None
        self._cmd_id = 0
        self.console_errors: list[str] = []
        self.page_exceptions: list[str] = []
        self.http_5xx_responses: list[dict[str, Any]] = []

    def start(self, timeout: float = 15.0) -> "CDPBrowser":
        args = [
            str(self.binary),
            "--headless=new",
            "--no-sandbox",
            "--disable-gpu",
            "--no-first-run",
            "--no-default-browser-check",
            "--remote-debugging-port=0",
            f"--user-data-dir={self._profile_dir.name}",
            "about:blank",
        ]
        try:
            self._proc = subprocess.Popen(
                args,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
            )

            port_file = Path(self._profile_dir.name) / "DevToolsActivePort"
            deadline = time.monotonic() + timeout
            debug_port: int | None = None
            while time.monotonic() < deadline:
                if port_file.exists():
                    lines = port_file.read_text(encoding="utf-8", errors="replace").splitlines()
                    if lines and lines[0].strip().isdigit():
                        debug_port = int(lines[0].strip())
                        break
                time.sleep(0.1)

            if debug_port is None:
                raise TimeoutError("Timed out waiting for headless browser DevToolsActivePort.")

            ws_url: str | None = None
            while time.monotonic() < deadline:
                try:
                    targets = httpx.get(f"http://127.0.0.1:{debug_port}/json/list", timeout=2.0).json()
                    for t in targets:
                        if t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
                            ws_url = t["webSocketDebuggerUrl"]
                            break
                    if ws_url:
                        break
                except Exception:
                    pass
                time.sleep(0.1)

            if not ws_url:
                raise TimeoutError("Timed out waiting for CDP page target WebSocket URL.")

            self._loop.run_until_complete(self._connect_and_enable(ws_url))
            return self
        except Exception:
            self.close()
            raise

    async def _connect_and_enable(self, ws_url: str) -> None:
        self._ws = await websockets.connect(ws_url, max_size=10 * 1024 * 1024)
        for domain in ("Page", "Runtime", "Log", "Network"):
            await self._send_async(f"{domain}.enable", {})

    def _record_event(self, msg: dict[str, Any]) -> None:
        method = msg.get("method")
        params = msg.get("params") or {}
        if method == "Runtime.consoleAPICalled" and params.get("type") == "error":
            args = [
                a.get("value", a.get("description", ""))
                for a in (params.get("args") or [])
                if isinstance(a, dict)
            ]
            self.console_errors.append(" ".join(str(x) for x in args))
        elif method == "Runtime.exceptionThrown":
            details = params.get("exceptionDetails") or {}
            exc_obj = details.get("exception") or {}
            self.page_exceptions.append(
                str(exc_obj.get("description") or details.get("text") or "Uncaught JS exception")
            )
        elif method == "Network.responseReceived":
            resp = params.get("response") or {}
            status = int(resp.get("status") or 0)
            if status >= 500:
                self.http_5xx_responses.append({"url": resp.get("url", ""), "status": status})

    async def _send_async(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        assert self._ws is not None
        self._cmd_id += 1
        cid = self._cmd_id
        await self._ws.send(json.dumps({"id": cid, "method": method, "params": params}))
        while True:
            raw = await asyncio.wait_for(self._ws.recv(), timeout=15.0)
            msg = json.loads(raw)
            if msg.get("id") == cid:
                if "error" in msg:
                    raise RuntimeError(f"CDP error for {method}: {msg['error']}")
                return msg.get("result") or {}
            self._record_event(msg)

    async def _drain_events_async(self, duration: float = 0.05) -> None:
        assert self._ws is not None
        end = time.monotonic() + duration
        while time.monotonic() < end:
            remaining = max(0.01, end - time.monotonic())
            try:
                raw = await asyncio.wait_for(self._ws.recv(), timeout=remaining)
                self._record_event(json.loads(raw))
            except asyncio.TimeoutError:
                break

    def cdp(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        return self._loop.run_until_complete(self._send_async(method, params or {}))

    def drain_events(self, duration: float = 0.05) -> None:
        self._loop.run_until_complete(self._drain_events_async(duration))

    def navigate(self, url: str, timeout: float = 15.0) -> None:
        self.cdp("Page.navigate", {"url": url})
        self.wait_for("document.readyState === 'complete'", timeout=timeout)

    def eval_js(self, expr: str) -> Any:
        stripped = expr.strip()
        is_iife = stripped.startswith(("(()", "( ()", "(function", "( function", "(async"))
        wrapped = expr if (is_iife or "return " not in expr) else f"(() => {{ {expr} }})()"
        res = self.cdp(
            "Runtime.evaluate",
            {
                "expression": wrapped,
                "returnByValue": True,
                "awaitPromise": True,
            },
        )
        if "exceptionDetails" in res:
            raise RuntimeError(f"JS evaluation exception: {res['exceptionDetails']}")
        return (res.get("result") or {}).get("value")

    def wait_for(self, js_predicate: str, timeout: float = 15.0, poll: float = 0.04) -> Any:
        deadline = time.monotonic() + timeout
        last_val = None
        while time.monotonic() < deadline:
            last_val = self.eval_js(js_predicate)
            if last_val:
                return last_val
            self.drain_events(poll)
        raise TimeoutError(f"Timed out waiting for JS predicate ({timeout}s): {js_predicate} (last={last_val})")

    def click(self, selector: str) -> None:
        ok = self.eval_js(
            f"""
            const el = document.querySelector({json.dumps(selector)});
            if (!el) return false;
            el.click();
            return true;
            """
        )
        if not ok:
            raise AssertionError(f"Element not found to click: {selector}")

    def submit_chat(self, text: str) -> None:
        ok = self.eval_js(
            f"""
            const q = document.getElementById('question');
            const form = document.getElementById('chatForm');
            if (!q || !form) return false;
            q.value = {json.dumps(text)};
            q.dispatchEvent(new Event('input', {{ bubbles: true }}));
            form.requestSubmit ? form.requestSubmit() : form.dispatchEvent(new Event('submit', {{ bubbles: true, cancelable: true }}));
            return true;
            """
        )
        if not ok:
            raise AssertionError("Chat form (#question / #chatForm) not found")

    def assert_no_errors(self) -> None:
        self.drain_events(0.1)
        if self.console_errors or self.page_exceptions or self.http_5xx_responses:
            raise AssertionError(
                f"Browser/server errors detected: console_errors={self.console_errors}, "
                f"page_exceptions={self.page_exceptions}, http_5xx={self.http_5xx_responses}"
            )

    def close(self) -> None:
        try:
            if self._ws is not None:
                try:
                    self._loop.run_until_complete(self._ws.close())
                except Exception:
                    pass
                self._ws = None
        finally:
            try:
                if not self._loop.is_closed():
                    self._loop.close()
            except Exception:
                pass
            if self._proc is not None:
                _kill_pid_tree(self._proc.pid)
                try:
                    self._proc.wait(timeout=5)
                except Exception:
                    pass
                self._proc = None
            for _ in range(5):
                try:
                    self._profile_dir.cleanup()
                    break
                except Exception:
                    time.sleep(0.15)

    def __enter__(self) -> "CDPBrowser":
        return self.start()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


def _serve_main(port: int) -> None:
    # Ensure AUDIT_DB_PATH & UPLOAD_DIR from parent env take precedence before importing app.main.
    get_settings.cache_clear()
    import app.main as main_mod
    from app.api import routes

    if os.environ.get("UPLOAD_DIR"):
        routes.settings.upload_dir = os.environ["UPLOAD_DIR"]
    if os.environ.get("AUDIT_DB_PATH"):
        routes.settings.audit_db_path = os.environ["AUDIT_DB_PATH"]

    stack = install_deterministic_shims()
    try:
        uvicorn.run(main_mod.app, host="127.0.0.1", port=port, log_level="warning")
    finally:
        if stack is not None:
            stack.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Jaadu E2E helpers & shimmed uvicorn server.")
    parser.add_argument("--serve", action="store_true", help="Run shimmed uvicorn server")
    parser.add_argument("--port", type=int, default=0, help="TCP port to bind")
    args = parser.parse_args()
    if args.serve:
        if not args.port:
            raise SystemExit("--port is required with --serve")
        _serve_main(args.port)
