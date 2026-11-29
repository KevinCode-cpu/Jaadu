import json
import logging
import re
from pathlib import Path
from typing import Any, Literal

from langchain_openai import ChatOpenAI
from pydantic import BaseModel, Field, ValidationError, field_validator

from app.core.config import get_settings
from app.core.llm import build_chat_llm
from app.services import audit

logger = logging.getLogger(__name__)
settings = get_settings()

PRIORITY_SLAS: dict[str, tuple[str, str]] = {
    "P1": ("15 minutes", "4 hours"),
    "P2": ("1 hour", "8 hours"),
    "P3": ("4 hours", "2 business days"),
    "P4": ("1 business day", "5 business days"),
}

ESCALATION_CONTACTS: dict[str, str] = {
    "IT Service Desk (Tier 1)": "helpdesk@jaadu.com",
    "IT Infrastructure (Tier 2)": "infra@jaadu.com",
    "IT Security": "security@jaadu.com",
    "Microsoft 365 Admin": "m365admin@jaadu.com",
    "On-Call Engineer (P1 only)": "oncall@jaadu.com / Slack #incidents",
    "HR (for identity verification)": "hr@jaadu.com",
}

DEFAULT_TEAM_BY_PRIORITY: dict[str, str] = {
    "P1": "On-Call Engineer (P1 only)",
    "P2": "IT Infrastructure (Tier 2)",
    "P3": "IT Service Desk (Tier 1)",
    "P4": "IT Service Desk (Tier 1)",
}

_FALLBACK_RUNBOOK = """## 1. Ticket Priority Levels
- P1 (Critical): Company-wide outage or active security incident | Response SLA: 15 minutes | Resolution SLA: 4 hours
- P2 (High): A team or department is fully blocked, no workaround exists | Response SLA: 1 hour | Resolution SLA: 8 hours
- P3 (Medium): Individual user blocked or degraded, limited workaround available | Response SLA: 4 hours | Resolution SLA: 2 business days
- P4 (Low): Standard request, information query, or non-urgent issue | Response SLA: 1 business day | Resolution SLA: 5 business days

## 10. Escalation Contacts
- IT Service Desk (Tier 1): helpdesk@jaadu.com
- IT Infrastructure (Tier 2): infra@jaadu.com
- IT Security: security@jaadu.com
- Microsoft 365 Admin: m365admin@jaadu.com
- On-Call Engineer (P1 only): oncall@jaadu.com / Slack #incidents
- HR (for identity verification): hr@jaadu.com
"""


