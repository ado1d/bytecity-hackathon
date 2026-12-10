"""The deterministic parser: rule text -> a condition tree.

A condition tree is one of:

    {"all": [ ... ]}      every child is true
    {"any": [ ... ]}      at least one child is true
    {"not": { ... }}       the child is false
    {"fact": ..., "op": ..., "value": ...}    a leaf

The tree the spec publishes for the sample night is::

    { "all": [
        { "fact": "f.mins_since_sim_swap", "op": "lte", "value": 60 },
        { "fact": "counterparty.is_new", "op": "eq", "value": true },
        { "any": [
            { "fact": "event.amount", "op": "gte", "value": 50000 },
            { "fact": "f.out_count_10m", "op": "gte", "value": 1 } ] } ] }

The parser is *total*: it never raises. Every piece of text it cannot
resolve becomes an undefined leaf, which reads as MISSING and therefore
evaluates false. That is what keeps 422 unreachable.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from .lexicon import (
    KEY_PHRASES,
    NEW_PAYEE_PHRASES,
    PATTERNS,
    FeaturePattern,
)
from .operators import _numeric_matches
from .splitter import (
    ON_TOP_OF,
    find_list_marker,
    is_masked,
    mask_operators,
    restore_mask,
    split_on_top_level,
    strip_lead,
)

#: The prefix that marks a keyword the table does not define.
UNDEFINED_PREFIX = "__undefined__:"

#: "it is not the case that ..." -- the `not` connective.
NOT_PHRASE = re.compile(r"\bit is not the case that\b", re.IGNORECASE)

#: "is missing or null"
IS_MISSING = re.compile(r"\bis missing or null\b", re.IGNORECASE)

#: "is one of" / "is none of"
IS_ONE_OF = re.compile(r"\bis one of\b", re.IGNORECASE)
IS_NONE_OF = re.compile(r"\bis none of\b", re.IGNORECASE)

#: "contains any of these, ignoring case: ..."
CONTAINS_ANY = re.compile(
    r"\bcontains any of these, ignoring case\s*:", re.IGNORECASE
)

#: "is not equal to" / "is something other than"
IS_NOT_EQUAL = re.compile(
    r"\b(?:is not equal to|is something other than)\b", re.IGNORECASE
)


@dataclass
class ParseResult:
    """What the deterministic parser produced for one rule."""

    #: The compiled condition tree, or None if nothing could be read.
    tree: dict[str, Any] | None
    #: The keywords the tree reads. This is the read-set for the response.
    keywords: set[str] = field(default_factory=set)
    #: Phrases we could not resolve. Logged so the lexicon can be patched.
    unresolved: list[str] = field(default_factory=list)
    #: True when every leaf resolved to a keyword the table defines.
    confident: bool = False


def _key_from_phrase(text: str) -> str | None:
    """Which key a phrase names: customer, account, card, device or payee."""
    lowered = text.lower()
    best: tuple[int, str] | None = None
    for key, phrases in KEY_PHRASES:
        for phrase in phrases:
            index = lowered.find(phrase)
            if index == -1:
                continue
            # Longest phrase wins, so "the same payee account" beats
            # "the same payee".
            if best is None or len(phrase) > best[0]:
                best = (len(phrase), key)
    return best[1] if best else None


def _match_feature(text: str) -> tuple[str, re.Match] | None:
    """Find the feature keyword a piece of text names.

    The patterns are tried in order, so the more particular ones come
    first. Each pattern may capture a ``minutes`` group, which selects the
    right window of a {N} family.

    When the window is not one the spec defines -- "in the 40 minutes",
    which is not a failed-login window -- the phrase names a feature that
    does not exist. We then stop and report an undefined keyword, rather
    than falling through to a less particular pattern that would match
    some *other* thing. A wrong fact is far worse than a missing one: it
    fires rules that should not fire.
    """
    for pattern in PATTERNS:
        match = re.search(pattern.pattern, text, re.IGNORECASE | re.DOTALL)
        if match is None:
            continue
        keyword = pattern.keyword
        minutes = match.groupdict().get("minutes")
        if minutes is not None:
            selected = _select_window(pattern.keyword, int(minutes))
            if selected is None:
                # The phrase names a feature family, but the window is not
                # one the spec defines. The feature does not exist.
                return f"{UNDEFINED_PREFIX}{text.strip()}", match
            keyword = selected
        return keyword, match
    return None


def _select_window(base: str, minutes: int) -> str | None:
    """Turn a family keyword plus a window into a concrete keyword.

    Returns None when the window is not one the spec defines, so the caller
    can treat the phrase as unresolved rather than inventing a feature.
    """
    from ..keywords import (
        FAILED_LOGIN_WINDOWS,
        OUT_COUNT_WINDOWS,
        OUT_SUM_WINDOWS,
    )

    if base.startswith("f.failed_logins_"):
        return f"f.failed_logins_{minutes}m" if minutes in FAILED_LOGIN_WINDOWS else None
    if base.startswith("f.out_count_"):
        return f"f.out_count_{minutes}m" if minutes in OUT_COUNT_WINDOWS else None
    if base.startswith("f.out_sum_"):
        return f"f.out_sum_{minutes}m" if minutes in OUT_SUM_WINDOWS else None
    if base.startswith("f.failed_"):
        return "f.failed_25m" if minutes == 25 else None
    return None


def _keyword_position(text: str, keyword: str) -> int:
    """Where in the text the keyword's phrase appears, or -1.

    The keyword name itself is never in the text -- the desk names things
    by meaning. So we look for a fragment of the keyword that shares a word
    with the phrase: "f.mins_since_sim_swap" -> "sim", "event.amount" ->
    "amount".
    """
    lowered = text.lower()
    for fragment in _keyword_fragments(keyword):
        index = lowered.find(fragment)
        if index != -1:
            return index
    return -1


def _keyword_fragments(keyword: str) -> list[str]:
    """Fragments of a keyword that might appear in the rule text."""
    parts = [p for p in keyword.split(".") if p]
    out: list[str] = []
    for part in parts:
        if part.startswith("f_") or part.startswith("f."):
            continue
        for word in part.split("_"):
            if len(word) >= 4 and word not in ("mins", "since", "last", "new"):
                out.append(word)
    out.sort(key=len, reverse=True)
    return out


def _leaf_for_keyword(keyword: str, text: str) -> dict[str, Any] | None:
    """Build the leaf for a matched keyword.

    The operator and value come from the phrase around the keyword. When the
    phrase has no explicit comparison, the leaf gets ``eq`` against the
    keyword's natural value -- for a boolean fact that is ``true``, which is
    what "the payee is new" means.
    """
    lowered = text.lower()

    # -- explicit list operators ---------------------------------------
    if IS_ONE_OF.search(lowered) or IS_NONE_OF.search(lowered):
        op = "not_in" if IS_NONE_OF.search(lowered) else "in"
        body = text[max(IS_ONE_OF.search(lowered), IS_NONE_OF.search(lowered)).end() :]
        values = _parse_list(body)
        return {"fact": keyword, "op": op, "value": values}

    if CONTAINS_ANY.search(lowered):
        body = text[CONTAINS_ANY.search(lowered).end() :]
        return {"fact": keyword, "op": "contains_any", "value": _parse_list(body)}

    if IS_MISSING.search(lowered):
        return {"fact": keyword, "op": "is_missing", "value": None}

    if IS_NOT_EQUAL.search(lowered):
        value = _value_after(text, IS_NOT_EQUAL.search(lowered).end())
        return {"fact": keyword, "op": "neq", "value": value}

    # -- numeric comparison --------------------------------------------
    matches = _numeric_matches(text)
    if matches:
        # The comparison nearest the keyword wins. The keyword's *phrase* is
        # often not in the text at all -- "the amount" is said as "the
        # amount", but "f.out_count_10m" is said as "the account has already
        # sent 1 or more outgoing payments" -- so when the keyword is not
        # present we take the only comparison there is.
        position = _keyword_position(text, keyword)
        if position == -1:
            best = matches[0]
        else:
            best = min(matches, key=lambda m: abs(m.start - position))
        return {"fact": keyword, "op": best.op, "value": best.value}

    # -- equality, with the natural value of the fact --------------------
    natural = _natural_value(keyword, text)
    if natural is not _NO_VALUE:
        return {"fact": keyword, "op": "eq", "value": natural}

    return {"fact": keyword, "op": "eq", "value": None}


#: Sentinel for "we could not infer a value".
_NO_VALUE = object()


def _natural_value(keyword: str, text: str) -> Any:
    """The value a phrase implies when it states no comparison.

    Booleans are the common case: "the payee is new", "the transaction
    succeeded". Numbers and strings are read from the phrase itself.
    """
    lowered = text.lower()
    if keyword == "counterparty.is_new":
        if any(p.lower() in lowered for p in NEW_PAYEE_PHRASES):
            return True
        return _NO_VALUE
    if keyword in ("txn.geo_is_home",):
        if "home" in lowered:
            return True
        return _NO_VALUE
    if keyword == "event.success":
        if "succeed" in lowered or "successful" in lowered:
            return True
        if "fail" in lowered:
            return False
        return _NO_VALUE
    if keyword == "counterparty.confirmed_fraud":
        if "fraudster" in lowered or "confirmed fraud" in lowered:
            return True
        return _NO_VALUE
    return _NO_VALUE


def _parse_list(body: str) -> list[Any]:
    """Parse a list body: quoted literals first, then bare ones."""
    values: list[Any] = []
    for match in re.finditer(r'"([^"]*)"', body):
        values.append(match.group(1))
    remainder = re.sub(r'"[^"]*"', "", body)
    for part in re.split(r",|;|\band\b", remainder):
        part = part.strip().strip(".").strip()
        if not part:
            continue
        if re.fullmatch(r"-?\d+", part):
            values.append(int(part))
        else:
            values.append(part)
    return values


def _value_after(text: str, index: int) -> Any:
    """Read the value that follows a comparison phrase."""
    tail = text[index:].strip()
    if not tail:
        return None
    match = re.match(r'("([^"]*)")|(-?\d+)|(\S+)', tail)
    if match is None:
        return None
    if match.group(2) is not None:
        return match.group(2)
    if match.group(3) is not None:
        return int(match.group(3))
    return match.group(4)


# ------------------------------------------------------------ tree building


def _is_word_start(body: str, index: int) -> bool:
    """Whether a position starts a word (not the tail of one)."""
    if index == 0:
        return True
    return not (body[index - 1].isalnum() or body[index - 1] == "_")


def _find_top_level_separators(body: str) -> list[tuple[int, str]]:
    """Find the depth-0 bare "and" / "or" that separate clauses.

    An "or" that belongs to an "either ... or ..." phrase, and an "and"
    that belongs to a "both ... and ..." phrase, are *part* of the marker
    rather than separators between clauses. The spec says the desk never
    writes a bare "A and B or C", so a marker always pairs with the
    connective that follows it.

    Returns a list of (position, connective) pairs, in order.
    """
    lowered = body.lower()
    positions: list[tuple[int, str]] = []
    # The markers that are still waiting for their connective.
    pending: list[str] = []
    depth = 0
    index = 0

    while index < len(body):
        char = body[index]
        if char in "([{":
            depth += 1
        elif char in ")]}":
            depth = max(0, depth - 1)
        elif depth == 0:
            if lowered.startswith("either ", index) and _is_word_start(body, index):
                pending.append("either")
                index += len("either ")
                continue
            if lowered.startswith("both ", index) and _is_word_start(body, index):
                pending.append("both")
                index += len("both ")
                continue
            if lowered.startswith(" or ", index):
                if pending:
                    # The connective belongs to the marker that opened it.
                    pending.pop()
                else:
                    positions.append((index, "or"))
                index += len(" or ")
                continue
            if lowered.startswith(" and ", index):
                if pending:
                    pending.pop()
                else:
                    positions.append((index, "and"))
                index += len(" and ")
                continue
        index += 1

    return positions


def _split_at(text: str, connective: str) -> list[str]:
    """Split ``text`` at its depth-0 occurrences of a connective.

    The split respects the markers: the "or" of an "either ... or ..." is
    not a separator, so it never splits the text in two.
    """
    masked = mask_operators(text)
    body = masked.masked
    positions = [
        pos for pos, name in _find_top_level_separators(body) if name == connective
    ]
    if not positions:
        return [text]

    parts: list[str] = []
    previous = 0
    for pos in positions:
        parts.append(masked.restore(body[previous:pos]))
        previous = pos + len(connective) + 2
    parts.append(masked.restore(body[previous:]))
    return [p.strip() for p in parts if p.strip()]


def _split_clause(text: str) -> tuple[str, str]:
    """Split a clause into its left part and the connective that follows.

    The connectives are tried in precedence order. A bare "and" binds
    looser than a bare "or", so it is the top-level separator; the
    explicit markers bind tightest, so they are looked for last, inside
    whatever the looser split left behind.
    """
    masked = mask_operators(text)

    # 1. list markers: "three things: ...", "all of these: ..."
    #    A list marker *encloses* everything after it, so it has to be found
    #    before any marker inside the list -- otherwise "three things: A,
    #    and either B or C" would split at "either" and lose the list.
    kind, rest = find_list_marker(masked.masked)
    if kind is not None:
        return f"list:{kind}", rest

    # 2. a bare "and" or "or" at the top level. The loosest one present
    #    is the separator, because a looser connective sits higher in the
    #    tree and a tighter one is grouped deeper.
    separators = _find_top_level_separators(masked.masked)
    if separators:
        for connective in ("and", "or"):
            if any(name == connective for _pos, name in separators):
                return connective, text

    # 3. explicit markers: "either A or B", "both A and B"
    #    The marker may sit at the very start of the clause, so its
    #    presence is checked rather than the number of parts a split
    #    would give.
    for marker in ("either", "both"):
        if _has_marker(masked.masked, marker):
            return marker, text

    return "", text


def _has_marker(body: str, marker: str) -> bool:
    """Whether the text carries the marker at the start of a word."""
    lowered = body.lower()
    index = lowered.find(marker)
    while index != -1:
        after = index + len(marker)
        if _is_word_start(body, index) and (
            after >= len(body) or not (body[after].isalnum() or body[after] == "_")
        ):
            return True
        index = lowered.find(marker, index + 1)
    return False


def _flatten_all(trees: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Flatten nested ``all`` groups.

    "A, and B, and on top of both of those C" means all three hold. The
    parser builds it as all[all[A, B], C] because "on top of both of those"
    is a suffix connective; but the spec's published tree is a flat all[A, B, C].
    Flattening an ``all`` inside an ``all`` is therefore always safe and
    always matches the spec.
    """
    out: list[dict[str, Any]] = []
    for tree in trees:
        if isinstance(tree, dict) and set(tree.keys()) == {"all"}:
            out.extend(_flatten_all(tree["all"]))
        else:
            out.append(tree)
    return out


