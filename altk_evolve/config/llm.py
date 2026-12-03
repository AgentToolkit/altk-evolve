import os

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict
from typing import Literal


def _default_model_name() -> str:
    model_name = os.getenv("EVOLVE_MODEL_NAME")
    if model_name and model_name.strip():
        return model_name.strip()
    return "gpt-4o"


def _default_guidelines_model_name() -> str:
    model_name = os.getenv("EVOLVE_GUIDELINES_MODEL")
    if model_name and model_name.strip():
        return model_name.strip()

    legacy_model_name = os.getenv("EVOLVE_TIPS_MODEL")
    if legacy_model_name and legacy_model_name.strip():
        return legacy_model_name.strip()

    return _default_model_name()


def _default_custom_provider() -> str | None:
    # If OpenAI env vars are configured, default provider to openai.
    # Explicit EVOLVE_CUSTOM_LLM_PROVIDER still has higher priority via BaseSettings.
    if os.getenv("OPENAI_BASE_URL") or os.getenv("OPENAI_API_KEY"):
        return "openai"
    return None


class LLMSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="EVOLVE_", env_file=".env", extra="ignore")
    guidelines_model: str = Field(default_factory=_default_guidelines_model_name)
    conflict_resolution_model: str = Field(default_factory=_default_model_name)
    fact_extraction_model: str = Field(default_factory=_default_model_name)
    categorization_mode: Literal["predefined", "dynamic", "hybrid"] = "predefined"
    allow_dynamic_categories: bool = False
    confirm_new_categories: bool = False
    custom_llm_provider: str | None = Field(default_factory=_default_custom_provider)
    # Conflict resolution switches. All off by default, which keeps the previous behaviour.
    #   conflict_resolution_max_tokens         - completion budget for the conflict-resolution
    #                                            reply. 0 (default) sends none, so the provider's
    #                                            own default applies (GPT-OSS on Groq keeps its
    #                                            bounded budget). Raise it when replies covering
    #                                            many entities are cut off (finish_reason=length).
    #   conflict_resolution_compact_response   - ask for a shorter reply: no old_entity, and no
    #                                            content for NONE and DELETE (filled in from the
    #                                            entity they target). Fewer output tokens, so
    #                                            fewer truncated replies.
    #   conflict_resolution_skip_llm_for_lone_add - add a single incoming entity with nothing similar
    #                                            stored without calling the LLM.
    conflict_resolution_max_tokens: int = Field(default=0, ge=0)
    conflict_resolution_compact_response: bool = False
    conflict_resolution_skip_llm_for_lone_add: bool = False


# to reload settings call llm_settings.__init__()
llm_settings = LLMSettings()
