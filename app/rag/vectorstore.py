import logging
import time
from pinecone import Pinecone, ServerlessSpec
from langchain_openai import OpenAIEmbeddings
from langchain_pinecone import PineconeEmbeddings, PineconeVectorStore
from app.core.config import get_settings

logger = logging.getLogger(__name__)
settings = get_settings()


_embeddings = None
_vectorstore = None


EMBEDDING_DIMENSIONS = {
    "text-embedding-3-small": 1536,
    "text-embedding-3-large": 3072,
    "text-embedding-ada-002": 1536,
    "all-minilm-l6-v2": 384,
    "multilingual-e5-large": 1024,
    "llama-text-embed-v2": 1024,
}


_OPENAI_EMBED_MODELS = {
    "text-embedding-3-small",
    "text-embedding-3-large",
    "text-embedding-ada-002",
}


def _resolve_embedding_config(model_name: str | None = None) -> tuple[str, str, int]:
    """Resolve (provider, model_name, vector_dimension) based on configured keys."""
    name = (model_name or settings.embedding_model or "").strip()
    if not name:
        raise RuntimeError("Embedding model is not configured")

    normalized = name.lower()
    is_openai_model = normalized in _OPENAI_EMBED_MODELS or "text-embedding-" in normalized
    openai_key = (getattr(settings, "openai_api_key", "") or "").strip()
    pinecone_key = (getattr(settings, "pinecone_api_key", "") or "").strip()

    if is_openai_model and not openai_key and pinecone_key:
        logger.info("OPENAI_API_KEY not set; using Pinecone inference model multilingual-e5-large")
        return "pinecone", "multilingual-e5-large", 1024

    if normalized in EMBEDDING_DIMENSIONS:
        dim = EMBEDDING_DIMENSIONS[normalized]
    elif "text-embedding-3-small" in normalized:
        dim = 1536
    elif "text-embedding-3-large" in normalized:
        dim = 3072
    elif "text-embedding-ada-002" in normalized:
        dim = 1536
    elif "all-minilm" in normalized:
        dim = 384
    elif "multilingual-e5-large" in normalized or "llama-text-embed-v2" in normalized:
        dim = 1024
    else:
        raise ValueError(
            f"Unsupported embedding model '{model_name or settings.embedding_model}' for Pinecone. "
            "Add the matching dimension to EMBEDDING_DIMENSIONS."
        )

    provider = "openai" if is_openai_model else "pinecone"
    return provider, name, dim


def get_embedding_dimension(model_name: str | None = None) -> int:
    _, _, dim = _resolve_embedding_config(model_name)
    return dim


def get_embeddings():
    global _embeddings
    if _embeddings is None:
        provider, model_name, _ = _resolve_embedding_config()
        if provider == "openai":
            if not settings.openai_api_key:
                raise RuntimeError("OPENAI_API_KEY is missing")
            _embeddings = OpenAIEmbeddings(
                model=model_name,
                api_key=settings.openai_api_key,
            )
        else:
            if not settings.pinecone_api_key:
                raise RuntimeError("PINECONE_API_KEY is missing")
            _embeddings = PineconeEmbeddings(
                model=model_name,
                pinecone_api_key=settings.pinecone_api_key,
            )
    return _embeddings




def ensure_index():
    if not settings.pinecone_api_key:
        raise RuntimeError("PINECONE_API_KEY is missing")

    desired_dimension = get_embedding_dimension()
    pc = Pinecone(api_key=settings.pinecone_api_key)
    names = [x["name"] for x in pc.list_indexes()]

    if settings.pinecone_index_name in names:
        index_info = pc.describe_index(settings.pinecone_index_name)
        current_dimension = getattr(index_info, "dimension", None)
        if current_dimension is None and isinstance(index_info, dict):
            current_dimension = index_info.get("dimension")

        if current_dimension is not None and current_dimension != desired_dimension:
            pc.delete_index(name=settings.pinecone_index_name)
            while settings.pinecone_index_name in [x["name"] for x in pc.list_indexes()]:
                time.sleep(1)

    if settings.pinecone_index_name not in [x["name"] for x in pc.list_indexes()]:
        pc.create_index(
            name=settings.pinecone_index_name,
            dimension=desired_dimension,
            metric="cosine",
            spec=ServerlessSpec(cloud="aws", region="us-east-1"),
        )
        while not pc.describe_index(settings.pinecone_index_name).status["ready"]:
            time.sleep(1)

    return pc.Index(settings.pinecone_index_name)





def get_vectorstore():
    global _vectorstore
    if _vectorstore is None:
        index = ensure_index()
        _vectorstore = PineconeVectorStore(
            index=index,
            embedding=get_embeddings(),
            namespace=settings.pinecone_namespace,
        )
    return _vectorstore



def get_retriever():
    return get_vectorstore().as_retriever(search_kwargs={"k": settings.top_k})



def add_documents(chunks):
    store = get_vectorstore()
    return store.add_documents(chunks)
