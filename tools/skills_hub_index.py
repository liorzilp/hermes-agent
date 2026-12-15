"""Honest hub index cache — the single writer and reader entry for the centralized
Hermes skills index (``<hub-dir>/index-cache/hermes-index.json``).

Semantics (design item-8 build 3, "Honest hub index"):

* The file is ONE persistent generation: the catalog payload AND its envelope
  metadata (``catalog_digest``, ``local_refresh_time``) live atomically in the
  same object. No sidecar metadata files and no filesystem-mtime semantics —
  ``tools.skills_hub._read_json_if_fresh`` stays for the per-key adapter caches
  but is never consulted for this file.
* USABLE CATALOG PAYLOAD (:func:`is_usable_catalog_payload`): JSON-parseable and
  schema-valid — top-level ``version`` (int), ``skill_count`` (int == len(skills)),
  ``skills`` (list; every record has a unique string ``name`` and a non-empty
  string ``description``). Independently of generation-time validity.
* VALID GENERATION TIME: the upstream ``generated_at`` — ISO-8601 UTC with a
  literal ``Z`` suffix, second precision, not more than five minutes in the
  future. Any other shape (offsets, fractional seconds, naive datetimes) is
  rejected.
* PUBLICATION PREDICATE: a refresh response replaces the cache only if it has
  BOTH a usable payload AND a valid generation time. Everything else is a failed
  refresh; the previous usable cache is preserved untouched. The candidate is
  schema+JSON validated to a same-filesystem temp file and swapped in with
  ``os.replace`` under an exclusive flock sidecar held across fetch → validate →
  replace, with freshness re-checked after acquisition.
* REFRESH-ON-USE: a load attempts one bounded refresh (10 s fetch timeout, 30 s
  lock bound) when the generation time is invalid/unknown or the valid
  generation is older than 14 days, or the envelope is corrupt, or there is no
  usable payload at all. One attempt per file-content generation per process —
  loads memoized by the file's byte digest, so a failed refresh is not retried
  until the file (or an in-process publication) changes.
* ENVELOPE STATES (checked in order): LEGACY (both metadata fields absent —
  never patched in place, wholesale-replaced on the first successful refresh;
  any displayed digest is recomputed at read time and labeled legacy), VALID
  (both fields present, correctly typed/formatted, digest matches its
  recomputation), CORRUPT (anything else — a usable payload under a corrupt
  envelope is still served stale with an explicit "envelope corrupt" stamp and
  its refresh is forced; a corrupt envelope is never time-valid).

RFC 8785 (JCS) subset for ``catalog_digest`` — see :func:`canonical_json` for
the implemented subset and its documented limitations.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
import threading
import time
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone, UTC
from pathlib import Path
from typing import Any, Dict, Optional

import httpx

from tools.skills_hub_models import hub

logger = logging.getLogger("tools.skills_hub")

HERMES_INDEX_URL = "https://hermes-agent.nousresearch.com/docs/api/skills-index.json"
# Bounded refresh (design 2.2): a ~49 MB catalog on a slow link may chronically
# hit the fetch timeout — the honest outcome is stale-served-with-a-stamp, never a hang.
HERMES_INDEX_FETCH_TIMEOUT = 10.0
HERMES_INDEX_LOCK_TIMEOUT = 30.0
HERMES_INDEX_MAX_AGE = timedelta(days=14)
GENERATION_FUTURE_TOLERANCE = timedelta(minutes=5)

ENVELOPE_METADATA_KEYS = ("catalog_digest", "local_refresh_time")

ENVELOPE_VALID = "valid"
ENVELOPE_LEGACY = "legacy"
ENVELOPE_CORRUPT = "corrupt"
ENVELOPE_MISSING = "missing"

STATUS_FRESH = "fresh"
STATUS_STALE = "stale"
STATUS_UNAVAILABLE = "unavailable"

# mandated timestamp format (both metadata fields): second-precision ISO-8601 UTC
_TIMESTAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


class RefreshFailure(Exception):
    """A failed refresh: the response or the write did not meet the publication predicate."""


# ---------------------------------------------------------------------------
# RFC 8785 (JCS) subset + catalog digest
# ---------------------------------------------------------------------------

def canonical_json(value: Any) -> str:
    """Canonical serialization of the RFC 8785 (JCS) subset this repo relies on.

    Implemented subset: objects with keys recursively sorted by Unicode code
    point (Python string comparison orders str by code point), minimal string
    escaping (``"`` ``\\`` and the C0 control characters only, short forms for
    ``\\b \\t \\n \\f \\r``), integers verbatim, booleans/None as ``true`` /
    ``false`` / ``null``, arrays element-wise, and floats via Python's shortest
    round-trip ``repr`` (payloads realistically carry no floats; NaN/Infinity
    raise). Supported scalar types are int/bool/None/str plus list/dict.

    Known deviations from strict JCS (documented, by agreement — writer and
    readers share this one function so digests are consistent by construction):

    * non-ASCII characters are emitted unescaped (ECMAScript's own serialization);
    * key sorting compares code points, not UTF-16 code units — strings
      containing characters ABOVE U+FFFF against U+E000..U+FFFF PUA characters
      can order differently from a strict JCS implementation;
    * floats use ``repr`` rather than the JCS number recipe.
    """
    return _canonical(value)


def _canonical(value: Any) -> str:
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise TypeError(f"cannot canonicalize non-finite float: {value!r}")
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(_canonical(item) for item in value) + "]"
    if isinstance(value, dict):
        return "{" + ",".join(
            f"{_canonical(str(key))}:{_canonical(val)}" for key, val in sorted(value.items())
        ) + "}"
    raise TypeError(f"unsupported type in catalog projection: {type(value).__name__}")


def catalog_digest(cache_object: dict) -> str:
    """Lowercase sha256 hex over the payload PROJECTION: ``cache_object`` minus its
    own metadata fields (``catalog_digest`` / ``local_refresh_time``). Computable
    by any conforming reader from the persistent file alone."""
    projection = {k: v for k, v in cache_object.items() if k not in ENVELOPE_METADATA_KEYS}
    return hashlib.sha256(canonical_json(projection).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Predicates: payload usability, generation time, envelope state
# ---------------------------------------------------------------------------

def is_usable_catalog_payload(obj: Any) -> bool:
    """USABLE CATALOG PAYLOAD: schema-valid, independent of generation-time validity.

    Top-level ``version`` (int), ``skill_count`` (int == len(skills)) and
    ``skills`` (list) are required; every record requires a unique string
    ``name`` and a non-empty string ``description`` (other fields are free).
    Duplicate names make the payload unusable."""
    if not isinstance(obj, dict):
        return False
    version, count, skills = obj.get("version"), obj.get("skill_count"), obj.get("skills")
    # bool is an int subclass: a True/False version or count is not an int here.
    if not isinstance(version, int) or isinstance(version, bool):
        return False
    if not isinstance(count, int) or isinstance(count, bool):
        return False
    if not isinstance(skills, list) or count != len(skills):
        return False
    names: set[str] = set()
    for record in skills:
        if not isinstance(record, dict):
            return False
        name, description = record.get("name"), record.get("description")
        if not isinstance(name, str) or name in names:
            return False
        if not isinstance(description, str) or not description:
            return False
        names.add(name)
    return True


def _parse_timestamp(value: Any) -> Optional[datetime]:
    """Second-precision ISO-8601 UTC ("...Z") only; None for every other form."""
    if not isinstance(value, str) or not _TIMESTAMP_RE.fullmatch(value):
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except ValueError:  # structurally right, calendar-wrong ("2026-02-30T...")
        return None


def format_utc_timestamp(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def generation_time(value: Any) -> Optional[datetime]:
    """Parsed generation moment when VALID (parseable UTC, <=5 min in the future),
    else None. Time-invalid generations never count as time-valid for age decisions."""
    parsed = _parse_timestamp(value)
    if parsed is None:
        return None
    if parsed > datetime.now(UTC) + GENERATION_FUTURE_TOLERANCE:
        return None
    return parsed


def classify_envelope(obj: Any) -> str:
    """Envelope state of a parsed cache object (checked in order): LEGACY, VALID,
    CORRUPT. ``obj`` is None for a missing/unparseable/non-object file."""
    if not isinstance(obj, dict):
        return ENVELOPE_MISSING
    has_digest = "catalog_digest" in obj
    has_refresh = "local_refresh_time" in obj
    if not has_digest and not has_refresh:
        return ENVELOPE_LEGACY
    if has_digest and has_refresh:
        digest, refresh = obj["catalog_digest"], obj["local_refresh_time"]
        try:
            recomputed = catalog_digest(obj)
        except (TypeError, ValueError, UnicodeError, RecursionError):
            # NaN/Infinity or lone surrogates poison the canonicalization:
            # the envelope is CORRUPT (never relabeled legacy), judged only by rule 1
            return ENVELOPE_CORRUPT
        if (isinstance(digest, str) and _SHA256_HEX_RE.fullmatch(digest)
                and _parse_timestamp(refresh) is not None
                and digest == recomputed):
            return ENVELOPE_VALID
    return ENVELOPE_CORRUPT


# ---------------------------------------------------------------------------
# Cache views
# ---------------------------------------------------------------------------

@dataclass
class CacheView:
    """Everything one conforming read of the persistent file yields."""

    obj: Optional[dict]
    envelope: str
    payload: Optional[dict]            # the usable catalog payload, or None
    generated_at: Optional[str]        # upstream generation, only when time-valid
    generated_moment: Optional[datetime] = field(repr=False, default=None)

    @property
    def payload_usable(self) -> bool:
        return self.payload is not None


def _view_from_bytes(raw: Optional[bytes]) -> CacheView:
    """Classify EXACTLY the bytes handed in (F3: the view, its digest and the
    memo key must all come from ONE single read)."""
    if raw is None:
        return CacheView(obj=None, envelope=ENVELOPE_MISSING, payload=None, generated_at=None)
    try:
        obj = json.loads(raw.decode("utf-8-sig"))
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
        return CacheView(obj=None, envelope=ENVELOPE_MISSING, payload=None, generated_at=None)
    if not isinstance(obj, dict):
        # null / list / string file: judged MISSING (rule 1 says unusable),
        # never a crash — the refresh below may still replace it
        return CacheView(obj=None, envelope=ENVELOPE_MISSING, payload=None, generated_at=None)
    envelope = classify_envelope(obj)
    payload = obj if is_usable_catalog_payload(obj) else None
    # A corrupt envelope is never time-valid; legacy/valid envelopes show their
    # upstream generated_at when it passes the validity predicate.
    moment = None if envelope == ENVELOPE_CORRUPT else generation_time(obj.get("generated_at"))
    return CacheView(obj=obj, envelope=envelope, payload=payload,
                     generated_at=format_utc_timestamp(moment) if moment else None,
                     generated_moment=moment)


def read_cache_view(cache_file: Path) -> CacheView:
    """Read + classify the persistent file. Never raises for a damaged file.
    (Thin path wrapper; the classification itself is :func:`_view_from_bytes`
    so a view, its digest and the memo key can all come from ONE read — F3.)"""
    try:
        raw = Path(cache_file).read_bytes()
    except OSError:
        return CacheView(obj=None, envelope=ENVELOPE_MISSING, payload=None, generated_at=None)
    return _view_from_bytes(raw)


def refresh_needed(view: CacheView) -> bool:
    """REFRESH-ON-USE predicate: no usable payload at all, a corrupt envelope
    (forced), a generation time that is invalid/unknown (such a cache would
    otherwise stay stale forever), or a valid generation older than 14 days."""
    if view.payload is None:
        return True
    if view.envelope == ENVELOPE_CORRUPT:
        return True
    if view.generated_moment is None:
        return True
    return datetime.now(UTC) - view.generated_moment > HERMES_INDEX_MAX_AGE


# ---------------------------------------------------------------------------
# Reader result
# ---------------------------------------------------------------------------

@dataclass
class IndexLoad:
    """The honest outcome of one hub-index consultation.

    ``payload`` is the served usable catalog payload (None = no usable payload:
    for hub-only consumers this is the EXPLICIT FAILURE case). ``stamp_line()``
    is the single human-facing line consumers print; ``generated_at`` is the
    (time-valid) upstream generation for stamped outputs."""

    payload: Optional[dict]
    status: str                      # fresh | stale | unavailable
    envelope: str                    # valid | legacy | corrupt | missing
    generated_at: Optional[str]
    stamp: str                       # "" when fresh; the cause line otherwise
    reason: str                      # failure reason when unavailable
    catalog_digest: Optional[str] = None     # recomputed at read time
    digest_label: str = ""           # verified | legacy | corrupt
    local_refresh_time: Optional[str] = None

    @property
    def ok(self) -> bool:
        return self.payload is not None

    @property
    def skill_count(self) -> Optional[int]:
        if self.payload is None:
            return None
        count = self.payload.get("skill_count")
        return count if isinstance(count, int) and not isinstance(count, bool) else len(
            self.payload.get("skills") or [])

    def stamp_line(self) -> str:
        """Consumer-facing line: label ("hub catalog"), provenance and honesty stamp."""
        if self.payload is None:
            return f"hub catalog unavailable: {self.reason or 'no usable catalog payload'}"
        label = "hub catalog"
        if self.digest_label:
            label += f" [digest: {self.digest_label}]"
        if self.status == STATUS_FRESH:
            if self.generated_at:
                label += f" — generated {self.generated_at}"
            if self.envelope == ENVELOPE_LEGACY:
                label += " — legacy cache (digest recomputed at read time)"
            return label
        when = f" (generated {self.generated_at})" if self.generated_at else ""
        return f"hub catalog — served stale; {self.stamp}{when}"

    def legacy_digest(self) -> Optional[str]:
        """Recomputed-at-read-time digest (displayed, labeled legacy, never trusted)."""
        return self.catalog_digest


def _served_view_result(view: CacheView, *, status: str, stamp: str = "",
                        reason: str = "",
                        from_legacy_warning: str = "") -> IndexLoad:
    # from_legacy_warning: reserved legacy-info slot (never filled today).
    digest_label = {ENVELOPE_VALID: "verified", ENVELOPE_LEGACY: "legacy",
                    ENVELOPE_CORRUPT: "corrupt"}.get(view.envelope, "")
    try:
        digest = catalog_digest(view.obj) if isinstance(view.obj, dict) else None
    except (TypeError, ValueError, UnicodeError, RecursionError):
        digest = None  # a display digest is best-effort; serving is judged by rule 1
    refresh = view.obj.get("local_refresh_time") if (
        isinstance(view.obj, dict) and _parse_timestamp(view.obj.get("local_refresh_time"))) else None
    return IndexLoad(
        payload=view.payload, status=status, envelope=view.envelope,
        generated_at=view.generated_at, stamp=stamp, reason=reason,
        catalog_digest=digest, digest_label=digest_label,
        local_refresh_time=refresh if isinstance(refresh, str) else None,
    )


# ---------------------------------------------------------------------------
# Single writer: fetch -> validate -> os.replace, under an exclusive sidecar flock
# ---------------------------------------------------------------------------

_REFRESH_LOCK_HOLDER = threading.local()


def _hermes_index_cache_file() -> Path:
    from tools.skills_hub import _index_cache_dir
    return _index_cache_dir() / "hermes-index.json"


@dataclass
class RefreshOutcome:
    ok: bool
    reason: str = ""
    published: bool = False   # a new generation replaced the file


def refresh_index(cache_file: Optional[Path] = None, *, force: bool = False) -> RefreshOutcome:
    """The WRITER. Holds the exclusive flock sidecar across fetch -> validate ->
    replace; re-checks freshness after acquiring the lock (another process may
    have published meanwhile) so a queued waiter publishes nothing redundant.
    Every failure path leaves the previous cache untouched."""
    cache_file = Path(cache_file) if cache_file is not None else _hermes_index_cache_file()
    from hermes_cli.auth import _file_lock
    try:
        cache_file.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return RefreshOutcome(ok=False, reason=f"index cache directory unavailable: {exc}")
    lock_path = cache_file.with_name(cache_file.name + ".lock")
    try:
        with _file_lock(lock_path, _REFRESH_LOCK_HOLDER, HERMES_INDEX_LOCK_TIMEOUT,
                        f"Timed out waiting for the hub index refresh lock ({lock_path})"):
            current = read_cache_view(cache_file)
            if not force and not refresh_needed(current):
                # Freshness re-check under the lock: someone else refreshed while we waited.
                return RefreshOutcome(ok=True, published=False)
            try:
                return _fetch_and_publish(cache_file)
            except RefreshFailure as exc:
                logger.debug("Hub index refresh failed (previous cache preserved): %s", exc)
                return RefreshOutcome(ok=False, reason=str(exc))
    except (OSError, TimeoutError) as exc:
        # A filesystem without flock degrades to an unlocked refresh (os.replace is still
        # atomic, worst case two processes fetch redundantly); a timed-out lock is a failure
        # like any other: the old cache stands.
        if isinstance(exc, TimeoutError):
            return RefreshOutcome(ok=False, reason=f"refresh lock not acquired: {exc}")
        logger.warning("Refreshing the hub index without its lock: %s", exc, exc_info=True)
        try:
            return _fetch_and_publish(cache_file)
        except RefreshFailure as inner:
            logger.debug("Hub index refresh failed (previous cache preserved): %s", inner)
            return RefreshOutcome(ok=False, reason=str(inner))


def _fetch_index_payload() -> dict:
    """Fetch the upstream index JSON. gzip/deflate first, then identity; Brotli is
    deliberately NOT negotiated: the index is tens of MB and httpx's streaming
    Brotli decoder (brotlicffi, pinned for Discord attachments) raises
    DecodingError on payloads this size — which surfaced as a silently empty
    Skills Hub. The identity retry covers proxies that ignore the header and
    return Brotli anyway. Raises RefreshFailure on any failure."""
    last_decode_error: Optional[Exception] = None
    for accept_encoding in ("gzip, deflate", "identity"):
        try:
            resp = hub()._skills_hub_http_get(
                HERMES_INDEX_URL, timeout=HERMES_INDEX_FETCH_TIMEOUT,
                headers={"Accept-Encoding": accept_encoding},
            )
            if resp.status_code != 200:
                raise RefreshFailure(f"index endpoint returned HTTP {resp.status_code}")
            # F2 (folded, actually applied): the per-phase httpx timeouts ARE the
            # fetch budget. A post-hoc total-deadline check was removed — it did
            # not bound the wall clock (it ran only after the full body arrived),
            # threw away completed downloads, and made a slow-link first run
            # lose the catalog it had just fetched. A slow trickling body now
            # degrades via the phase read timeout like any other failure.
            return resp.json()
        except httpx.DecodingError as exc:
            logger.debug("Hermes index decode failed (Accept-Encoding=%s): %s", accept_encoding, exc)
            last_decode_error = exc
        except RefreshFailure:
            raise
        except Exception as exc:  # F5: guarded guards, UnicodeDecodeError, url-guard refusals
            raise RefreshFailure(f"index fetch failed: {type(exc).__name__}: {exc}") from exc
    raise RefreshFailure(f"index decode failed on every encoding attempt: {last_decode_error}")


def _atomic_publish(cache_file: Path, envelope: dict) -> None:
    """Schema+JSON-validate the candidate to a same-filesystem temp, then
    ``os.replace`` it in. The previous generation survives any intermediate failure."""
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    # Cache files hold unvetted community text (possible prompt injection); a .ignore
    # keeps ripgrep and .ignore-aware tools out of the hub dir.
    ignore_file = cache_file.parent.parent / ".ignore"
    if not ignore_file.exists():
        with suppress(OSError):
            ignore_file.write_text("# Exclude hub internals from search tools\n*\n", encoding="utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{cache_file.stem}.", suffix=".tmp", dir=cache_file.parent)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(envelope, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        written = json.loads(tmp.read_text(encoding="utf-8"))
        if written != envelope or not is_usable_catalog_payload(written) \
                or not generation_time(written.get("generated_at")):
            raise RefreshFailure("publication candidate failed re-validation")
        os.replace(tmp, cache_file)
        # F10: durability — fsync the directory so the rename survives a crash
        with suppress(OSError):
            dfd = os.open(cache_file.parent, os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
    except BaseException:
        with suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise


def _fetch_and_publish(cache_file: Path) -> RefreshOutcome:
    """Publication predicate: a refresh response may replace the cache ONLY IF it
    has BOTH a usable catalog payload AND a valid generation time. Everything
    else (including a schema-valid payload with a missing, non-UTC or unparsable
    generated_at) is a FAILED refresh — nothing is written and the old usable
    cache is preserved."""
    data = _fetch_index_payload()
    if not is_usable_catalog_payload(data):
        raise RefreshFailure("refresh response was not a usable catalog payload")
    if generation_time(data.get("generated_at")) is None:
        raise RefreshFailure("refresh response carried a missing or invalid generation time")
    envelope = dict(data)
    # Projection excludes the writer's own metadata, so the digest may be stamped first.
    try:
        envelope["catalog_digest"] = catalog_digest(envelope)
    except (TypeError, ValueError, UnicodeError, RecursionError) as exc:
        # NaN/Infinity or lone surrogates in the response: NOT a publication
        raise RefreshFailure(f"refresh response could not be canonicalized: {exc}") from exc
    envelope["local_refresh_time"] = format_utc_timestamp(datetime.now(UTC))
    try:
        _atomic_publish(cache_file, envelope)
    except RefreshFailure:
        raise
    except (OSError, json.JSONDecodeError, TypeError, ValueError, UnicodeError) as exc:
        raise RefreshFailure(f"index cache publication failed: {exc}") from exc
    return RefreshOutcome(ok=True, published=True)


# ---------------------------------------------------------------------------
# Reader entry: refresh-on-use, memoized per file-content generation
# ---------------------------------------------------------------------------

_MEMO_LOCK = threading.RLock()  # reentrant: _memo_hit may evict under a held lock
_LOAD_MEMO: dict[str, tuple[str, Optional[float], IndexLoad]] = {}


def clear_load_memo() -> None:
    """Drop the per-process load memo (testing aid; each cache generation is
    served from one load otherwise)."""
    with _MEMO_LOCK:
        _LOAD_MEMO.clear()


def _read_bytes(cache_file: Path) -> Optional[bytes]:
    try:
        return Path(cache_file).read_bytes()
    except OSError:
        return None


_STAT_TO_DIGEST: dict[tuple, Optional[str]] = {}


def _file_stat_digest(cache_file: Path) -> Optional[tuple]:
    """(st_ino, st_size, st_mtime_ns) — the cheap pre-key (F9)."""
    try:
        st = Path(cache_file).stat()
        return (st.st_ino, st.st_size, st.st_mtime_ns)
    except OSError:
        return None


def _digest_for_stat(cache_file: Path, stat_key: Optional[tuple]) -> Optional[str]:
    """Cached content digest for an unchanged stat key, else None (re-hash)."""
    if stat_key is None:
        return None
    with _MEMO_LOCK:
        return _STAT_TO_DIGEST.get(stat_key)


def _remember_stat_digest(cache_file: Path, stat_key: Optional[tuple],
                          digest: Optional[str]) -> None:
    if stat_key is None:
        return
    with _MEMO_LOCK:
        # bound the cache: it is tiny (one entry per distinct stat), but stay tidy
        if len(_STAT_TO_DIGEST) > 64:
            _STAT_TO_DIGEST.clear()
        _STAT_TO_DIGEST[stat_key] = digest


def _file_bytes_digest(cache_file: Path) -> Optional[str]:
    try:
        return hashlib.sha256(Path(cache_file).read_bytes()).hexdigest()
    except OSError:
        return None


def load_index(cache_file: Optional[Path] = None) -> IndexLoad:
    """The READER entry every hub-cache consumer delegates to.

    Loads and validates the persistent file, then — when the refresh-on-use
    predicate fires — attempts ONE bounded refresh. Results are memoized
    STRICTLY BY CONTENT DIGEST (GPT FINAL fold: one attempt per file-content
    generation — a failed/stale/missing outcome is never retried while the
    bytes are unchanged), and a FRESH result additionally expires at its
    generation's refresh deadline so the 14-day boundary is honored in
    long-lived processes. Each view — including the memo token's digest — is
    built from ONE single read of the file (F3). Usable payloads with invalid
    or unknown generation times are SERVED STALE with a stamp; EXPLICIT
    FAILURE (payload None) only when no usable catalog payload exists and the
    refresh failed."""
    cache_file = Path(cache_file) if cache_file is not None else _hermes_index_cache_file()
    key = str(cache_file)
    now = time.time()

    def _memo_hit(entry, digest: Optional[str]):
        """A memo entry is (digest_token, expires_at, result). It serves ONLY
        the exact same file generation (strict content-digest keying), and a
        FRESH entry additionally expires at its refresh deadline. The token is
        the hex digest, or "missing"."""
        if entry is None:
            return None
        token, expires, result = entry
        wanted = digest if digest is not None else "missing"
        if token != wanted:
            return None
        if expires is not None and now >= expires:
            return None  # expired: caller re-evaluates and overwrites the entry
        return result

    # F9: stat pre-key — hash only when the file (ino/size/mtime_ns) changed.
    pre_key = _file_stat_digest(cache_file)
    pre_digest = _digest_for_stat(cache_file, pre_key)
    # v3-F1: pre_digest is None BOTH for "never hashed" AND "file missing" —
    # an ambiguous None must NEVER satisfy a memo entry (a missing-file memo
    # would otherwise hide a catalog another process published). Only a KNOWN
    # digest may short-circuit; otherwise the single read below decides.
    if pre_digest is not None:
        with _MEMO_LOCK:
            hit = _memo_hit(_LOAD_MEMO.get(key), pre_digest)
        if hit is not None:
            return hit

    # F3: ONE read builds the view AND its digest — never a second read
    raw = _read_bytes(cache_file)
    file_digest = hashlib.sha256(raw).hexdigest() if raw is not None else None
    with _MEMO_LOCK:
        hit = _memo_hit(_LOAD_MEMO.get(key), file_digest)
    if hit is not None:
        return hit
    _remember_stat_digest(cache_file, pre_key, file_digest)

    view = _view_from_bytes(raw)
    served = None
    served_digest = None
    if not refresh_needed(view):
        result: IndexLoad = _served_view_result(view, status=STATUS_FRESH)
        result_digest = file_digest
    else:
        try:
            outcome = refresh_index(cache_file)
        except Exception as exc:  # F5: the reader NEVER raises to consumers
            outcome = RefreshOutcome(ok=False, published=False,
                                      reason=f"refresh raised {type(exc).__name__}: {exc}")
        served_raw = _read_bytes(cache_file)  # ONE read for the served view
        served_digest = hashlib.sha256(served_raw).hexdigest() if served_raw is not None else None
        served = _view_from_bytes(served_raw)
        if served.payload is not None and not refresh_needed(served):
            result = _served_view_result(served, status=STATUS_FRESH)
            result_digest = served_digest
        elif served.payload is not None:
            # B2: the published/served payload IS usable — serve IT stale
            # (e.g. upstream older than 14 days), never report unavailable
            # and never fall back past a fresh publication (§2.1)
            result = _served_view_result(served, status=STATUS_STALE,
                                         stamp=_stale_cause(served), reason=outcome.reason)
            result_digest = served_digest
        elif view.payload is not None:
            # Stale-serve path: the payload is usable; only the generation/
            # envelope bookkeeping is imperfect. NEVER a failure while a
            # payload exists.
            result = _served_view_result(view, status=STATUS_STALE,
                                         stamp=_stale_cause(view), reason=outcome.reason)
            result_digest = file_digest
        else:
            result = _served_view_result(view, status=STATUS_UNAVAILABLE,
                                         stamp="", reason=outcome.reason or
                                         "no usable catalog payload")
            result_digest = file_digest

    # Strict per-generation memo (GPT FINAL fold): the failed/stale/unavailable
    # outcome lives and dies with THESE bytes; a FRESH outcome additionally
    # expires at its generation's refresh deadline (generated_moment + MAX_AGE).
    expires_at = None
    if result.status == STATUS_FRESH:
        moment = served.generated_moment if served is not None else view.generated_moment
        if moment is not None:
            expires_at = (moment + HERMES_INDEX_MAX_AGE).timestamp()
    token = result_digest if result_digest is not None else "missing"
    with _MEMO_LOCK:
        _LOAD_MEMO[key] = (token, expires_at, result)
    return result


def _stale_cause(view: CacheView) -> str:
    """Human cause for a stale serve (design 2.1: stamped, never silent)."""
    if view.envelope == ENVELOPE_CORRUPT:
        return "cache envelope corrupt"
    if view.generated_moment is None:
        return "generation time unknown/invalid"
    return "catalog older than 14 days"
