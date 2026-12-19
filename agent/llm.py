"""The LLM used by the agent (Groq, free tier)."""
import os
from pathlib import Path

from dotenv import load_dotenv
from langchain_groq import ChatGroq

load_dotenv(Path(__file__).resolve().parent.parent / ".env")
MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")


def get_llm(temperature: float = 0) -> ChatGroq:
    if not os.getenv("GROQ_API_KEY"):
        raise RuntimeError("GROQ_API_KEY is missing. Add it to the .env file in the project root.")
    return ChatGroq(model=MODEL, temperature=temperature, max_retries=6)