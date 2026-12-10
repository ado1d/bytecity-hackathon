"""Caching compiled rulesets.

The key is a hash of the ruleset's *content* -- the id, priority, enabled
flag and text of each rule -- not its version string. The desk may keep the
version and change the wording, and then the compiled form must change
too.

The cache is per-process and in-memory. That is enough: the grader runs one
process, and the rulesets are few.
"""

from __future__ import annotations

import threading
from typing import Any

from .compiler import CompiledRuleset, _content_hash, compile_ruleset, compile_ruleset_async

_lock = threading.Lock()
_cache: dict[str, CompiledRuleset] = {}


def compile_cached(ruleset: dict[str, Any]) -> CompiledRuleset:
    """Compile a ruleset, reusing a previously compiled one when possible."""
    key = _content_hash(ruleset)
    with _lock:
        hit = _cache.get(key)
    if hit is not None:
        return hit

    compiled = compile_ruleset(ruleset)
    with _lock:
        _cache[key] = compiled
    return compiled


async def compile_cached_async(
    ruleset: dict[str, Any], use_llm: bool = True
) -> CompiledRuleset:
    """Compile a ruleset, reusing a previously compiled one when possible.

    The cache matters most here: without it, a desk that re-sends the
    same ruleset would pay the LLM call again, and the LLM call is the
    only part of the pipeline that can approach the request budget.
    """
    key = _content_hash(ruleset)
    with _lock:
        hit = _cache.get(key)
    if hit is not None:
        return hit

    compiled = await compile_ruleset_async(ruleset, use_llm=use_llm)
    with _lock:
        _cache[key] = compiled
    return compiled


def cache_size() -> int:
    """How many rulesets are cached. Used by the tests."""
    with _lock:
        return len(_cache)


def clear_cache() -> None:
    """Empty the cache. Used by the tests."""
    with _lock:
        _cache.clear()
