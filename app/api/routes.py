import functools
import json
import logging
import uuid
from pathlib import Path
from typing import Annotated, Any, Iterator, Literal

import anyio
import httpx
from fastapi import APIRouter, File, Header, HTTPException, Path as FastApiPath, Query, UploadFile
from fastapi.responses import StreamingResponse
from openai import OpenAIError
from pydantic import BaseModel, Field, field_validator

from app.core.config import get_settings
from app.rag.vectorstore import add_documents
from app.rag.workflow import ask, stream_ask
from app.services.audit import get_audit_analytics, update_feedback, write_audit
from app.services.ingestion import SUPPORTED, chunk_documents, load_file
from app.services.session import append_turn, clear_session, get_history
from app.services.tickets import draft_and_create_ticket

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api")
settings = get_settings()

_STREAM_END = object()


class ChatRequest(BaseModel):
    question: str = Field(min_length=2, max_length=3000)
    session_id: str | None = Field(default=None, max_length=200)

    @field_validator("question", "session_id", mode="before")
    @classmethod
    def strip_question(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip()
        return value


class ChatResponse(BaseModel):
    answer: str
    source_used: str
    trace: list[str]
    citations: list[dict[str, Any]]
    rewritten_query: str
    audit_id: int
    session_id: str


class SessionResetRequest(BaseModel):
    session_id: str = Field(min_length=1, max_length=200)

    @field_validator("session_id", mode="before")
    @classmethod
    def strip_session_id(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip()
        return value


class FeedbackRequest(BaseModel):
    feedback: Literal["up", "down"]


class TicketCreateRequest(BaseModel):
    question: str = Field(min_length=1, max_length=3000)
    answer: str = Field(default="", max_length=20000)
    source_used: str = Field(default="", max_length=100)
    audit_id: int | None = Field(default=None, ge=1, le=9223372036854775807)
    session_id: str = Field(default="", max_length=200)
    user_notes: str = Field(default="", max_length=3000)

    @field_validator("question", mode="before")
    @classmethod
    def strip_ticket_question(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip()
        return value

    @field_validator("answer", "source_used", "session_id", "user_notes", mode="before")
    @classmethod
    def coerce_none_to_empty(cls, value: Any) -> Any:
        if value is None:
            return ""
        return value


def _resolve_session_id(raw_session_id: str | None) -> str:
    return (raw_session_id or "").strip() or str(uuid.uuid4())


def _format_sse(event: str, data: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _next_stream_item(stream_iter: Iterator[dict[str, Any]]) -> Any:
    return next(stream_iter, _STREAM_END)


@router.get("/health")
def health():
    return {"status": "ok", "service": settings.app_name}


@router.post("/chat", response_model=ChatResponse)
def chat(payload: ChatRequest):
    try:
        session_id = _resolve_session_id(payload.session_id)
        chat_history = get_history(session_id)
        result = ask(payload.question, session_id=session_id, chat_history=chat_history)
        answer = result["answer"]
        source_used = result["source_used"]
        trace = list(result.get("trace") or [])
        citations = list(result.get("citations") or [])
        rewritten_query = result.get("current_query") or payload.question

        audit_id = write_audit(
            payload.question,
            source_used,
            trace,
            session_id=session_id,
            answer=answer,
        )
        append_turn(session_id, payload.question, answer)

        return ChatResponse(
            answer=answer,
            source_used=source_used,
            trace=trace,
            citations=citations,
            rewritten_query=rewritten_query,
            audit_id=audit_id,
            session_id=session_id,
        )
    except Exception as exc:
        logger.exception("Error in POST /api/chat")
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.post("/chat/stream")
async def chat_stream(payload: ChatRequest):
    session_id = _resolve_session_id(payload.session_id)
    chat_history = get_history(session_id)

    async def event_stream():
        stream_iter: Iterator[dict[str, Any]] | None = None
        try:
            yield _format_sse("start", {"session_id": session_id})
            stream_iter = stream_ask(
                payload.question,
                session_id=session_id,
                chat_history=chat_history,
            )
            final_state: dict[str, Any] | None = None
            while True:
                item = await anyio.to_thread.run_sync(_next_stream_item, stream_iter)
                if item is _STREAM_END:
                    break
                if not isinstance(item, dict):
                    continue
                event_type = item.get("event")
                data = item.get("data")
                if event_type == "step" and isinstance(data, dict):
                    yield _format_sse("step", data)
                elif event_type == "final_state" and isinstance(data, dict):
                    final_state = data

            if final_state is None:
                yield _format_sse(
                    "error",
                    {"detail": "Workflow completed without final_state"},
                )
                return

            answer = final_state.get("answer", "")
            source_used = final_state.get("source_used", "")
            trace = list(final_state.get("trace") or [])
            citations = list(final_state.get("citations") or [])
            rewritten_query = final_state.get("current_query") or payload.question

            audit_id = await anyio.to_thread.run_sync(
                functools.partial(
                    write_audit,
                    payload.question,
                    source_used,
                    trace,
                    session_id=session_id,
                    answer=answer,
                )
            )
            await anyio.to_thread.run_sync(
                append_turn,
                session_id,
                payload.question,
                answer,
            )
            yield _format_sse(
                "done",
                {
                    "answer": answer,
                    "source_used": source_used,
                    "trace": trace,
                    "citations": citations,
                    "rewritten_query": rewritten_query,
                    "audit_id": audit_id,
                    "session_id": session_id,
                },
            )
        except Exception as exc:
            logger.exception("Error in POST /api/chat/stream")
            yield _format_sse("error", {"detail": str(exc)})
        finally:
            close_fn = getattr(stream_iter, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    logger.debug("Ignoring error while closing stream_iter", exc_info=True)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/session/reset")
def reset_session(payload: SessionResetRequest):
    clear_session(payload.session_id)
    return {"status": "reset", "session_id": payload.session_id}


@router.get("/audit")
def get_audit(limit: int = Query(default=25, ge=1, le=500)):
    return get_audit_analytics(limit=limit)


@router.post("/audit/{audit_id}/feedback")
def submit_feedback(
    audit_id: Annotated[int, FastApiPath(ge=-9223372036854775808, le=9223372036854775807)],
    payload: FeedbackRequest,
):
    updated = update_feedback(audit_id, payload.feedback)
    if not updated:
        raise HTTPException(status_code=404, detail=f"Audit entry {audit_id} not found")
    return {"audit_id": audit_id, "feedback": payload.feedback}


@router.post("/tickets", status_code=201)
def create_ticket_route(payload: TicketCreateRequest):
    try:
        return draft_and_create_ticket(
            question=payload.question,
            answer=payload.answer,
            source_used=payload.source_used,
            audit_id=payload.audit_id,
            session_id=payload.session_id.strip(),
            user_notes=payload.user_notes,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except (OpenAIError, httpx.HTTPError) as exc:
        logger.exception("Upstream error while creating IT ticket")
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Unexpected error while creating IT ticket")
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.post("/ingest")
async def ingest(file: UploadFile = File(...), x_admin_key: str = Header(default="")):
    if x_admin_key != settings.admin_api_key:
        raise HTTPException(status_code=401, detail="Invalid admin key")
    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in SUPPORTED:
        raise HTTPException(status_code=400, detail=f"Supported: {', '.join(sorted(SUPPORTED))}")
    upload_dir = Path(settings.upload_dir)
    upload_dir.mkdir(parents=True, exist_ok=True)
    dest = upload_dir / Path(file.filename).name
    dest.write_bytes(await file.read())
    docs = await anyio.to_thread.run_sync(load_file, dest)
    chunks = await anyio.to_thread.run_sync(chunk_documents, docs)
    ids = await anyio.to_thread.run_sync(add_documents, chunks)
    return {"message": "Document indexed", "file": dest.name, "chunks": len(chunks), "ids_created": len(ids)}
