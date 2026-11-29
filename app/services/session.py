import threading

MAX_TURNS = 5
MAX_MESSAGES = MAX_TURNS * 2

_lock = threading.RLock()
_sessions: dict[str, list[dict[str, str]]] = {}


def _normalize_session_id(session_id: str | None) -> str:
    return (session_id or "").strip()


def get_history(session_id: str) -> list[dict[str, str]]:
    sid = _normalize_session_id(session_id)
    if not sid:
        return []
    with _lock:
        return [dict(message) for message in _sessions.get(sid, [])]


def append_turn(session_id: str, question: str, answer: str) -> None:
    sid = _normalize_session_id(session_id)
    if not sid:
        return
    with _lock:
        history = _sessions.setdefault(sid, [])
        history.append({"role": "user", "content": str(question)})
        history.append({"role": "assistant", "content": str(answer)})
        if len(history) > MAX_MESSAGES:
            _sessions[sid] = history[-MAX_MESSAGES:]


def clear_session(session_id: str) -> bool:
    sid = _normalize_session_id(session_id)
    if not sid:
        return False
    with _lock:
        return _sessions.pop(sid, None) is not None