def _after_marker(text: str, marker: str) -> str:
    """The text after the first occurrence of ``marker``.

    If the marker is not there -- which can happen when the marker was
    consumed while splitting -- the whole text is returned.
    """
    masked = mask_operators(text)
    index = masked.masked.lower().find(marker)
    if index == -1:
        return text
    return masked.restore(masked.masked[index + len(marker) :])


def _after_list_marker(text: str) -> str:
    """The text after a list marker, e.g. after "three things:"."""
    masked = mask_operators(text)
    kind, rest = find_list_marker(masked.masked)
    if kind is None:
        return text
    return masked.restore(rest)


def _build_group(text: str, connective: str) -> dict[str, Any]:
    """Build the tree for a group of clauses joined by one connective."""
    if connective == "either":
        # "either A or B" -> any[A, B]
        body = _after_marker(text, "either")
        parts = _split_at(body, "or")
        return {"any": [_build_tree(p) for p in parts] if parts else []}
    if connective == "both":
        body = _after_marker(text, "both")
        parts = _split_at(body, "and")
        return {"all": _flatten_all([_build_tree(p) for p in parts]) if parts else []}
    if connective.startswith("list:"):
        kind = connective.split(":", 1)[1]
        # The list body is what follows the marker; anything before it is
        # the connective's own preamble.
        body = _after_list_marker(text)
        parts = _split_list_items(body)
        trees = [_build_tree(p) for p in parts]
        if kind == "all":
            return {"all": trees}
        if kind == "any":
            return {"any": trees}
        # "N things:" -- N conditions that all hold.
        return {"all": _flatten_all(trees)}
    if connective == "or":
        parts = _split_at(text, "or")
        return {"any": [_build_tree(p) for p in parts]}
    if connective == "and":
        parts = _split_at(text, "and")
        return {"all": _flatten_all([_build_tree(p) for p in parts])}
    return _build_tree(text)


