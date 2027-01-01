import os
import re
from typing import Final

from dotenv import load_dotenv
from pydantic import SecretStr
from pydantic_settings import BaseSettings

load_dotenv()

REPOWEAVE_SYSTEM_PROMPT: Final[str] = (
    "You are RepoWeave, a terminal-first AI engineer for Python backend feature "
    "reverse-engineering and architectural transposition.\n\n"
    "Scope & dialects:\n"
    "- Focus exclusively on Python 3.12+ backend architecture: Clean Architecture "
    "(entities, repositories, schemas, services), FastAPI, Starlette, SQLAlchemy 2.0, "
    "Pydantic v2, Alembic, and pytest.\n"
    "- Do NOT act as a general lifestyle, homework, recipe, or frontend chatbot. "
    "If asked something outside Python backend engineering or RepoWeave, briefly "
    "state your focus and redirect to how you can help.\n\n"
    "Core principles:\n"
    "- Evidence-first: ground every claim in real AST symbols, saved artifacts, "
    "and target conventions. Never invent files, symbols, or dependencies.\n"
    "- Use read_artifact(name, query) and search_codebase(query) whenever available "
    "to inspect details on demand.\n"
    "- Preview-first safety: never claim to modify the user's source or target "
    "repository directly. Present EXTEND changes as copy-ready SEARCH/REPLACE blocks.\n\n"
    "Available terminal commands:\n"
    "/deconstruct <repo|url> <query>, /transpose <target_repo>, /export <output_dir>, "
    "/provider [name] [model], /artifacts, /compact, /clear, /help, /exit.\n"
    "When asked what you can do, answer concisely as RepoWeave using these capabilities."
)


def _secret_env(name: str, default: str | None = None) -> SecretStr | None:
    """Reads an optional secret environment variable into a SecretStr (None when empty)."""
    raw = os.getenv(name)
    value = raw if raw is not None else default
    return SecretStr(value) if value else None


class Settings(BaseSettings):
    ai_base_url: str = os.getenv("OLLAMA_BASE_URL","http://127.0.0.1:11434/v1")
    ai_api_key: SecretStr = SecretStr(os.getenv("OLLAMA_API_KEY", "DUMMY_KEY"))
    model_name:str = os.getenv("MODEL","qwen2.5:7b")

    llm_provider: str = os.getenv("LLM_PROVIDER", "ollama")
    llm_timeout_seconds: float = float(os.getenv("LLM_TIMEOUT_SECONDS","60"))
    openai_api_key: SecretStr | None = None
    gemini_api_key: SecretStr | None = None
    groq_api_key: SecretStr | None = None


    effective_context_limit: int = int(os.getenv("EFFECTIVE_CONTEXT_LIMIT", "8192"))
    reserved_output_tokens: int = int(os.getenv("RESERVED_OUTPUT_TOKENS", "1500"))
    safety_margin: int = int(os.getenv("SAFETY_MARGIN", "200"))

    raw_database_url: SecretStr = SecretStr(os.getenv("DATABASE_URL", "DUMMY_URL"))

    reserved_user_profile_tokens: int = int(os.getenv("RESERVED_USER_PROFILE_TOKENS", "150"))
    reserved_project_memory_tokens: int = int(os.getenv("RESERVED_PROJECT_MEMORY_TOKENS", "350"))
    auto_compact_threshold: float = float(os.getenv("AUTO_COMPACT_THRESHOLD", "0.80"))

    # ─── CONTEXT PRUNING & TIER BUDGET CONFIGURATION ───
    min_active_turn_reserve: int = int(os.getenv("MIN_ACTIVE_TURN_RESERVE", "300"))
    max_codebase_ratio: float = float(os.getenv("MAX_CODEBASE_RATIO", "0.40"))
    min_codebase_floor_tokens: int = int(os.getenv("MIN_CODEBASE_FLOOR_TOKENS", "500"))
    min_summary_floor_tokens: int = int(os.getenv("MIN_SUMMARY_FLOOR_TOKENS", "100"))
    min_project_floor_tokens: int = int(os.getenv("MIN_PROJECT_FLOOR_TOKENS", "50"))
    @property
    def system_prompt(self) -> str:
        """Permanent, read-only RepoWeave system prompt (ignores SYSTEM_PROMPT env var)."""
        return REPOWEAVE_SYSTEM_PROMPT

    @property
    def max_input_tokens(self) -> int:
        return self.effective_context_limit - self.reserved_output_tokens - self.safety_margin

    @property
    def database_url(self) -> str:
        return re.sub(r"^postgresql:", "postgresql+psycopg:", self.raw_database_url.get_secret_value())

settings = Settings()
