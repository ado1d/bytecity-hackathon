"""The LLM fallback: turning a rule's text into a condition tree.

The deterministic parser handles most rules. This module is the fallback
for the ones it cannot read -- a phrasing the lexicon has not seen.

Two things keep this safe:

* **A hard timeout.** The request budget is 8 seconds. The LLM call is
  capped well below that, and on timeout we degrade rather than hang.
* **A permissive prompt.** The spec plants undefined concepts on purpose.
  So the prompt says explicitly: emit the phrase as written, and never
  invent a keyword. An undefined keyword reads as MISSING, which is
  survivable; a 422 is not.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from typing import Any

from ..keywords import ALL_FACT_KEYWORDS, DECISIONS, REASON_CODES

log = logging.getLogger("nightwatch.rules.llm")

#: The model. It only ever reads rules the deterministic parser could not
#: resolve, and the whole task is mechanical JSON extraction, so what it
#: has to do well is answer in strict JSON schema.
MODEL = os.environ.get("OPENAI_MODEL", "gpt-5.4-mini-2026-03-17")

#: The hard cap on the LLM call. The whole request budget is 8 seconds:
#: a gap wait of 1.5s, this call, and 0.5s of processing. Measured latency
#: for this model is 1.6s to 3.4s, so the cap sits a little above the
#: worst case -- a call that runs over it degrades to the deterministic
#: parse rather than failing the event.
TIMEOUT_SECONDS = float(os.environ.get("OPENAI_TIMEOUT_SECONDS", "4.5"))

#: The keyword allow-list, as a sorted list for the prompt.
_KEYWORD_LIST = "\n".join(sorted(ALL_FACT_KEYWORDS))

#: The JSON schema the model must answer with.
SCHEMA: dict[str, Any] = {
    "name": "compiled_rule",
    "strict": True,
    "schema": {
        "type": "object",
        "additionalProperties": False,
        "required": ["id", "when", "then", "stop"],
        "properties": {
            "id": {"type": "string"},
            "when": {"$ref": "#/$defs/condition"},
            "then": {
                "type": "object",
                "additionalProperties": False,
                # Strict JSON schema wants every property listed in
                # "required", so "freeze" is required too and the model
                # says false when the rule does not freeze.
                "required": ["decision", "reason", "freeze"],
                "properties": {
                    "decision": {"type": "string", "enum": sorted(DECISIONS)},
                    "reason": {"type": "string", "enum": sorted(REASON_CODES)},
                    "freeze": {"type": "boolean"},
                },
            },
            "stop": {"type": "boolean"},
        },
        "$defs": {
            "leaf": {
                "type": "object",
                "additionalProperties": False,
                "required": ["fact", "op", "value"],
                "properties": {
                    "fact": {"type": "string"},
                    "op": {
                        "type": "string",
                        "enum": [
                            "eq",
                            "neq",
                            "gt",
                            "gte",
                            "lt",
                            "lte",
                            "in",
                            "not_in",
                            "contains_any",
                            "is_missing",
                        ],
                    },
                    # The value can be a number, a boolean, a string or a
                    # list, so it is typed as any of them rather than left
                    # untyped: strict JSON schema wants a type on every
                    # property.
                    "value": {
                        "anyOf": [
                            {"type": "number"},
                            {"type": "boolean"},
                            {"type": "string"},
                            {
                                "type": "array",
                                "items": {
                                    "anyOf": [
                                        {"type": "number"},
                                        {"type": "boolean"},
                                        {"type": "string"},
                                    ]
                                },
                            },
                        ]
                    },
                },
            },
            "condition": {
                "anyOf": [
                    {"$ref": "#/$defs/leaf"},
                    {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["all"],
                        "properties": {
                            "all": {"type": "array", "items": {"$ref": "#/$defs/condition"}}
                        },
                    },
                    {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["any"],
                        "properties": {
                            "any": {"type": "array", "items": {"$ref": "#/$defs/condition"}}
                        },
                    },
                    {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["not"],
                        "properties": {"not": {"$ref": "#/$defs/condition"}},
                    },
                ]
            },
        },
    },
}


SYSTEM_PROMPT = f"""You compile a bank's fraud rule into a JSON condition tree.

You are given one rule's id and its plain-English text. Reply with the
condition tree that text states, plus the outcome it states.

THE KEYWORD TABLE
A rule's "fact" must be one of these keywords:

{_KEYWORD_LIST}

If the rule's text names something that is NOT in that list, that is NOT an
error. Emit the phrase as it appears in the text, verbatim, as the "fact".
It will read as a missing fact, which is exactly right. NEVER invent a
keyword that is not in the list, and NEVER use a code name that the rule's
text does not contain.

READING THE TEXT
- "X or more" and "at least X" are gte. "X or less" and "no more than X" are
  lte. "more than X" is gt. "less than X" is lt.
- "is not equal to" and "is something other than" are neq.
- "is missing or null" is is_missing.
- "is one of" is in. "is none of" is not_in. "is none of these: ..." is
  not_in with a list of strings.
- "contains any of these, ignoring case: ..." is contains_any with a list of
  strings.
- A plain statement of a boolean fact ("the payee is new") is eq with the
  value true.
- "it is not the case that ..." wraps the group it covers in "not".

GROUPING
- "either A or B" is any[A, B].
- "both A and B" is all[A, B].
- "N things: A, B, C" is all[A, B, C].
- "all of these: A, B" is all[A, B].
- "any one of these: A, B" is any[A, B].
- "A and B and C" is all[A, B, C].
- "A or B" is any[A, B].

VALUE TYPES
- gt, gte, lt, lte take a whole number.
- eq and neq take the same type as the fact. A boolean fact takes true or
  false, never 0 or 1.
- in and not_in take an array. contains_any takes an array of strings.
- is_missing ignores the value; send null.

THE OUTCOME
- "decision" is one of {sorted(DECISIONS)}.
- "reason" is one of {sorted(REASON_CODES)}.
- "freeze" is true only when the text says to freeze the account.
- "stop" is true when the text says not to check any further rules.

Reply with the JSON object only.
"""


def _user_prompt(rule_id: str, text: str) -> str:
    return f"Rule id: {rule_id}\n\nRule text:\n{text}"


class LLMUnavailable(RuntimeError):
    """Raised when the LLM cannot be used at all."""


async def compile_with_llm(
    rule_id: str,
    text: str,
    timeout: float | None = None,
) -> dict[str, Any] | None:
    """Ask the model to compile one rule.

    Returns the raw JSON object, or None if the call failed or timed out.
    It never raises: the caller degrades to the deterministic parse.
    """
    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        return None

    try:
        from openai import AsyncOpenAI
    except ImportError:
        log.warning("openai package not installed; cannot use the LLM fallback")
        return None

    client = AsyncOpenAI(api_key=api_key)
    budget = TIMEOUT_SECONDS if timeout is None else timeout

    try:
        response = await asyncio.wait_for(
            client.chat.completions.create(
                model=MODEL,
                temperature=0,
                messages=[
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": _user_prompt(rule_id, text)},
                ],
                response_format={"type": "json_schema", "json_schema": SCHEMA},
            ),
            timeout=budget,
        )
    except asyncio.TimeoutError:
        log.warning("LLM compile timed out for rule %s", rule_id)
        return None
    except Exception as exc:  # network, auth, quota -- all non-fatal
        log.warning("LLM compile failed for rule %s: %s", rule_id, exc)
        return None

    try:
        content = response.choices[0].message.content
        return json.loads(content)
    except Exception as exc:
        log.warning("LLM compile returned unusable JSON for rule %s: %s", rule_id, exc)
        return None
