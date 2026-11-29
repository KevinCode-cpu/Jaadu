from typing import Any
from langchain_openai import ChatOpenAI


def build_chat_llm(
    settings: Any,
    chat_cls: Any = ChatOpenAI,
    model_kwargs: dict[str, Any] | None = None,
) -> Any:
    """Create a ChatOpenAI client targeting Groq when configured, else OpenAI."""
    extra: dict[str, Any] = {"model_kwargs": model_kwargs} if model_kwargs else {}

    groq_key = (getattr(settings, "groq_api_key", "") or "").strip()
    if groq_key:
        groq_model = (getattr(settings, "groq_model", "") or "openai/gpt-oss-20b").strip()
        return chat_cls(
            model=groq_model,
            temperature=0,
            api_key=groq_key,
            base_url="https://api.groq.com/openai/v1",
            **extra,
        )

    openai_key = (getattr(settings, "openai_api_key", "") or "").strip()
    if openai_key:
        openai_model = (getattr(settings, "openai_model", "") or "gpt-4o-mini").strip()
        return chat_cls(
            model=openai_model,
            temperature=0,
            api_key=openai_key,
            **extra,
        )

    raise RuntimeError("GROQ_API_KEY or OPENAI_API_KEY is missing")
