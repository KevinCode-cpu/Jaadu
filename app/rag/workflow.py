import logging
from pathlib import Path
from typing import Iterator, Literal
from langchain_openai import ChatOpenAI
from langchain_tavily import TavilySearch
from langgraph.graph import StateGraph, START, END
from app.core.config import get_settings
from app.core.llm import build_chat_llm
from app.rag.state import AgentState, RouteDecision, EvidenceGrade
from app.rag.vectorstore import get_retriever

logger = logging.getLogger(__name__)
settings = get_settings()

PIPELINE_STEP_MAP = {
    "route_question": {"step": "01", "label": "Route question"},
    "retrieve_kb": {"step": "02", "label": "Retrieve private KB"},
    "grade_kb": {"step": "03", "label": "Grade evidence"},
    "search_web": {"step": "04", "label": "Web fallback if weak"},
    "grade_web": {"step": "03", "label": "Grade evidence"},
    "rewrite_query": {"step": "05", "label": "Rewrite & retry"},
    "generate_from_kb": {"step": "06", "label": "Grounded answer"},
    "generate_from_web": {"step": "06", "label": "Grounded answer"},
    "direct_answer": {"step": "06", "label": "Grounded answer"},
    "insufficient": {"step": "06", "label": "Grounded answer"},
}

_llm = None
_web_search = None

def llm():
    global _llm
    if _llm is None:
        _llm = build_chat_llm(settings, chat_cls=ChatOpenAI)
    return _llm

def web_search_tool():
    global _web_search
    if _web_search is None:
        if not settings.tavily_api_key:
            raise RuntimeError("TAVILY_API_KEY is missing")
        _web_search = TavilySearch(
            tavily_api_key=settings.tavily_api_key,
            max_results=5,
            topic="general",
            include_answer=True,
            include_raw_content=False,
        )
    return _web_search

def add_trace(state: AgentState, message: str):
    return [*state.get("trace", []), message]


def _format_chat_history(chat_history: list[dict] | None, max_messages: int = 8) -> str:
    if not chat_history or max_messages <= 0:
        return ""
    lines = []
    for msg in chat_history:
        if not isinstance(msg, dict):
            continue
        raw_content = msg.get("content")
        content = str(raw_content).strip() if raw_content is not None else ""
        if not content:
            continue
        role = str(msg.get("role") or "user").strip().lower()
        speaker = "Assistant" if role == "assistant" else "User"
        lines.append(f"{speaker}: {content}")
    if not lines:
        return ""
    return "Recent conversation history:\n" + "\n".join(lines[-max_messages:]) + "\n\n"


def route_question(state: AgentState):
    router = llm().with_structured_output(RouteDecision, method="json_mode")
    history = _format_chat_history(state.get("chat_history"))
    decision = router.invoke(f"""
You route messages for Jaadu, an IT support assistant.
Use kb for questions about company IT policies, procedures, systems, or tools — such as:
VPN access, password reset, MFA setup, software installation, device setup, email, network,
security policies, ticketing, service desk procedures, or any internal company IT topic.
Follow-up questions referring to prior IT topics should also route to kb.
Use direct for greetings, thanks, casual conversational messages, or questions about Jaadu's identity, creator, or purpose (e.g. "who are you?", "who built you?", "what is your purpose?", "what can you do?").
{history}Question: {state['question']}
Return valid JSON like {{"route":"kb"}}.
""")
    return {"source_used": decision.route, "trace": add_trace(state, f"Router → {decision.route.upper()}")}

def route_after_router(state: AgentState) -> Literal["retrieve_kb", "direct_answer"]:
    return "retrieve_kb" if state["source_used"] == "kb" else "direct_answer"

def retrieve_kb(state: AgentState):
    docs = get_retriever().invoke(state["current_query"])
    return {"kb_docs": docs, "trace": add_trace(state, f"Private KB retrieval → {len(docs)} chunks")}

def grade_kb(state: AgentState):
    grader = llm().with_structured_output(EvidenceGrade, method="json_mode")
    history = _format_chat_history(state.get("chat_history"))
    context = "\n\n".join(
        f"Source: {(d.metadata if isinstance(d.metadata, dict) else {}).get('source', 'unknown')}\n{d.page_content}"
        for d in state["kb_docs"]
    )
    grade = grader.invoke(f"""
You grade evidence for Jaadu, an IT support assistant.
{history}Question: {state['question']}
Private company KB evidence:\n{context}
Return good only if the evidence is sufficient to answer confidently and specifically.
Otherwise return weak. JSON: {{"grade":"good"}} or {{"grade":"weak"}}.
""")
    return {"kb_grade": grade.grade, "trace": add_trace(state, f"KB evidence grade → {grade.grade.upper()}")}

