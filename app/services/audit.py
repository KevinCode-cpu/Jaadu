import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from app.core.config import get_settings

settings = get_settings()

_TICKET_COLUMNS = (
    "id, created_at, audit_id, session_id, priority, sla_response, "
    "sla_resolution, assigned_team, contact, title, summary, "
    "user_question, assistant_answer, status"
)


def _connect() -> sqlite3.Connection:
    db_path = settings.audit_db_path
    if db_path != ":memory:":
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db_path, timeout=10.0)
    con.row_factory = sqlite3.Row
    return con


def _clamp_limit(limit: int) -> int:
    return max(1, min(int(limit), 500))


def _parse_trace(raw_trace: Any) -> list[str]:
    if not raw_trace:
        return []
    try:
        parsed = json.loads(raw_trace)
    except (json.JSONDecodeError, TypeError):
        return []
    if parsed is None:
        return []
    if isinstance(parsed, list):
        return [str(item) for item in parsed]
    return [str(parsed)]


def init_db() -> None:
    con = _connect()
    try:
        con.execute("PRAGMA journal_mode=WAL;")
        con.execute(
            """CREATE TABLE IF NOT EXISTS query_audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                question TEXT NOT NULL,
                source_used TEXT NOT NULL,
                trace_json TEXT NOT NULL
            )"""
        )

        existing_cols = {
            row["name"] for row in con.execute("PRAGMA table_info(query_audit)").fetchall()
        }
        if "feedback" not in existing_cols:
            con.execute("ALTER TABLE query_audit ADD COLUMN feedback TEXT")
        if "session_id" not in existing_cols:
            con.execute("ALTER TABLE query_audit ADD COLUMN session_id TEXT DEFAULT ''")
        if "answer" not in existing_cols:
            con.execute("ALTER TABLE query_audit ADD COLUMN answer TEXT DEFAULT ''")

        con.execute(
            """CREATE TABLE IF NOT EXISTS tickets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                audit_id INTEGER,
                session_id TEXT,
                priority TEXT NOT NULL,
                sla_response TEXT NOT NULL,
                sla_resolution TEXT NOT NULL,
                assigned_team TEXT NOT NULL,
                contact TEXT NOT NULL,
                title TEXT NOT NULL,
                summary TEXT NOT NULL,
                user_question TEXT NOT NULL,
                assistant_answer TEXT,
                status TEXT NOT NULL DEFAULT 'open'
            )"""
        )

        con.execute(
            "CREATE INDEX IF NOT EXISTS idx_query_audit_source_used ON query_audit(source_used)"
        )
        con.execute(
            "CREATE INDEX IF NOT EXISTS idx_query_audit_feedback ON query_audit(feedback)"
        )
        con.execute(
            "CREATE INDEX IF NOT EXISTS idx_tickets_created_at ON tickets(created_at)"
        )
        con.commit()
    finally:
        con.close()


def write_audit(
    question: str,
    source_used: str,
    trace: list[str],
    session_id: str = "",
    answer: str = "",
) -> int:
    trace_json = json.dumps(list(trace) if trace is not None else [])
    con = _connect()
    try:
        cur = con.execute(
            """INSERT INTO query_audit(
                created_at, question, source_used, trace_json, session_id, answer
            ) VALUES (?, ?, ?, ?, ?, ?)""",
            (
                datetime.now(timezone.utc).isoformat(),
                question,
                source_used,
                trace_json,
                session_id or "",
                answer or "",
            ),
        )
        con.commit()
        return int(cur.lastrowid)
    finally:
        con.close()


def update_feedback(audit_id: int, feedback: Literal["up", "down"]) -> bool:
    if feedback not in ("up", "down"):
        raise ValueError("feedback must be 'up' or 'down'")
    con = _connect()
    try:
        cur = con.execute(
            "UPDATE query_audit SET feedback = ? WHERE id = ?",
            (feedback, int(audit_id)),
        )
        con.commit()
        return bool(cur.rowcount > 0)
    finally:
        con.close()


