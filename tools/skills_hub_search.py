"""Skills Hub discovery: the centralized Hermes index fetch (cached, revalidated
with ``If-None-Match``, stale-fallback), the source router, and parallel/unified
search across source adapters.

Hub state (cache dir, ``TapsManager``) is read from ``tools/skills_hub.py`` at call time.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

import httpx

from tools.skills_hub_clawhub import ClawHubSource
from tools.skills_hub_github import GitHubAuth, GitHubSource, _filter_results_by_provider, _provider_filter_of
from tools.skills_hub_models import SkillMeta, SkillSource, TRUST_RANK, _dedupe_by_trust, hub
from tools.skills_hub_official import HermesIndexSource, OptionalSkillSource
from tools.skills_hub_skillssh import SkillsShSource
from tools.skills_hub_sources import BrowseShSource, LobeHubSource, UrlSource, WellKnownSkillSource
from utils import atomic_json_write, atomic_write_bytes, read_json_or_empty

# Log-record parity with the origin module.
logger = logging.getLogger("tools.skills_hub")

def _hermes_index_cache_file() -> Path:
    # single path owner: tools.skills_hub_index owns the cache-path construction
    from tools.skills_hub_index import _hermes_index_cache_file as _owned
    return _owned()


def _load_hermes_index() -> Optional[dict]:
    """Usable Hermes index payload (served stale when the cache carries one), or
    None when no usable catalog payload exists and the refresh failed. The full
    reader semantics (stamps, envelope state, bounded refresh-on-use) live in
    :func:`_load_hermes_index_result` / :mod:`tools.skills_hub_index`.

    The upstream fetch negotiates gzip/deflate then identity; Brotli is
    deliberately NOT negotiated (see tools.skills_hub_index._fetch_index_payload).
    """
    from tools.skills_hub_index import load_index
    return load_index(_hermes_index_cache_file()).payload


def _load_hermes_index_result():
    """:meth:`tools.skills_hub_index.IndexLoad` for consumers that must print the
    honesty stamp / explicit failure instead of just consuming rows."""
    from tools.skills_hub_index import load_index
    return load_index(_hermes_index_cache_file())


def hub_index_status(sources, source_filter: str = "all"):
    """The router's ``hermes-index`` source load (IndexLoad), or None when the
    router has no index source or a filter that never consults it (providers
    read like "all"; the index only answers "all"/provider/"hermes-index").
    Consumers print stamps/labels from THIS return value — CLI/web modules stay
    readers-via-helper, never cache openers."""
    from tools.skills_hub_github import _provider_filter_of
    effective = "all" if _provider_filter_of(source_filter) else source_filter
    if effective not in ("all", "hermes-index"):
        return None
    for src in sources or []:
        try:
            if src.source_id() != "hermes-index":
                continue
        except Exception:
            continue
        return getattr(src, "index_load", None)
    return None


# External API sources the centralized index already covers; skipped when the

# Registries Hermes never sources skills from: id -> (label, display form). The one place this
# policy lives: discovery drops them, cached index rows are filtered, and explicit requests are
# refused through the helpers below. Installed copies stay local and are no longer updated.
_UNSEARCHED_REGISTRIES = {
    SkillsShSource.SOURCE_ID: ("skills.sh", "skills-sh/<owner>/<repo>/<skill>"),
    ClawHubSource.SOURCE_ID: ("ClawHub", "clawhub/<slug>"),
}
# External API sources the centralized index already covers (coverage only, not
# policy: see _UNSEARCHED_REGISTRIES); skipped when the
# index is available and no source filter is active (~70 GitHub calls/search
# for unauthenticated users otherwise).
API_SOURCE_IDS = frozenset({"github", "lobehub", "well-known"})
# Consulted only when the index answered a non-empty query with nothing: the
# index is rebuilt asynchronously and lags the registries, so a skill that is
# live on one may not be in it yet. GitHub stays out — one miss (a typo)
# would burn an unauthenticated user's whole hourly GitHub budget.
_INDEX_MISS_FALLBACK_IDS = API_SOURCE_IDS - {"github"}
# Cap on the fallback pass. Without its own budget a slow registry would make
# every unfiltered miss (a typo) stall CLI/TUI/dashboard for the callers'
# full 30 s ``overall_timeout`` where the index alone answered instantly.
_INDEX_MISS_FALLBACK_BUDGET = 8.0


def _unsearched_entry(source: str) -> Optional[tuple[str, str]]:
    source_id = source.strip().lower()
    if f"{source_id}/" in SkillsShSource._ID_PREFIX_ALIASES:  # rows and users also write "skills.sh"
        source_id = SkillsShSource.SOURCE_ID
    return _UNSEARCHED_REGISTRIES.get(source_id)


def unsearched_registry(source: str) -> str:
    """Display name of the registry ``source`` names when Hermes does not search it, else ``""``."""
    entry = _unsearched_entry(source)
    return entry[0] if entry else ""


def unsearched_source_notice(source: str) -> str:
    """What to tell a user who asked to use an excluded registry; ``""`` otherwise."""
    entry = _unsearched_entry(source)
    if entry is None:
        return ""
    return f"Hermes no longer sources skills from {entry[0]}. Existing installed copies are left unchanged."


def source_refusal_notice(identifier: str, source_id: str = "") -> str:
    """Why Hermes will not source ``identifier`` at all; ``""`` when it may."""
    label = unsearched_registry(source_id)
    text = _trimmed(identifier or "")
    if not label:
        if text.startswith("@"):
            label = "ClawHub"
        elif text.lower().startswith(("http://", "https://")):
            host = (urlsplit(text).hostname or "").removeprefix("www.")
            if host in {"skills.sh", "clawhub.ai"}:
                label = _UNSEARCHED_REGISTRIES[SkillsShSource.SOURCE_ID if host == "skills.sh" else ClawHubSource.SOURCE_ID][0]
        else:
            label = unsearched_registry(registry_from_identifier(text))
    return f"Hermes no longer sources skills from {label}. Existing installed copies are left unchanged." if label else ""


def short_name_refusal(meta: SkillMeta) -> str:
    """Why a short name may not resolve to ``meta``; ``""`` when it may."""
    return unsearched_source_notice(meta.source or "")


def unsearched_short_name_refusal(query: str, sources: list[SkillSource]) -> str:
    """Notice when a short name exactly matches only a cached excluded-registry row."""
    needle = query.strip().strip("/").lower()
    if not needle:
        return ""
    for source in sources:
        if source.source_id() != "hermes-index":
            continue
        for row in source.search(query, limit=20):
            names = {str(row.name).strip().lower(), str(row.identifier).rstrip("/").rsplit("/", 1)[-1].lower()}
            if needle in names and (notice := short_name_refusal(row)):
                return notice
    return ""


def searched_sources(sources: list[SkillSource]) -> list[SkillSource]:
    return [src for src in sources if not unsearched_registry(src.source_id())]


def _registry_prefixes() -> tuple[tuple[str, str], ...]:
    """Identifier prefixes each adapter accepts, from the adapters themselves (``<SOURCE_ID>/``, the
    skills.sh spellings, ``well-known:``), so a fetch no adapter answered still names the registry
    it was meant for. Bare owner/repo/path stays unresolved, ``github/<repo>/<skill>`` included:
    ``github`` is a GitHub account there."""
    return (
        *((f"{cls.SOURCE_ID}/", cls.SOURCE_ID) for cls in (OptionalSkillSource, ClawHubSource, LobeHubSource, BrowseShSource)),
        *((prefix, SkillsShSource.SOURCE_ID) for prefix in SkillsShSource._ID_PREFIX_ALIASES),
        (f"{WellKnownSkillSource.SOURCE_ID}:", WellKnownSkillSource.SOURCE_ID),
        ("http://", UrlSource.SOURCE_ID), ("https://", UrlSource.SOURCE_ID),
    )


def registry_from_identifier(identifier: str) -> str:
    """Id of the source ``identifier`` names by its prefix or by being a web address, else ``"unresolved"``."""
    lowered = identifier.lower()
    if lowered.startswith(("http://", "https://")) and "/.well-known/skills/" in lowered:
        return "well-known"
    return next((sid for prefix, sid in _registry_prefixes() if lowered.startswith(prefix)), "unresolved")


def _trimmed(identifier: str) -> str:
    return identifier.strip("/ \t\r\n")


def is_short_name(identifier: str) -> bool:
    """``my-skill``, also written ``my-skill/`` or ``/my-skill``: a stray slash adds no owner or source."""
    return "/" not in _trimmed(identifier)


def lookup_sources(sources: list[SkillSource], identifier: str) -> list[SkillSource]:
    """Adapters that may inspect or fetch ``identifier`` as the user gave it. A short name is a search,
    so it never reaches an unsearched registry through that adapter's own lookup, and an identifier
    that names its source reaches no unsearched registry but that one."""
    if is_short_name(identifier):
        return searched_sources(sources)
    if source_refusal_notice(identifier):
        return []
    named = registry_from_identifier(_trimmed(identifier))
    if named == "unresolved" or (named == LobeHubSource.SOURCE_ID and _trimmed(identifier).count("/") > 1):
        return searched_sources(sources)
    return [src for src in sources if src.source_id() == named and not unsearched_registry(src.source_id())]


def create_source_router(auth: Optional[GitHubAuth] = None) -> list[SkillSource]:
    """All configured source adapters, in priority order."""
    from tools.skills_hub import TapsManager
    if auth is None:
        auth = GitHubAuth()
    return [
        OptionalSkillSource(auth=auth),   # official optional skills (highest priority)
        HermesIndexSource(auth=auth),     # centralized index (search + resolved install paths)
        SkillsShSource(auth=auth),
        WellKnownSkillSource(),
        UrlSource(),                      # direct HTTP(S) URL to a SKILL.md
        GitHubSource(auth=auth, extra_taps=TapsManager().list_taps()),
        ClawHubSource(),
        LobeHubSource(),
        BrowseShSource(),                 # browse.sh site-specific browser skills
    ]


def _search_one_source(
    src: SkillSource, query: str, limit: int, provider_filter: str = "",
) -> tuple[str, list[SkillMeta]]:
    """Search a single source.  Runs in a thread for parallelism."""
    try:
        # These sources mix providers in one catalog. Narrow before their top-N
        # cut so another provider cannot crowd every requested match out.
        if provider_filter and isinstance(src, (HermesIndexSource, GitHubSource)):
            return src.source_id(), src.search(query, limit=limit, provider_filter=provider_filter)
        return src.source_id(), src.search(query, limit=limit)
    except Exception as e:
        logger.debug("Search failed for %s: %s", src.source_id(), e)
        return src.source_id(), []


def _select_active_sources(sources: list[SkillSource], source_filter: str) -> list[SkillSource]:
    """Sources to query for ``source_filter``.

    A provider filter (nvidia/openai/...) is not a source id — the data lives
    in the index/github source under ``extra.provider`` — so it selects like
    "all". Mixed-provider sources narrow before their top-N cut; the walker
    cuts every source's results. "official" is always queried alongside an
    explicit source filter. ``sources`` holds no unsearched registry; asking
    for one selects nothing (callers show ``unsearched_source_notice``).
    """
    if unsearched_registry(source_filter):
        return []
    effective = "all" if _provider_filter_of(source_filter) else source_filter
    index_available = effective == "all" and any(
        src.source_id() == "hermes-index" and getattr(src, "is_available", False) for src in sources
    )
    active: list[SkillSource] = []
    for src in sources:
        sid = src.source_id()
        if effective != "all" and sid != effective and sid != "official":
            continue
        if index_available and sid in API_SOURCE_IDS:
            continue
        active.append(src)
    return active


def _index_miss_fallback_sources(
    sources: list[SkillSource], active: list[SkillSource], query: str, source_counts: dict[str, int],
    provider_filter: str = "",
) -> list[SkillSource]:
    """Registries to consult after the index stood in for them and found nothing.

    Empty for a browse (no query), when the index was not consulted (no skip
    happened), when it returned matches, or when it did not answer at all
    (timed out: no budget is left and the registries would only be blamed as
    late without being asked). Also empty under a provider filter
    (``--source nvidia``): the fallback registries carry no ``extra.provider``,
    so their results would all be cut and the calls would only burn budget.
    """
    if not query.strip() or provider_filter or not any(src.source_id() == "hermes-index" for src in active):
        return []
    if source_counts.get("hermes-index") != 0:
        return []
    return [src for src in sources if src.source_id() in _INDEX_MISS_FALLBACK_IDS and src not in active]


def _fan_out(
    active: list[SkillSource], query: str, per_source_limits: dict[str, int], provider_filter: str,
    deadline: float, on_source_done: Optional[Any], all_results: list[SkillMeta],
    source_counts: dict[str, int], timed_out_ids: list[str],
) -> None:
    """Query ``active`` in parallel until ``deadline`` (monotonic), merging into the accumulators."""
    from concurrent.futures import as_completed
    from agent.daemon_pool import DaemonThreadPoolExecutor

    remaining = deadline - time.monotonic()
    if remaining <= 0:
        timed_out_ids.extend(src.source_id() for src in active)
        return
    # Not a ``with`` block: its shutdown(wait=True) would block on a slow source
    # for minutes and defeat ``overall_timeout``. Daemon workers so an
    # abandoned source cannot block interpreter exit either.
    pool = DaemonThreadPoolExecutor(max_workers=min(len(active), 8))
    futures = {
        pool.submit(
            _search_one_source, src, query, per_source_limits.get(src.source_id(), 50), provider_filter,
        ): src.source_id()
        for src in active
    }
    # Merged in source order, not completion order: the dedupe keeps the first copy of an
    # identifier on a trust tie, which must not depend on which source answered first.
    finished: dict[Any, list[SkillMeta]] = {}
    try:
        for fut in as_completed(futures, timeout=remaining):
            try:
                sid, results = fut.result(timeout=0)
                if provider_filter:
                    # One owner for the merged provider cut: sources that cannot
                    # filter per-tap (official, url, ...) are narrowed here, so
                    # every caller (CLI, TUI gateway, dashboard) sees one rule.
                    results = _filter_results_by_provider(results, provider_filter)
                # Cached indexes can predate registry removal: never surface those rows.
                results = [r for r in results if not unsearched_registry(r.source or "")]
                source_counts[sid] = len(results)
                finished[fut] = results
                if on_source_done:
                    on_source_done(sid, len(results))
            except Exception:
                pass
    except TimeoutError:
        late = [futures[f] for f in futures if not f.done()]
        timed_out_ids.extend(late)
        if late:
            logger.debug("Skills browse timed out waiting for: %s", ", ".join(late))
    finally:
        for fut in futures:
            all_results.extend(finished.get(fut, ()))
        pool.shutdown(wait=False, cancel_futures=True)


def parallel_search_sources(
    sources: list[SkillSource], query: str = "", per_source_limits: Optional[dict[str, int]] = None,
    source_filter: str = "all", overall_timeout: float = 30, on_source_done: Optional[Any] = None,
) -> tuple[list[SkillMeta], dict[str, int], list[str]]:
    """Search all sources in parallel with an overall timeout.

    Returns ``(all_results, source_counts, timed_out_ids)``. *on_source_done*
    is an optional ``(source_id, count) -> None`` progress callback. Under a
    provider filter every source's results are narrowed before they are
    counted and merged, so callers need no provider logic of their own.

    When the centralized index stood in for the external registries and found
    nothing for a non-empty query, those registries (never the unsearched
    ones) are queried within the same ``overall_timeout`` — capped at ``_INDEX_MISS_FALLBACK_BUDGET`` so a
    slow registry cannot turn an instant index miss into a 30 s stall — so
    every caller (CLI, TUI gateway, dashboard) still finds skills the index
    has not picked up yet.
    """
    per_source_limits = per_source_limits or {}
    sources = searched_sources(sources)  # once, for both passes
    active = _select_active_sources(sources, source_filter)
    provider_filter = _provider_filter_of(source_filter)
    all_results: list[SkillMeta] = []
    source_counts: dict[str, int] = {}
    timed_out_ids: list[str] = []
    if not active:
        return all_results, source_counts, timed_out_ids

    deadline = time.monotonic() + overall_timeout
    _fan_out(active, query, per_source_limits, provider_filter, deadline, on_source_done,
             all_results, source_counts, timed_out_ids)
    fallback = _index_miss_fallback_sources(sources, active, query, source_counts, provider_filter)
    if fallback:
        fallback_deadline = min(deadline, time.monotonic() + _INDEX_MISS_FALLBACK_BUDGET)
        _fan_out(fallback, query, per_source_limits, provider_filter, fallback_deadline, on_source_done,
                 all_results, source_counts, timed_out_ids)
    return all_results, source_counts, timed_out_ids


def unified_search(query: str, sources: list[SkillSource],
                   source_filter: str = "all", limit: int = 10) -> list[SkillMeta]:
    """Search all sources (in parallel) and merge results."""
    all_results, _, _ = parallel_search_sources(sources, query=query, source_filter=source_filter, overall_timeout=30)
    deduped = _dedupe_by_trust(all_results)
    # Stable-sort by trust before truncating so the limit cut never drops a
    # builtin/official entry because a high-volume community source finished
    # first; insertion order is preserved within each rank.
    deduped.sort(key=lambda r: -TRUST_RANK.get(r.trust_level, 0))
    return deduped[:limit]