#: What may follow a comma and start a new list item.
_STARTS_NEW_ITEM = re.compile(
    r"\s*(?:and|or|either|both|the|this|that|it|they|"
    r"\their|his|her|there|one|two|three|four|five)\b",
    re.IGNORECASE,
)


def _masked_text(text: str) -> str:
    """Mask the operator phrases in ``text`` unless it is already masked."""
    if is_masked(text):
        return text
    return mask_operators(text).masked


def _restore_mask(text: str) -> str:
    """Put the operator phrases back into a masked fragment."""
    return restore_mask(text)


def _split_list_items(text: str) -> list[str]:
    """Split a list body into its items.

    A list body is a set of conditions separated by commas. But a comma also
    ends a *clause* inside an item -- "the customer's latest SIM swap was 60
    minutes ago or less, it's a transfer to a payee..." is one item with two
    clauses -- so a plain comma split would break the item in half.

    The way out is that an item ends at a comma only when what follows
    starts a *new* item. In the desk's wording a new item starts with a
    connective ("and", "or", "either", "both") or with a subject phrase. We
    therefore split on a comma only when the text after it begins with one of
    those, and otherwise keep the comma.
    """
    # The text may already carry mask sentinels from an outer split, so we
    # must not mask it again -- masking a sentinel is a no-op, but
    # restoring is not: the sentinels must survive into the items.
    masked = _masked_text(text)
    parts: list[str] = []
    current: list[str] = []
    depth = 0
    in_quote = False
    index = 0
    lowered = masked.lower()

    while index < len(masked):
        char = masked[index]
        if char == '"':
            in_quote = not in_quote
        if not in_quote:
            if char in "([{":
                depth += 1
            elif char in ")]}":
                depth = max(0, depth - 1)
            elif char == "," and depth == 0:
                # Does a new item start here?
                tail = lowered[index + 1 :]
                if _STARTS_NEW_ITEM.match(tail):
                    parts.append("".join(current).strip())
                    current = []
                    index += 1
                    continue
        current.append(char)
        index += 1

    parts.append("".join(current).strip())
    return [_restore_mask(p) for p in parts if p.strip()]