def after_kb(state: AgentState) -> Literal["generate_from_kb", "search_web"]:
    return "generate_from_kb" if state["kb_grade"] == "good" else "search_web"

def search_web(state: AgentState):
    result = web_search_tool().invoke({"query": state["current_query"]})
    lines, citations = [], []
    if isinstance(result, dict):
        if result.get("answer"):
            lines.append("Search answer: " + str(result["answer"]))
        for item in ((result.get("results") if isinstance(result, dict) else None) or []):
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "").strip()
            url = str(item.get("url") or "").strip()
            content = str(item.get("content") or "")
            lines.append(f"Title: {title}\nURL: {url}\nContent: {content}")
            citations.append({"title": title or url or "Web Result", "url": url, "type": "web", "snippet": content})
    else:
        lines.append(str(result))
    return {
        "web_results": "\n\n".join(lines),
        "citations": citations,
        "source_used": "web",
        "trace": add_trace(state, "Web fallback → Tavily search"),
    }

def grade_web(state: AgentState):
    grader = llm().with_structured_output(EvidenceGrade, method="json_mode")
    history = _format_chat_history(state.get("chat_history"))
    grade = grader.invoke(f"""
{history}Question: {state['question']}
Web evidence:\n{state['web_results']}
Return good if the evidence is sufficient and directly relevant; otherwise weak.
Return valid JSON like {{"grade":"good"}}.
""")
    return {"web_grade": grade.grade, "trace": add_trace(state, f"Web evidence grade → {grade.grade.upper()}")}

def after_web(state: AgentState) -> Literal["generate_from_web", "rewrite_query", "insufficient"]:
    if state["web_grade"] == "good":
        return "generate_from_web"
    if state["retry_count"] < settings.max_retries:
        return "rewrite_query"
    return "insufficient"

def rewrite_query(state: AgentState):
    history = _format_chat_history(state.get("chat_history"))
    rewritten = llm().invoke(f"""
Rewrite this IT support question into a clear, self-contained search query for better private knowledge retrieval and vendor web search.
If the question uses pronouns or follow-up references, resolve them using the conversation history so the rewritten query stands alone.
Preserve intent, add useful technical keywords, do not answer, return only the query.
{history}Question: {state['question']}
""").content.strip()
    return {
        "current_query": rewritten,
        "retry_count": state["retry_count"] + 1,
        "trace": add_trace(state, f"Query rewrite → {rewritten}"),
    }

def generate_from_kb(state: AgentState):
    history = _format_chat_history(state.get("chat_history"))
    context = "\n\n".join(
        f"[Source: {(d.metadata if isinstance(d.metadata, dict) else {}).get('source', 'unknown')}]\n{d.page_content}"
        for d in state["kb_docs"]
    )
    answer = llm().invoke(f"""
You are Jaadu, an IT support assistant. Answer ONLY from the private company knowledge base below.
Be concise, actionable, and accurate. If the answer involves steps, present them clearly and in order.
Do not invent or assume policy details not present in the KB.
Always note that the answer is sourced from the company's private knowledge base.
{history}Question: {state['question']}\n\nPrivate KB:\n{context}
""").content
    citations = []
    seen: set[tuple[str, str]] = set()
    for d in state["kb_docs"]:
        meta = d.metadata if isinstance(d.metadata, dict) else {}
        raw_src = meta.get("source")
        src = str(raw_src).strip() if raw_src is not None and str(raw_src).strip() else "Private KB"
        filename = Path(src.replace("\\", "/")).name or "Private KB"
        snippet = d.page_content or ""
        dedup_key = (filename, snippet.strip())
        if dedup_key not in seen:
            seen.add(dedup_key)
            citations.append({
                "title": filename,
                "url": "",
                "type": "private_kb",
                "snippet": snippet,
            })
    return {"answer": answer, "source_used": "private_kb", "citations": citations, "trace": add_trace(state, "Answer generation → PRIVATE KB")}

def generate_from_web(state: AgentState):
    history = _format_chat_history(state.get("chat_history"))
    answer = llm().invoke(f"""
You are Jaadu, an IT support assistant. The private company knowledge base did not contain sufficient information.
Answer ONLY from the web evidence below.
Clearly state that this answer is based on external web sources and should be validated with the IT team
before making changes to company-managed systems.
{history}Question: {state['question']}\n\nWeb evidence:\n{state['web_results']}
""").content
    return {"answer": answer, "source_used": "web_search", "trace": add_trace(state, "Answer generation → WEB SEARCH")}

