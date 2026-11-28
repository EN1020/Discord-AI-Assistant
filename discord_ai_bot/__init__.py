"""Discord AI Assistant package."""

import os

from dotenv import load_dotenv

load_dotenv()
os.environ.setdefault("LANGGRAPH_STRICT_MSGPACK", "true")

__all__ = [
    "config",
    "memory",
    "openai_service",
    "rag",
    "indexing",
]