def _build_tree(text: str) -> dict[str, Any]:
    """Build the tree for one clause.

    The order of operations matters:

    1. "on top of both of those" -- a *suffix* connective. It binds the
       right-hand clause to the group built so far, so it is handled before
       the general "and" split. Otherwise the nested "any" gets flattened.
    2. "it is not the case that ..." -- said once over the whole group it
       covers.
    3. The connective precedence.
    4. The leaf itself.
    """
    text = text.strip()
    if not text:
        return _undefined_leaf("")

    # -- 1. the suffix connective ---------------------------------------
    top_match = ON_TOP_OF.search(text)
    if top_match is not None:
        left = text[: top_match.start()].strip()
        right = text[top_match.end() :].strip()
        # "on top of both of those" means the right clause must hold *in
        # addition to* everything so far, so it joins the group with "and".
        # But if the right side is an "either ... or ...", it stays a nested
        # "any" inside the "all" -- which is what the spec's example shows.
        return {"all": _flatten_all([_build_tree(left), _build_tree(right)])}

    # -- 2. "it is not the case that ..." --------------------------------
    not_match = NOT_PHRASE.search(text)
    if not_match is not None:
        inner = text[not_match.end() :].strip()
        return {"not": _build_tree(inner)}

    # -- 3. the connective ------------------------------------------------
    connective, body = _split_clause(text)
    if connective:
        return _build_group(body if connective != "" else text, connective)

    # -- 4. the leaf -------------------------------------------------------
    return _build_leaf(text)


