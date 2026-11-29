from typing import Any
from langchain_openai import ChatOpenAI


def build_chat_llm(
    settings: Any,
    chat_cls: Any = ChatOpenAI,
    model_kwargs: dict[str, Any] | None = None,
) -> Any:
    """Create a ChatOpenAI client targeting Groq."""
    extra: dict[str, Any] = {"model_kwargs": model_kwargs} if model_kwargs else {}

    groq_key = (getattr(settings, "groq_api_key", "") or "").strip()
    if not groq_key:
        raise RuntimeError("GROQ_API_KEY is missing")

    groq_model = (getattr(settings, "groq_model", "") or "openai/gpt-oss-20b").strip()
    return chat_cls(
        model=groq_model,
        temperature=0,
        api_key=groq_key,
        base_url="https://api.groq.com/openai/v1",
        **extra,
    )
