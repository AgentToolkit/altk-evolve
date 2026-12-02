"""The rules that make a guideline's ``trigger`` the condition for applying it.

The agent receives a guideline as "[When: <trigger>] <content>" when
``EVOLVE_RETRIEVAL_INCLUDE_TRIGGER`` is on (see :func:`render_guideline`). With
``EVOLVE_TRIGGER_AS_CONDITION`` on, the prompts that write or rewrite guidelines get a rule for it:

- ``TRIGGER_RULE``: every prompt that generates guidelines, as ``trigger_rule``. The trigger names
  an observable signal, and ``content`` holds only the action.
- ``TRIGGER_MERGE_RULE``: the prompts that merge or replace guidelines (consolidation, and
  conflict resolution of guidelines), as ``trigger_merge_rule``. Only guidelines whose triggers
  mean the same thing are merged.

With the setting off both are passed as empty strings, and every prompt renders as before.
A deployment's own generation prompt may render ``{{ trigger_rule }}`` or leave it out.
"""

from pathlib import Path

_PROMPTS_DIR = Path(__file__).parent / "prompts"

TRIGGER_RULE = (_PROMPTS_DIR / "trigger_rule.jinja2").read_text(encoding="utf-8").strip()
TRIGGER_MERGE_RULE = (_PROMPTS_DIR / "trigger_merge_rule.jinja2").read_text(encoding="utf-8").strip()