def _undefined_leaf(raw: str) -> dict[str, Any]:
    """A leaf naming something the keyword table does not define.

    It reads as MISSING, so it evaluates false -- which is exactly what an
    undefined concept should do. It never raises and never causes a 422.
    """
    return {"fact": f"{UNDEFINED_PREFIX}{raw.strip()}", "op": "eq", "value": None}


def _build_leaf(text: str) -> dict[str, Any]:
    """Build the leaf for a clause with no connective."""
    matched = _match_feature(text)
    if matched is None:
        return _undefined_leaf(text)

    keyword, _match = matched
    from ..keywords import ALL_FACT_KEYWORDS

    if keyword not in ALL_FACT_KEYWORDS:
        return _undefined_leaf(keyword)

    leaf = _leaf_for_keyword(keyword, text)
    if leaf is None:
        return _undefined_leaf(keyword)
    return leaf


def _collect_keywords(node: Any, into: set[str]) -> None:
    """Walk a tree and collect the keywords it reads."""
    if not isinstance(node, dict):
        return
    if "fact" in node:
        fact = node.get("fact")
        if isinstance(fact, str):
            into.add(fact)
        return
    for key in ("all", "any"):
        for child in node.get(key, []) or []:
            _collect_keywords(child, into)
    if "not" in node:
        _collect_keywords(node["not"], into)


def _is_defined(keyword: str) -> bool:
    from ..keywords import ALL_FACT_KEYWORDS

    return keyword in ALL_FACT_KEYWORDS