def direct_answer(state: AgentState):
    history = _format_chat_history(state.get("chat_history"))
    answer = llm().invoke(
        f"You are Jaadu, an intelligent AI assistant built by Satyam. "
        f"Your purpose is to vanish all technical and company support problems like magic — fast, accurate, and grounded in private knowledge. "
        f"If asked who you are, who built you, or what your purpose is (even repeatedly), always introduce yourself proudly as Jaadu, built by Satyam, here to vanish all problems like magic. "
        f"Never mention ChatGPT, OpenAI, Groq, or any external AI vendor as your creator. "
        f"{history}Respond briefly, warmly, and naturally as Jaadu to: {state['question']}"
    ).content
    return {"answer": answer, "source_used": "direct", "trace": add_trace(state, "Direct response → no retrieval")}

def insufficient(state: AgentState):
    return {
        "answer": "I could not find enough reliable information in the company knowledge base or through web search to answer your question confidently. Please contact the IT Service Desk directly or provide more specific details so I can try again.",
        "source_used": "insufficient_evidence",
        "citations": [],
        "trace": add_trace(state, "Stopped → insufficient reliable evidence"),
    }

def build_graph():
    graph = StateGraph(AgentState)
    for name, fn in {
        "route_question": route_question,
        "retrieve_kb": retrieve_kb,
        "grade_kb": grade_kb,
        "search_web": search_web,
        "grade_web": grade_web,
        "rewrite_query": rewrite_query,
        "generate_from_kb": generate_from_kb,
        "generate_from_web": generate_from_web,
        "direct_answer": direct_answer,
        "insufficient": insufficient,
    }.items():
        graph.add_node(name, fn)

    graph.add_edge(START, "route_question")
    graph.add_conditional_edges("route_question", route_after_router, {
        "retrieve_kb": "retrieve_kb", "direct_answer": "direct_answer"
    })
    graph.add_edge("retrieve_kb", "grade_kb")
    graph.add_conditional_edges("grade_kb", after_kb, {
        "generate_from_kb": "generate_from_kb", "search_web": "search_web"
    })
    graph.add_edge("search_web", "grade_web")
    graph.add_conditional_edges("grade_web", after_web, {
        "generate_from_web": "generate_from_web", "rewrite_query": "rewrite_query", "insufficient": "insufficient"
    })
    graph.add_edge("rewrite_query", "retrieve_kb")
    graph.add_edge("generate_from_kb", END)
    graph.add_edge("generate_from_web", END)
    graph.add_edge("direct_answer", END)
    graph.add_edge("insufficient", END)
    return graph.compile()

agent_graph = build_graph()

def _build_initial_state(
    question: str,
    session_id: str = "",
    chat_history: list[dict] | None = None,
) -> AgentState:
    return {
        "question": question,
        "current_query": question,
        "kb_docs": [],
        "web_results": "",
        "kb_grade": "",
        "web_grade": "",
        "answer": "",
        "source_used": "",
        "retry_count": 0,
        "trace": [],
        "citations": [],
        "session_id": session_id or "",
        "chat_history": [dict(m) for m in chat_history if isinstance(m, dict)] if chat_history else [],
    }


def ask(
    question: str,
    session_id: str = "",
    chat_history: list[dict] | None = None,
) -> dict:
    initial = _build_initial_state(question, session_id=session_id, chat_history=chat_history)
    return agent_graph.invoke(initial)


def stream_ask(
    question: str,
    session_id: str = "",
    chat_history: list[dict] | None = None,
) -> Iterator[dict]:
    initial = _build_initial_state(question, session_id=session_id, chat_history=chat_history)
    final_state: dict | None = None
    for chunk in agent_graph.stream(initial, stream_mode=["updates", "values"]):
        if isinstance(chunk, tuple) and len(chunk) == 3:
            _, mode, payload = chunk
        elif isinstance(chunk, tuple) and len(chunk) == 2:
            mode, payload = chunk
        else:
            continue

        if mode == "values" and isinstance(payload, dict):
            final_state = payload
        elif mode == "updates" and isinstance(payload, dict):
            for node_name, node_update in payload.items():
                if node_name not in PIPELINE_STEP_MAP or not isinstance(node_update, dict):
                    continue
                step_meta = PIPELINE_STEP_MAP[node_name]
                trace_list = list(node_update.get("trace", []))
                trace_item = trace_list[-1] if trace_list else step_meta["label"]
                yield {
                    "event": "step",
                    "data": {
                        "node": node_name,
                        "step": step_meta["step"],
                        "label": step_meta["label"],
                        "status": "warning" if node_name == "insufficient" else "done",
                        "trace_item": trace_item,
                        "trace": trace_list,
                    },
                }

    yield {
        "event": "final_state",
        "data": final_state if final_state is not None else dict(initial),
    }