def create_ticket(ticket_data: dict[str, Any]) -> dict[str, Any]:
    required_non_empty = (
        "priority",
        "sla_response",
        "sla_resolution",
        "assigned_team",
        "contact",
        "title",
        "summary",
    )
    for field in required_non_empty:
        if not str(ticket_data.get(field) or "").strip():
            raise ValueError(f"Missing required ticket field: {field}")
    if ticket_data.get("user_question") is None:
        raise ValueError("Missing required ticket field: user_question")

    created_at = str(ticket_data.get("created_at") or datetime.now(timezone.utc).isoformat())
    audit_id = (
        int(ticket_data["audit_id"]) if ticket_data.get("audit_id") is not None else None
    )
    session_id = str(ticket_data.get("session_id") or "")
    assistant_answer = (
        str(ticket_data["assistant_answer"])
        if ticket_data.get("assistant_answer") is not None
        else ""
    )
    status = str(ticket_data.get("status") or "open")

    con = _connect()
    try:
        cur = con.execute(
            """INSERT INTO tickets(
                created_at, audit_id, session_id, priority, sla_response,
                sla_resolution, assigned_team, contact, title, summary,
                user_question, assistant_answer, status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                created_at,
                audit_id,
                session_id,
                str(ticket_data["priority"]).strip(),
                str(ticket_data["sla_response"]).strip(),
                str(ticket_data["sla_resolution"]).strip(),
                str(ticket_data["assigned_team"]).strip(),
                str(ticket_data["contact"]).strip(),
                str(ticket_data["title"]).strip(),
                str(ticket_data["summary"]).strip(),
                str(ticket_data["user_question"]),
                assistant_answer,
                status,
            ),
        )
        con.commit()
        row = con.execute(
            f"SELECT {_TICKET_COLUMNS} FROM tickets WHERE id = ?",
            (int(cur.lastrowid),),
        ).fetchone()
        return dict(row)
    finally:
        con.close()


def list_tickets(limit: int = 25) -> list[dict[str, Any]]:
    safe_limit = _clamp_limit(limit)
    con = _connect()
    try:
        rows = con.execute(
            f"SELECT {_TICKET_COLUMNS} FROM tickets ORDER BY id DESC LIMIT ?",
            (safe_limit,),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        con.close()


def get_audit_analytics(limit: int = 25) -> dict[str, Any]:
    safe_limit = _clamp_limit(limit)
    con = _connect()
    try:
        total_row = con.execute("SELECT COUNT(*) AS cnt FROM query_audit").fetchone()
        total_queries = int(total_row["cnt"]) if total_row else 0

        source_breakdown: dict[str, int] = {
            "private_kb": 0,
            "web_search": 0,
            "direct": 0,
            "insufficient_evidence": 0,
        }
        source_rows = con.execute(
            "SELECT source_used, COUNT(*) AS cnt FROM query_audit GROUP BY source_used"
        ).fetchall()
        for row in source_rows:
            source_breakdown[row["source_used"]] = int(row["cnt"])

        kb_deflected_count = source_breakdown.get("private_kb", 0)
        kb_deflection_rate = (
            round(kb_deflected_count / total_queries * 100, 1) if total_queries else 0.0
        )

        gap_rows = con.execute(
            """SELECT question, COUNT(*) AS cnt, MAX(created_at) AS last_seen
            FROM query_audit
            WHERE source_used = 'insufficient_evidence'
            GROUP BY question
            ORDER BY cnt DESC, last_seen DESC
            LIMIT ?""",
            (safe_limit,),
        ).fetchall()
        knowledge_gaps = [
            {
                "question": row["question"],
                "count": int(row["cnt"]),
                "last_seen": row["last_seen"],
            }
            for row in gap_rows
        ]

        downvoted_rows = con.execute(
            """SELECT id, created_at, question, source_used,
                   COALESCE(answer, '') AS answer, feedback
            FROM query_audit
            WHERE feedback = 'down'
            ORDER BY id DESC
            LIMIT ?""",
            (safe_limit,),
        ).fetchall()
        downvoted_answers = [
            {
                "id": int(row["id"]),
                "created_at": row["created_at"],
                "question": row["question"],
                "source_used": row["source_used"],
                "answer": row["answer"],
                "feedback": row["feedback"],
            }
            for row in downvoted_rows
        ]

        recent_rows = con.execute(
            """SELECT id, created_at, question, source_used, trace_json,
                   feedback, COALESCE(session_id, '') AS session_id
            FROM query_audit
            ORDER BY id DESC
            LIMIT ?""",
            (safe_limit,),
        ).fetchall()
        recent_logs = [
            {
                "id": int(row["id"]),
                "created_at": row["created_at"],
                "question": row["question"],
                "source_used": row["source_used"],
                "trace": _parse_trace(row["trace_json"]),
                "feedback": row["feedback"],
                "session_id": row["session_id"],
            }
            for row in recent_rows
        ]

        ticket_rows = con.execute(
            f"SELECT {_TICKET_COLUMNS} FROM tickets ORDER BY id DESC LIMIT ?",
            (safe_limit,),
        ).fetchall()
        recent_tickets = [dict(row) for row in ticket_rows]

        return {
            "total_queries": total_queries,
            "kb_deflected_count": kb_deflected_count,
            "kb_deflection_rate": kb_deflection_rate,
            "source_breakdown": source_breakdown,
            "knowledge_gaps": knowledge_gaps,
            "downvoted_answers": downvoted_answers,
            "recent_logs": recent_logs,
            "recent_tickets": recent_tickets,
        }
    finally:
        con.close()