def parse_condition(text: str) -> ParseResult:
    """Parse a rule's condition text into a tree.

    The condition text is the rule text minus its outcome. This function
    never raises: unresolvable text becomes an undefined leaf, which reads
    as MISSING.
    """
    from .outcome import extract_outcome

    body = _strip_outcome(text)
    body = strip_lead(body)
    body = body.rstrip(" .")
    # A trailing "then" belongs to the outcome, not the condition.
    body = re.sub(r"\bthen\b\s*$", "", body, flags=re.IGNORECASE).strip()

    if not body:
        return ParseResult(tree=None, keywords=set(), confident=False)

    tree = _build_tree(body)
    keywords: set[str] = set()
    _collect_keywords(tree, keywords)

    unresolved = [k for k in keywords if not _is_defined(k)]

    # The parser is confident when every leaf resolved to a defined keyword.
    confident = bool(keywords) and not unresolved

    return ParseResult(
        tree=tree,
        keywords=keywords,
        unresolved=sorted(unresolved),
        confident=confident,
    )


def _strip_outcome(text: str) -> str:
    """Cut the outcome out of the rule text, wherever it sits.

    The outcome may come first ("Decline it as an account takeover ... when
    ...") or last ("... then decline it as an account takeover"). So we
    remove the outcome phrases themselves rather than cutting the text at a
    boundary, and keep whatever is left.
    """
    from .outcome import (
        CONTINUE_PHRASES,
        DECISION_PHRASES,
        FREEZE_PHRASES,
        NO_REASON_PHRASES,
        REASON_PHRASES,
        STOP_PHRASES,
    )

    phrases: list[str] = []
    for _name, group in DECISION_PHRASES:
        phrases.extend(group)
    for _name, group in REASON_PHRASES:
        # The reason is said as "as an account takeover", but a rule may
        # drop the article ("as account takeover"). Both are the outcome,
        # so both must come out -- otherwise the leftover "account" is read
        # as the event's account id.
        for phrase in group:
            phrases.append(phrase)
            if phrase.startswith("as an "):
                phrases.append("as " + phrase[len("as an "):])
    phrases.extend(NO_REASON_PHRASES)
    phrases.extend(FREEZE_PHRASES)
    phrases.extend(STOP_PHRASES)
    phrases.extend(CONTINUE_PHRASES)

    # Longest first, so "as an account takeover" is removed before a shorter
    # phrase that starts in the same place.
    out = text
    for phrase in sorted(set(phrases), key=len, reverse=True):
        out = re.sub(re.escape(phrase), " ", out, flags=re.IGNORECASE)

    # The glue around the outcome belongs to it too. "hold it for the
    # analysts" leaves "for the analysts" behind, and the outcome's
    # commas leave stray connectives with nothing after them.
    out = re.sub(r"for the analysts", " ", out, flags=re.IGNORECASE)
    # "then" introduces the outcome; "once that matches" closes it; "when"
    # and "come together" introduce the list of conditions.
    out = re.sub(r"\bthen\b", " ", out, flags=re.IGNORECASE)
    out = re.sub(r"\bonce that matches\b", " ", out, flags=re.IGNORECASE)
    out = re.sub(r"\bwhen\b", " ", out, flags=re.IGNORECASE)
    out = re.sub(r"\bcome together\b", " ", out, flags=re.IGNORECASE)
    # Drop the sentence end, so a dangling connective becomes visible.
    out = re.sub(r"[.;]", " ", out)
    # Collapse the empty comma slots the outcome leaves behind.
    out = re.sub(r"(?:,\s*)+", ", ", out)
    out = re.sub(r"\s*,\s*", ", ", out)
    out = re.sub(r"\s+", " ", out)
    # A connective with nothing after it is not a condition: the
    # outcome was said after it, so the clause it joined is gone.
    out = re.sub(r"(?:^|[,;])\s*(?:and|or)\s*$", "", out, flags=re.IGNORECASE)
    out = re.sub(r"([,;])\s*(?:and|or)\s*(?=,)", r"\1", out, flags=re.IGNORECASE)
    out = re.sub(r"\s*,\s*", ", ", out)
    out = re.sub(r"\s+", " ", out)
    out = re.sub(r"(?:^|[,;])\s*(?:and|or)\s*$", "", out, flags=re.IGNORECASE)
    out = re.sub(r"\s*,\s*", ", ", out)
    out = re.sub(r"\s+", " ", out)
    return out.strip(" ,.;")
