from altk_evolve.telemetry import traced
import datetime
import json
from pathlib import Path
from typing import Any

from jinja2 import Template
from altk_evolve.telemetry import model_completion as completion
from pydantic import BaseModel

from altk_evolve.config.llm import llm_settings
from altk_evolve.hooks.manager import dispatch_llm_pre_call
from altk_evolve.llm.fact_extraction.categorization import CategoryManager
from altk_evolve.schema.core import RecordedEntity
from altk_evolve.utils.utils import clean_llm_response


class ExtractedFact(BaseModel):
    category: str
    key: str
    value: str
    content: str


class ExtractedFacts(BaseModel):
    facts: list[str]


class CategorizedExtractedFacts(BaseModel):
    facts: list[ExtractedFact]


def _build_prompt(messages: list[dict], use_categorization: bool) -> str:
    filtered_messages = [str(message.get("content", "")) for message in messages if str(message.get("role", "")).lower() == "user"]
    messages_str = "\n".join(filtered_messages)

    prompt_input: dict[str, Any] = {
        "current_datetime": datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%d %H:%M:%S"),
        "user_messages": messages_str,
    }

    if use_categorization:
        category_manager = CategoryManager()
        categories_info = category_manager.get_available_categories()
        if categories_info["type"] == "predefined_only":
            categories_dict = categories_info["descriptions"]
            prompt_input["categories"] = [(k, v) for k, v in categories_dict.items()]
            prompt_file = Path(__file__).parent / "prompts/fact_extraction_predefined.jinja2"
        else:
            prompt_file = Path(__file__).parent / "prompts/fact_extraction.jinja2"
    else:
        prompt_file = Path(__file__).parent / "prompts/fact_extraction.jinja2"

    return Template(prompt_file.read_text(encoding="utf-8")).render(**prompt_input)


@traced("evolve.facts.extract")
def extract_facts_from_messages(
    messages: list[dict], use_categorization: bool | None = None, *, model: str | None = None, custom_llm_provider: str | None = None
) -> list[str] | list[ExtractedFact]:
    """Extract user facts from chat messages."""
    if use_categorization is None:
        use_categorization = True
    selected_provider = llm_settings.custom_llm_provider if model is None else custom_llm_provider
    selected_model = model or llm_settings.fact_extraction_model

    # Apply hooks only to the user text. Render instructions and examples afterward
    # so hooks cannot change the fact-extraction template.
    user_text = "\n".join(str(message.get("content", "")) for message in messages if str(message.get("role", "")).lower() == "user")
    user_messages = dispatch_llm_pre_call([{"role": "user", "content": user_text}], purpose="fact_extraction", model=selected_model)
    if (
        not isinstance(user_messages, list)
        or len(user_messages) != 1
        or not isinstance(user_messages[0], dict)
        or user_messages[0].get("role") != "user"
        or not isinstance(user_messages[0].get("content"), str)
    ):
        raise ValueError("Fact extraction hook must return exactly one user message with string content")
    prompt = _build_prompt(user_messages, use_categorization=use_categorization)
    llm_messages = [{"role": "user", "content": prompt}]
    last_error = None
    for _ in range(3):
        try:
            response = completion(
                model=selected_model,
                messages=llm_messages,
                custom_llm_provider=selected_provider,
            )
            content = response.choices[0].message.content or ""  # type: ignore[union-attr]
            cleaned = clean_llm_response(content)
            parsed_json = json.loads(cleaned)
            if use_categorization:
                categorized_facts = CategorizedExtractedFacts.model_validate(parsed_json)
                return categorized_facts.facts
            extracted_facts = ExtractedFacts.model_validate(parsed_json)
            return extracted_facts.facts
        except Exception as exc:
            last_error = exc
            continue
    raise ValueError(f"Failed to parse extracted facts response: {last_error}")


def categorize_facts(facts: list[RecordedEntity]) -> dict[str, list[dict[str, Any]]]:
    """Group fact entities by their metadata category.

    Pure helper with no client or CRUD coupling: takes a list of already-fetched
    RecordedEntity facts and returns a dict keyed by ``metadata.category`` (or
    ``"misc"`` when absent), with each entry exposing the id, content, key, and
    value of the fact.
    """
    categorized: dict[str, list[dict[str, Any]]] = {}
    for fact in facts:
        metadata = fact.metadata or {}
        category = str(metadata.get("category") or "misc")
        categorized.setdefault(category, []).append(
            {
                "id": fact.id,
                "revision": metadata.get("memory_revision"),
                "content": str(fact.content),
                "key": metadata.get("key"),
                "value": metadata.get("value"),
            }
        )
    return categorized