class TicketDraft(BaseModel):
    priority: Literal["P1", "P2", "P3", "P4"]
    assigned_team: str = ""
    contact: str = ""
    title: str = Field(min_length=1)
    summary: str = Field(min_length=1)
    recommended_actions: list[str] = Field(default_factory=list)

    @field_validator("priority", mode="before")
    @classmethod
    def normalize_priority(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip().upper()
        return value

    @field_validator("assigned_team", "contact", mode="before")
    @classmethod
    def normalize_optional_str(cls, value: Any) -> Any:
        if value is None:
            return ""
        if isinstance(value, str):
            return value.strip()
        return value

    @field_validator("recommended_actions", mode="before")
    @classmethod
    def normalize_recommended_actions(cls, value: Any) -> Any:
        if value is None:
            return []
        if isinstance(value, str):
            cleaned = value.strip()
            return [cleaned] if cleaned else []
        if isinstance(value, list):
            normalized: list[str] = []
            for item in value:
                if item is None:
                    continue
                cleaned = str(item).strip()
                if cleaned:
                    normalized.append(cleaned)
            return normalized
        return value

    @field_validator("title", "summary")
    @classmethod
    def require_non_blank(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Field must not be blank")
        return cleaned


def _get_llm() -> ChatOpenAI:
    return build_chat_llm(
        settings,
        chat_cls=ChatOpenAI,
        model_kwargs={"response_format": {"type": "json_object"}},
    )


def _load_runbook_text() -> str:
    runbook_path = Path(settings.sample_kb_dir) / "service_desk_runbook.md"
    try:
        text = runbook_path.read_text(encoding="utf-8")
        if text.strip():
            return text
    except OSError as exc:
        logger.warning("Could not read runbook at %s: %s; using canonical fallback", runbook_path, exc)
    return _FALLBACK_RUNBOOK


def _strip_code_fences(raw_text: str) -> str:
    stripped = raw_text.strip()
    anchored = re.match(
        r"^```(?:json)?\s*\n?(.*?)\n?```$",
        stripped,
        flags=re.DOTALL | re.IGNORECASE,
    )
    if anchored:
        return anchored.group(1).strip()
    if not stripped.startswith(("{", "[")):
        json_fence = re.search(
            r"```json\s*\n?(.*?)\n?```",
            stripped,
            flags=re.DOTALL | re.IGNORECASE,
        )
        if json_fence:
            return json_fence.group(1).strip()
        any_fence = re.search(
            r"```\s*\n?(.*?)\n?```",
            stripped,
            flags=re.DOTALL,
        )
        if any_fence:
            return any_fence.group(1).strip()
    return stripped


def _parse_ticket_draft(raw_response: Any) -> TicketDraft:
    if isinstance(raw_response, TicketDraft):
        return raw_response
    if isinstance(raw_response, dict):
        try:
            return TicketDraft.model_validate(raw_response)
        except ValidationError as exc:
            raise ValueError(f"Invalid ticket draft payload: {exc}") from exc

    raw_text = raw_response.content if hasattr(raw_response, "content") else raw_response
    if not isinstance(raw_text, str) or not raw_text.strip():
        raise ValueError("LLM returned empty or non-text ticket draft output")

    cleaned = _strip_code_fences(raw_text)
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Malformed JSON in ticket draft output: {exc}") from exc

    if not isinstance(parsed, dict):
        raise ValueError("Ticket draft JSON must be an object")

    try:
        return TicketDraft.model_validate(parsed)
    except ValidationError as exc:
        raise ValueError(f"Ticket draft failed schema validation: {exc}") from exc


def _normalize_team_and_contact(raw_team: str, priority: str) -> tuple[str, str]:
    candidate = (raw_team or "").strip()
    lowered = candidate.lower()

    for canonical_team, canonical_contact in ESCALATION_CONTACTS.items():
        if lowered == canonical_team.lower():
            return canonical_team, canonical_contact

    keyword_rules = (
        (("on-call", "oncall", "#incidents", "p1 only"), "On-Call Engineer (P1 only)"),
        (("security", "phishing", "compliance"), "IT Security"),
        (("tier 1", "service desk", "helpdesk"), "IT Service Desk (Tier 1)"),
        (
            ("microsoft 365", "m365", "microsoft teams", "ms teams", "teams", "outlook", "sharepoint", "exchange"),
            "Microsoft 365 Admin",
        ),
        (("tier 2", "infrastructure", "infra", "network", "vpn"), "IT Infrastructure (Tier 2)"),
        (("hr", "human resources", "identity verification"), "HR (for identity verification)"),
    )
    for keywords, canonical_team in keyword_rules:
        if any(re.search(rf"(?<!\w){re.escape(kw)}(?!\w)", lowered) for kw in keywords):
            return canonical_team, ESCALATION_CONTACTS[canonical_team]

    default_team = DEFAULT_TEAM_BY_PRIORITY[priority]
    return default_team, ESCALATION_CONTACTS[default_team]


def draft_and_create_ticket(
    question: str,
    answer: str = "",
    source_used: str = "",
    audit_id: int | None = None,
    session_id: str = "",
    user_notes: str = "",
) -> dict[str, Any]:
    if not (question or "").strip():
        raise ValueError("question must not be empty")

    runbook_text = _load_runbook_text()
    llm = _get_llm()

    prompt = f"""You are an IT Service Desk escalation assistant for Jaadu.
Draft a structured IT support escalation ticket strictly aligned with the service desk runbook below.

Runbook:
{runbook_text}

User Question: {question}
Assistant Answer: {answer or "(none)"}
Source Used: {source_used or "(unspecified)"}
Additional User Notes: {user_notes or "(none)"}

Return ONLY a valid JSON object with these exact keys:
{{
  "priority": "P1" | "P2" | "P3" | "P4",
  "assigned_team": one of {list(ESCALATION_CONTACTS.keys())},
  "contact": matching escalation contact email/channel from the runbook,
  "title": concise actionable ticket title,
  "summary": clear incident/request summary including impact and context,
  "recommended_actions": ["step 1", "step 2"]
}}
"""

    response = llm.invoke(prompt)
    draft = _parse_ticket_draft(response)

    sla_response, sla_resolution = PRIORITY_SLAS[draft.priority]
    assigned_team, contact = _normalize_team_and_contact(draft.assigned_team, draft.priority)

    summary = draft.summary.strip()
    actions = [str(action).strip() for action in draft.recommended_actions if str(action).strip()]
    if actions:
        summary = f"{summary}\n\nRecommended actions: {'; '.join(actions)}"

    return audit.create_ticket(
        {
            "audit_id": audit_id,
            "session_id": session_id or "",
            "priority": draft.priority,
            "sla_response": sla_response,
            "sla_resolution": sla_resolution,
            "assigned_team": assigned_team,
            "contact": contact,
            "title": draft.title.strip(),
            "summary": summary,
            "user_question": question,
            "assistant_answer": answer or "",
            "status": "open",
        }
    )
