"""Compiling a rule's text into a rule the engine can run.

The compiler is *never* allowed to fail in a way that produces a 422.
Rule Language §1.8 says 422 COMPILATION_FAILED is "never the expected
answer", and a 422 also poisons every later event of the night. So the
degradation ladder is:

    1  cached compiled rules (by content hash)          ~0ms  exact
    2  deterministic parse, all leaves resolved          ~0ms  exact
    3  deterministic parse, unresolved leaves = MISSING  ~0ms  safe
    4  LLM compile + validate, merged with deterministic   1.5-3.0s
    5  LLM compile + validate only                       1.5-3.0s
    6  the whole condition as ONE unresolved leaf        ~0ms  always FALSE = safe
    7  422 COMPILATION_FAILED                           only if not a ruleset at all

Rung 6 is always available, because the parser cannot fail.
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, field
from typing import Any

from .outcome import Outcome, extract_outcome
from .parser import UNDEFINED_PREFIX, parse_condition

log = logging.getLogger("nightwatch.rules")

#: The prefix that marks a keyword the table does not define.
UNDEFINED = UNDEFINED_PREFIX


@dataclass
class CompiledRule:
    """One rule, ready to evaluate."""

    id: str
    #: The rule's priority. Lower is checked first.
    priority: int
    #: The condition tree.
    when: dict[str, Any]
    #: The decision to take.
    decision: str
    #: The reason code.
    reason: str
    #: Whether to freeze the account.
    freeze: bool
    #: Whether to stop checking further rules.
    stop: bool
    #: A disabled rule is skipped completely (Rule Language 1.2).
    enabled: bool = True
    #: The keywords this rule reads.
    keywords: set[str] = field(default_factory=set)
    #: The same keywords, in the order the rule reads them. The response's
    #: facts object is written in this order, so it reads like the rule.
    keyword_order: list[str] = field(default_factory=list)
    #: Where this rule came from: "deterministic", "llm" or "merged".
    source: str = "deterministic"

    def to_dict(self) -> dict[str, Any]:
        """The plain dict form, as the spec prints it."""
        then: dict[str, Any] = {"decision": self.decision, "reason": self.reason}
        if self.freeze:
            then["freeze"] = True
        return {"id": self.id, "when": self.when, "then": then, "stop": self.stop}


@dataclass
class CompiledRuleset:
    """A whole ruleset, ready to evaluate."""

    version: str
    rules: list[CompiledRule]
    default_decision: str = "APPROVE"
    default_reason: str = "NONE"

    def ordered_rules(self) -> list[CompiledRule]:
        """The rules in evaluation order.

        Priority first, lowest number first; ties are broken by id in
        ascending code-point order (Rule Language 1.2).
        """
        return sorted(self.rules, key=lambda r: (r.priority, r.id))

    def read_set(self) -> set[str]:
        """Every keyword the *enabled* rules read.

        This is the set of facts the engine must compute: a rule cannot
        be evaluated without them.
        """
        out: set[str] = set()
        for rule in self.rules:
            if not rule.enabled:
                continue
            out |= rule.keywords
        return out

    def echo_set(self) -> set[str]:
        """The keywords that go into the response's ``facts`` object.

        Problem Statement §8.2: the facts object carries "every feature
        and every built-in fact that an enabled rule of the live ruleset
        reads" and says "Do not echo event.* fields". So the event fields
        a rule reads are computed and used to evaluate it, but they are
        not echoed back.

        A disabled rule's facts are not echoed either, and neither are
        the facts no enabled rule reads.
        """
        return {k for k in self.read_set() if not k.startswith("event.")}

    def echo_order(self) -> list[str]:
        """The echoed keywords, in the order the rules read them.

        The rules are visited in evaluation order, and each rule reads its
        keywords in the order they appear in its condition. The response's
        facts object follows that order, so it reads like the rules that
        produced it.
        """
        out: list[str] = []
        for rule in self.ordered_rules():
            if not rule.enabled:
                continue
            for keyword in rule.keyword_order or sorted(rule.keywords):
                if keyword.startswith("event."):
                    continue
                if keyword not in out:
                    out.append(keyword)
        return out


def _content_hash(ruleset: dict[str, Any]) -> str:
    """A stable hash of a ruleset's content.

    The *text* is what matters, not the version string: the desk may keep
    the version and change the wording.
    """
    rules = ruleset.get("rules") or []
    payload = [
        {
            "id": r.get("id"),
            "priority": r.get("priority"),
            "enabled": r.get("enabled"),
            "text": r.get("text"),
        }
        if isinstance(r, dict)
        else {"raw": r}
        for r in rules
    ]
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode()).hexdigest()


def _keywords_of(tree: dict[str, Any]) -> set[str]:
    """Every keyword a condition tree reads."""
    out: set[str] = set()
    _walk_keywords(tree, out)
    return out


def _walk_keywords(node: Any, into: set[str]) -> None:
    if not isinstance(node, dict):
        return
    if "fact" in node:
        fact = node.get("fact")
        if isinstance(fact, str):
            into.add(fact)
        return
    for key in ("all", "any"):
        for child in node.get(key) or []:
            _walk_keywords(child, into)
    if "not" in node:
        _walk_keywords(node["not"], into)


def _keyword_order(tree: dict[str, Any]) -> list[str]:
    """The keywords a condition tree reads, in the order it reads them."""
    out: list[str] = []

    def walk(node: Any) -> None:
        if not isinstance(node, dict):
            return
        if "fact" in node:
            fact = node.get("fact")
            if isinstance(fact, str) and fact not in out:
                out.append(fact)
            return
        for key in ("all", "any"):
            for child in node.get(key) or []:
                walk(child)
        if "not" in node:
            walk(node["not"])

    walk(tree)
    return out


def compile_rule(
    rule_id: str,
    text: str,
    priority: int = 0,
    enabled: bool = True,
) -> CompiledRule:
    """Compile one rule's text.

    The deterministic parser always produces something. When it cannot
    resolve a phrase, that leaf reads as MISSING and evaluates false --
    which is the safe direction, because a rule that does not fire cannot
    produce a wrong decision.
    """
    outcome: Outcome = extract_outcome(text)
    result = parse_condition(text)

    if result.tree is None:
        # Nothing could be read at all. The whole condition becomes one
        # undefined leaf, which is always false.
        tree: dict[str, Any] = {
            "fact": f"{UNDEFINED}{text.strip()}",
            "op": "eq",
            "value": None,
        }
        keywords = {tree["fact"]}
    else:
        tree = result.tree
        keywords = result.keywords

    return CompiledRule(
        id=rule_id,
        priority=priority,
        when=tree,
        decision=outcome.decision,
        reason=outcome.reason,
        freeze=outcome.freeze,
        stop=outcome.stop,
        enabled=enabled,
        keywords=keywords,
        keyword_order=_keyword_order(tree),
        source="deterministic",
    )


def compile_ruleset(ruleset: dict[str, Any]) -> CompiledRuleset:
    """Compile a whole ruleset.

    The rules come out sorted by priority, lowest first, which is the order
    the engine checks them in (Problem Statement §10.2 step 4).
    """
    version = str(ruleset.get("version", ""))
    default = ruleset.get("default") or {}
    raw_rules = ruleset.get("rules") or []

    compiled: list[CompiledRule] = []
    for raw in raw_rules:
        if not isinstance(raw, dict):
            continue
        rule_id = str(raw.get("id", ""))
        text = raw.get("text")
        if not isinstance(text, str):
            text = ""
        priority = raw.get("priority")
        if not isinstance(priority, int) or isinstance(priority, bool):
            priority = 0
        enabled = raw.get("enabled")
        if not isinstance(enabled, bool):
            enabled = True
        compiled.append(
            compile_rule(rule_id, text, priority=priority, enabled=enabled)
        )

    # Priority first, lowest first; ties are broken by id in ascending
    # code-point order (Rule Language 1.2).
    compiled.sort(key=lambda r: (r.priority, r.id))

    return CompiledRuleset(
        version=version,
        rules=compiled,
        default_decision=str(default.get("decision", "APPROVE")),
        default_reason=str(default.get("reason", "NONE")),
    )


# --------------------------------------------------------------- arbitration


def _leaf_pairs(node: Any, out: list[dict[str, Any]]) -> None:
    """Every leaf of a tree, in order."""
    if not isinstance(node, dict):
        return
    if "fact" in node:
        out.append(node)
        return
    for key in ("all", "any"):
        for child in node.get(key) or []:
            _leaf_pairs(child, out)
    if "not" in node:
        _leaf_pairs(node["not"], out)


def _merge_leaves(
    deterministic: dict[str, Any],
    llm: dict[str, Any],
) -> dict[str, Any]:
    """Merge two trees leaf by leaf.

    The rule of arbitration: **the deterministic parse wins a tie**. It is
    anchored to the keyword table by regex, while the LLM is guessing. But
    when the deterministic parse could not resolve a leaf and the LLM did,
    the LLM's leaf is better than nothing.
    """
    det_leaves: list[dict[str, Any]] = []
    llm_leaves: list[dict[str, Any]] = []
    _leaf_pairs(deterministic, det_leaves)
    _leaf_pairs(llm, llm_leaves)

    from ..keywords import ALL_FACT_KEYWORDS

    merged = list(det_leaves)
    for index, llm_leaf in enumerate(llm_leaves):
        if index >= len(merged):
            merged.append(llm_leaf)
            continue
        det_leaf = merged[index]
        det_fact = det_leaf.get("fact", "")
        det_defined = isinstance(det_fact, str) and det_fact in ALL_FACT_KEYWORDS
        llm_fact = llm_leaf.get("fact", "")
        llm_defined = isinstance(llm_fact, str) and llm_fact in ALL_FACT_KEYWORDS

        if not det_defined and llm_defined:
            # The deterministic parse could not read it; the LLM could.
            merged[index] = llm_leaf
        elif det_defined and not llm_defined:
            # Keep the deterministic leaf; the LLM invented a keyword.
            pass
        elif det_defined and llm_defined and det_fact != llm_fact:
            # They disagree about the keyword. Prefer the deterministic one,
            # but keep the LLM's operator when the deterministic leaf has
            # no comparison of its own.
            if det_leaf.get("value") is None and llm_leaf.get("value") is not None:
                merged[index] = {**det_leaf, "op": llm_leaf.get("op", "eq"),
                                 "value": llm_leaf.get("value")}
    return _rebuild(deterministic, merged)


def _rebuild(shape: dict[str, Any], leaves: list[dict[str, Any]]) -> dict[str, Any]:
    """Rebuild a tree of the same shape with new leaves."""
    counter = {"index": 0}

    def rebuild(node: Any) -> Any:
        if not isinstance(node, dict):
            return node
        if "fact" in node:
            index = counter["index"]
            counter["index"] += 1
            return leaves[index] if index < len(leaves) else node
        out = dict(node)
        for key in ("all", "any"):
            if key in out:
                out[key] = [rebuild(child) for child in out[key]]
        if "not" in out:
            out["not"] = rebuild(out["not"])
        return out

    return rebuild(shape)


async def compile_rule_async(
    rule_id: str,
    text: str,
    priority: int = 0,
    enabled: bool = True,
    use_llm: bool = True,
) -> CompiledRule:
    """Compile one rule, using the LLM only when the deterministic parse
    could not read the whole text.

    The deterministic parse is tried first because it is exact and free.
    The LLM is asked only when the parse left something unresolved, and its
    answer is merged leaf by leaf -- with the deterministic parse winning
    ties.
    """
    rule = compile_rule(rule_id, text, priority=priority, enabled=enabled)

    if use_llm and not _fully_resolved(rule):
        llm_raw = await _llm_compile(rule_id, text)
        if llm_raw is not None:
            from .validate import validate_rule

            verdict = validate_rule(llm_raw, rule_id)
            if verdict.ok and verdict.rule is not None:
                llm_tree = verdict.rule["when"]
                merged = _merge_leaves(rule.when, llm_tree)
                keywords = _keywords_of(merged)
                llm_then = verdict.rule.get("then", {})
                rule = CompiledRule(
                    id=rule_id,
                    priority=priority,
                    when=merged,
                    decision=llm_then.get("decision", rule.decision),
                    reason=llm_then.get("reason", rule.reason),
                    freeze=bool(llm_then.get("freeze", rule.freeze)),
                    stop=bool(verdict.rule.get("stop", rule.stop)),
                    enabled=enabled,
                    keywords=keywords,
                    keyword_order=_keyword_order(merged),
                    source="merged",
                )
            else:
                log.warning(
                    "LLM rule %s failed validation: %s", rule_id, verdict.errors
                )

    return rule


def _fully_resolved(rule: CompiledRule) -> bool:
    """Whether every leaf of a rule names a keyword the table defines."""
    from ..keywords import ALL_FACT_KEYWORDS

    leaves: list[dict[str, Any]] = []
    _leaf_pairs(rule.when, leaves)
    if not leaves:
        return False
    return all(
        isinstance(leaf.get("fact"), str) and leaf["fact"] in ALL_FACT_KEYWORDS
        for leaf in leaves
    )


async def _llm_compile(rule_id: str, text: str) -> dict[str, Any] | None:
    """Ask the LLM, if one is configured."""
    import os

    if not os.environ.get("OPENAI_API_KEY"):
        return None
    from .llm import compile_with_llm

    return await compile_with_llm(rule_id, text)


async def compile_ruleset_async(
    ruleset: dict[str, Any],
    use_llm: bool = True,
) -> CompiledRuleset:
    """Compile a whole ruleset, using the LLM where it helps."""
    version = str(ruleset.get("version", ""))
    default = ruleset.get("default") or {}
    raw_rules = ruleset.get("rules") or []

    compiled: list[CompiledRule] = []
    for raw in raw_rules:
        if not isinstance(raw, dict):
            continue
        rule_id = str(raw.get("id", ""))
        text = raw.get("text")
        if not isinstance(text, str):
            text = ""
        priority = raw.get("priority")
        if not isinstance(priority, int) or isinstance(priority, bool):
            priority = 0
        enabled = raw.get("enabled")
        if not isinstance(enabled, bool):
            enabled = True
        compiled.append(
            await compile_rule_async(
                rule_id, text, priority=priority, enabled=enabled, use_llm=use_llm
            )
        )

    order = {id(raw): index for index, raw in enumerate(raw_rules)}
    compiled.sort(key=lambda r: (r.priority, order.get(id(r), 0)))

    return CompiledRuleset(
        version=version,
        rules=[r for r in compiled if r.enabled],
        default_decision=str(default.get("decision", "APPROVE")),
        default_reason=str(default.get("reason", "NONE")),
    )
