"""Honest hub index cache — the single writer and reader entry for the centralized
Hermes skills index (``<hub-dir>/index-cache/hermes-index.json``).

Semantics (design item-8 build 3, "Honest hub index"):

* The file is ONE persistent generation: the catalog payload AND its envelope
  metadata (``catalog_digest``, ``local_refresh_time``) live atomically in the
  same object. No filesystem-mtime semantics — ``tools.skills_hub._read_json_if_fresh``
  stays for the per-key adapter caches but is never consulted for this file.
  The one sidecar is the ETag confirmation record (``<cache>.confirmed.json``):
  the last ``If-None-Match`` validator that confirmed these exact bytes (bound
  to them by sha256), never envelope metadata and never trusted across a
  replaced cache file.
* USABLE CATALOG PAYLOAD (:func:`is_usable_catalog_payload`): JSON-parseable and
  schema-valid — top-level ``version`` (int), ``skill_count`` (int == len(skills)),
  ``skills`` (list; every record has a non-empty string ``name``, a string
  ``description`` that MAY be empty, and a unique non-empty string
  ``identifier`` — duplicate names across sources are legitimate).
  Independently of generation-time validity.
* VALID GENERATION TIME: the upstream ``generated_at`` — second-resolution
  (optionally fractional) ISO-8601 UTC, either a literal ``Z`` suffix or an
  explicit ``+00:00`` offset (the live upstream publishes fractional +
  ``+00:00``), and not more than five minutes in the future. Any other shape
  (naive datetimes, non-UTC offsets) is rejected.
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
import contextvars
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone, UTC
from pathlib import Path
from typing import NamedTuple, Any, Dict, Optional

import httpx

from tools.skills_hub_models import hub
from utils import atomic_json_write, read_json_or_empty

logger = logging.getLogger("tools.skills_hub")

# Tried in order. deploy-site.yml mirrors the docs feed to hermes-assets after each push or
# dispatch deploy on main (the scheduled skills-index refresh is a dispatch).
HERMES_INDEX_URLS = (
    "https://hermes-assets.nousresearch.com/api/skills-index.json",
    "https://hermes-agent.nousresearch.com/docs/api/skills-index.json",
)
HERMES_INDEX_URL = HERMES_INDEX_URLS[-1]  # the docs feed (kept for single-URL callers)
# ONE 15 s fetch allowance shared by the hosts: both stalling must still fit the
# callers' 30 s search fan-out so a stale cache is served instead of no hits.
HERMES_INDEX_FETCH_BUDGET = 15.0
# Bounded refresh (design 2.2): a ~49 MB catalog on a slow link may chronically
# hit the fetch timeout — the honest outcome is stale-served-with-a-stamp, never a hang.
# Per-request ceiling; a host's effective timeout is min(this, its share of the budget).
HERMES_INDEX_FETCH_TIMEOUT = 10.0
HERMES_INDEX_LOCK_TIMEOUT = 30.0
HERMES_INDEX_FETCH_TOTAL = 30.0  # GPT-r5-F2: total wall-clock budget for one fetch (holds the lock)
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

# mandated timestamp format (both metadata fields): second-resolution
# (optionally fractional) ISO-8601 UTC
# ISO-8601 UTC: literal "Z" or explicit "+00:00", with an
# OPTIONAL fractional-seconds part. Upstream publishes fractional + "+00:00"
# ("2026-12-15T06:41:06.650495+00:00" — live-observed 2026-12-15); the strict
# Z-only rule rejected every real generation time, leaving the cache
# permanently time-invalid. Naive datetimes and non-UTC offsets stay rejected.
_TIMESTAMP_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|\+00:00)$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


class RefreshFailure(Exception):
    """A failed refresh: the response or the write did not meet the publication predicate."""


# ---------------------------------------------------------------------------
# ETag / If-None-Match revalidation (official v1.1.2 fix, ported)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class _Validator:
    """The ETag ``url`` sent with the cached body, and when that URL last confirmed it."""
    url: str
    etag: str
    at: float
    sha256: str


def _read_validator(path: Path, body: bytes) -> Optional[_Validator]:
    """The confirmation record for EXACTLY ``body``, or None (missing/corrupt/other bytes)."""
    raw = read_json_or_empty(path.with_suffix(".confirmed.json"))
    url, etag, at = raw.get("url"), raw.get("etag"), raw.get("at")
    if url not in HERMES_INDEX_URLS or not isinstance(at, (int, float)):
        return None
    if not isinstance(etag, str) or not etag or etag == "*" or not etag.isascii():
        return None
    # Another process can replace either file. Hash the bytes we parsed, not a second read of the path.
    digest = hashlib.sha256(body).hexdigest()
    return _Validator(url, etag, at, digest) if raw.get("sha256") == digest else None


def _write_confirmed(path: Path, url: str, etag: str, digest: str) -> None:
    """Record that ``url`` confirmed the cached bytes (sha256 ``digest``) at this moment."""
    try:
        atomic_json_write(path.with_suffix(".confirmed.json"), {
            "url": url, "etag": etag, "at": time.time(), "sha256": digest,
        })
    except OSError as exc:
        logger.debug("Hermes index confirmation write failed: %s", exc)


@dataclass(frozen=True)
class _Changed:
    """A 200 from ``url``: the index and the ETag that came with it ("" when none)."""
    body: dict
    etag: str
    url: str


@dataclass(frozen=True)
class _Unchanged:
    """A 304 to the ETag sent: the cached index is still that URL's current one."""


# ---------------------------------------------------------------------------
# RFC 8785 (JCS) subset + catalog digest
# ---------------------------------------------------------------------------

def _jcs_number(value: float) -> str:
    """RFC 8785 §3.2.2.3 number serialization: ECMAScript Number::toString.
    ES6 spells the number in plain decimal unless the exponent falls outside
    [-6, 21) (spec: scientific form iff k <= n and n <= -6, or n > 21, where n
    is the decimal exponent and k the digit count). Within the plain window the
    shortest round-trip digits (Python repr supplies them) are printed with the
    decimal point positioned absolutely."""
    if value != value or value in (float("inf"), float("-inf")):
        raise ValueError("RFC 8785 serializes no NaN/Infinity")
    if value == 0:
        return "0"
    sign = "-" if value < 0 else ""
    mant, _, exp = repr(abs(value)).partition("e")
    if not exp:
        mant, ei = mant.rstrip("0").rstrip(".") or "0", 0
    else:
        ei = int(exp)
        mant = mant.replace(".", "").rstrip("0") or "0"
    k = len(mant)
    n = k + ei  # value = 0.mant * 10^n (ES6 notation)
    if -6 < n <= 21:
        # plain decimal
        if n <= 0:
            return f"{sign}0.{('0' * (-n))}{mant}"
        if n >= k:
            return f"{sign}{mant}{('0' * (n - k))}"
        return f"{sign}{mant[:n]}.{mant[n:]}"
    # scientific form: single leading digit
    lead = mant[0]
    frac = mant[1:].rstrip("0")
    return f"{sign}{lead}{'.' + frac if frac else ''}e{'+' if n - 1 >= 0 else '-'}{abs(n - 1)}"



def _jcs_key_sort(item):
    """RFC 8785 §3.2.3 sorts object keys by their UTF-16 code units — encoding
    to utf-16-be gives exactly that ordering."""
    return item[0].encode("utf-16-be")


def _jcs_float(value: float) -> str:
    return _jcs_number(float(value))


def canonical_json(value: Any) -> str:
    """Canonical serialization of the RFC 8785 (JCS) subset this repo relies on.

    Implemented subset: objects with keys recursively sorted by UTF-16 code
    units (RFC 8785 §3.2.3), minimal string
    escaping (``"`` ``\\`` and the C0 control characters only, short forms for
    ``\\b \\t \\n \\f \\r``), integers verbatim, booleans/None as ``true`` /
    ``false`` / ``null``, arrays element-wise, and floats via Python's shortest
    round-trip ``repr`` (payloads realistically carry no floats; NaN/Infinity
    raise). Supported scalar types are int/bool/None/str plus list/dict.

    JCS conformance: key sorting by UTF-16 code units (§3.2.3), number
    serialization per §3.2.2.3 (shortest ES6 round-trip, exponent normalized),
    minimal string escaping with two-char short forms, literals true/false/null.
    Carve-out (explicit, shared by writer and readers so digests are consistent
    by construction): non-ASCII characters are emitted unescaped, exactly as
    ECMAScript's JSON.stringify does — RFC 8785 §3.2.2.2 requires escaping of
    control characters only and does NOT mandate unicode-escape sequences for non-ASCII, so
    this matches JCS implementations that serialize UTF-8 unescaped.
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
        return _jcs_float(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(_canonical(item) for item in value) + "]"
    if isinstance(value, dict):
        return "{" + ",".join(
            f"{_canonical(key)}:{_canonical(val)}"
            for key, val in sorted(value.items(), key=_jcs_key_sort)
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
    ``skills`` (list) are required; every record requires a non-empty string
    ``name``, a string ``description`` (MAY be empty — upstream publishes
    ~25 such records), and a unique non-empty string ``identifier`` — the
    identity key every payload has carried per-record-distinct since the
    first cache generation. Duplicate NAMES are legitimate (the same name
    published from different sources; the live upstream index carries
    thousands, and the long-served 2026-10-14 cache carried 5,629); duplicate
    or missing IDENTIFIERS make the payload unusable."""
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
    identifiers: set[str] = set()
    for record in skills:
        if not isinstance(record, dict):
            return False
        name = record.get("name")
        if not isinstance(name, str) or not name:
            return False
        description = record.get("description")
        if not isinstance(description, str):
            return False
        identifier = record.get("identifier")
        if not isinstance(identifier, str) or not identifier or identifier in identifiers:
            return False
        identifiers.add(identifier)
    return True


def _parse_timestamp(value: Any) -> Optional[datetime]:
    """ISO-8601 UTC — "...Z" or "...+00:00", optional fractional seconds
    (see _TIMESTAMP_RE); None for every other form."""
    if not isinstance(value, str) or not _TIMESTAMP_RE.fullmatch(value):
        return None
    try:
        return datetime.fromisoformat(value).astimezone(UTC)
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
    # GPT-r4-F1: canonicalization poison (NaN/Infinity/lone surrogates) makes an
    # envelope CORRUPT regardless of whether it bears metadata — a schema-valid
    # legacy body carrying such values must not dodge the digest contract by
    # returning early as LEGACY. Probe the digest first; a TypeError from the
    # probe with a non-poisoned body (non-string digest etc.) is not poison.
    try:
        catalog_digest({k: v for k, v in obj.items()
                        if k not in ("catalog_digest", "local_refresh_time")})
    except (TypeError, ValueError, UnicodeError, RecursionError):
        return ENVELOPE_CORRUPT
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
    # Epoch seconds of the last ETag confirmation bound to THESE exact bytes, or
    # None. Only a 304 (or the download that wrote the confirmed sidecar) sets
    # it; a replaced cache file loses it because the sidecar's sha256 is bound
    # to the bytes that were confirmed.
    confirmed_at: Optional[float] = field(repr=False, default=None)

    @property
    def payload_usable(self) -> bool:
        return self.payload is not None

    @property
    def fresh_anchor(self) -> Optional[float]:
        """Epoch seconds the max-age clock is measured from: the later of the
        upstream generation time and an ETag confirmation of these bytes."""
        anchors = []
        if self.generated_moment is not None:
            anchors.append(self.generated_moment.timestamp())
        if self.confirmed_at is not None:
            anchors.append(self.confirmed_at)
        return max(anchors) if anchors else None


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


def _attach_confirmation(view: CacheView, cache_file: Path,
                         raw: Optional[bytes]) -> CacheView:
    """Attach the ETag confirmation's timestamp when one is bound to exactly
    ``raw``. Only read when the generation's own age would otherwise force a
    refresh — a young generation needs neither the sidecar read nor the hash."""
    if raw is None or view.payload is None or view.envelope == ENVELOPE_CORRUPT \
            or view.generated_moment is None:
        return view
    age = time.time() - view.generated_moment.timestamp()
    if age <= HERMES_INDEX_MAX_AGE.total_seconds():
        return view
    validator = _read_validator(Path(cache_file), raw)
    if validator is not None:
        view.confirmed_at = validator.at
    return view


def read_cache_view(cache_file: Path) -> CacheView:
    """Read + classify the persistent file. Never raises for a damaged file.
    (Thin path wrapper; the classification itself is :func:`_view_from_bytes`
    so a view, its digest and the memo key can all come from ONE read — F3.)"""
    try:
        raw = Path(cache_file).read_bytes()
    except OSError:
        return CacheView(obj=None, envelope=ENVELOPE_MISSING, payload=None, generated_at=None)
    return _attach_confirmation(_view_from_bytes(raw), Path(cache_file), raw)


def refresh_needed(view: CacheView) -> bool:
    """REFRESH-ON-USE predicate: no usable payload at all, a corrupt envelope
    (forced), a generation time that is invalid/unknown (such a cache would
    otherwise stay stale forever), or a valid generation older than 14 days
    with no ETag confirmation of these bytes inside that window (a 304 to the
    If-None-Match validator restarts the age clock)."""
    if view.payload is None:
        return True
    if view.envelope == ENVELOPE_CORRUPT:
        return True
    if view.generated_moment is None:
        return True
    anchor = view.fresh_anchor
    if anchor is None:
        return True
    return time.time() - anchor > HERMES_INDEX_MAX_AGE.total_seconds()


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
                return _fetch_and_publish_bounded(cache_file)
            except RefreshFailure as exc:
                logger.debug("Hub index refresh failed (previous cache preserved): %s", exc)
                return RefreshOutcome(ok=False, reason=str(exc))
            except (OSError, TimeoutError) as exc:
                # run51 fold: a worker BaseException that is not RefreshFailure
                # (e.g. an OSError re-raised from the worker's err_box) must
                # honor the failure contract too — direct refresh_index callers
                # get a failed outcome, never a raise.
                logger.debug("Hub index refresh raised (previous cache preserved): %s", exc)
                return RefreshOutcome(ok=False, reason=f"refresh worker raised {type(exc).__name__}: {exc}")
    except (OSError, TimeoutError) as exc:
        # §2.4: the exclusive flock spans the WHOLE fetch->validate->replace
        # interval — a lock that cannot be acquired (timeout OR filesystem
        # error) means NO publication happens: the old cache stands, the
        # reason is surfaced. An unlocked fetch+publish would violate the
        # exclusivity clause; os.replace's atomicity does not substitute for it.
        return RefreshOutcome(ok=False, reason=f"refresh lock not acquired: {exc}")


def _fetch_and_prepare(cache_file: Path,
                       cancelled: Optional[threading.Event] = None) -> Path:
    """Worker half of the bounded refresh (GPT-r7): fetch, validate, and STAGE
    the candidate to a validated same-filesystem temp — everything except the
    replace. Publication (``os.replace``) is performed ONLY by the lock-owning
    caller in ``_fetch_and_publish_bounded``, so a timed-out or wedged worker
    is PHYSICALLY INCAPABLE of publishing. Cancellation is checked before
    staging AND re-checked after (discarding the staged temp); a cancellation
    landing in the final handoff window leaves an inert temp that the next
    successful publication sweeps — never a publication."""
    token = _FETCH_CACHE_FILE.set(cache_file)
    try:
        data = _fetch_index_payload()
    finally:
        _FETCH_CACHE_FILE.reset(token)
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
    if cancelled is not None and cancelled.is_set():
        # A superseded worker (overran the total fetch budget): stage nothing.
        raise RefreshFailure("fetch overran its total budget; publication cancelled")
    tmp = _stage_validated_temp(cache_file, envelope)
    if cancelled is not None and cancelled.is_set():
        # Best-effort hygiene: a cancellation that landed mid-staging still
        # leaves no staged candidate behind. (The temp is inert either way —
        # only the lock-owning caller can ever rename it — so a cancellation
        # landing in the final handoff window merely leaves an inert temp that
        # the next successful publication sweeps.)
        with suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise RefreshFailure("fetch overran its total budget; publication cancelled")
    return tmp


def _fetch_and_publish_bounded(cache_file: Path) -> RefreshOutcome:
    """GPT-r5-F2 + GPT-r7: run the fetch->validate->stage pipeline in a worker
    under a TOTAL wall-clock budget (HERMES_INDEX_FETCH_TOTAL); the CALLER —
    which owns the refresh flock — performs the os.replace. A worker that
    overruns the budget is cancelled and can NEVER publish afterwards (it has
    no replace step), so releasing the flock at the timeout is fail-closed:
    no lockless publication, no post-cancel replacement of a newer generation,
    no false "old cache preserved". A candidate staged by a timed-out worker is
    inert garbage; stale temps are swept best-effort on the next successful
    publication. The worker rides the caller's context so the fetch reuses the
    caller's resolution-pool SSRF client."""
    cancelled = threading.Event()
    # GPT-r5-F2 + pool sharing: a bare Thread starts with an EMPTY context, so
    # the worker could not see the caller's resolution-pool ContextVar and
    # would build a second SSRF-safe client. Propagate the caller's context
    # (pool, profile overrides) so the bounded fetch rides the SAME pool the
    # inspect/install opened.
    # Shared with the worker: _fetch_index_payload fills in the URL/ETag that
    # confirmed (or served) the payload so the lock-owning caller can write the
    # confirmation sidecar AFTER the replace, bound to the NEW file bytes.
    confirmation_box: dict = {}
    confirmation_token = _FETCH_CONFIRMATION.set(confirmation_box)
    caller_context = contextvars.copy_context()
    # The worker reads the box from its copied context; leave the caller's clean.
    _FETCH_CONFIRMATION.reset(confirmation_token)

    def _worker(candidate_box: list, err_box: list) -> None:
        try:
            candidate_box.append(_fetch_and_prepare(cache_file, cancelled=cancelled))
        except BaseException as exc:
            err_box.append(exc)

    candidate_box: list = []
    err_box: list = []
    worker = threading.Thread(
        target=lambda: caller_context.run(_worker, candidate_box, err_box), daemon=True)
    worker.start()
    worker.join(HERMES_INDEX_FETCH_TOTAL)
    if worker.is_alive() or not candidate_box:
        # Hard budget: cancel the worker and fail. Whether it is mid-fetch,
        # mid-validation, or staging its temp, it CANNOT publish afterwards.
        cancelled.set()
        if err_box:
            raise err_box[0]
        raise RefreshFailure(
            f"index fetch exceeded its total wall-clock budget "
            f"({HERMES_INDEX_FETCH_TOTAL:.0f}s); publication cancelled, old cache preserved")
    tmp = candidate_box[0]
    try:
        os.replace(tmp, cache_file)
        if confirmation_box and "url" in confirmation_box:
            with suppress(OSError):
                _write_confirmed(cache_file, confirmation_box["url"],
                                 confirmation_box.get("etag", ""),
                                 hashlib.sha256(cache_file.read_bytes()).hexdigest())
        # F10: durability — fsync the directory so the rename survives a crash
        with suppress(OSError):
            dfd = os.open(cache_file.parent, os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
    except OSError as exc:
        with suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise RefreshFailure(f"index cache publication failed: {exc}") from exc
    finally:
        # Best-effort sweep of inert temps abandoned by timed-out workers
        # (they can never publish; this is garbage collection, not safety).
        with suppress(OSError):
            now = time.time()
            for stale in cache_file.parent.glob(f".{cache_file.stem}.*.tmp"):
                try:
                    if now - stale.stat().st_mtime > 600:
                        stale.unlink()
                except OSError:
                    pass
    return RefreshOutcome(ok=True, published=True)


_FETCH_CACHE_FILE: contextvars.ContextVar[Optional[Path]] = contextvars.ContextVar(
    "hermes_index_fetch_cache_file", default=None)
_FETCH_CONFIRMATION: contextvars.ContextVar[Optional[dict]] = contextvars.ContextVar(
    "hermes_index_fetch_confirmation", default=None)


def _fetch_hermes_index(url: str, etag: str = "",
                        failures: Optional[list] = None) -> Optional[_Changed | _Unchanged]:
    """The index at ``url`` (conditional on ``etag`` when one is given), or None
    on any failure. gzip/deflate first, then identity; Brotli is deliberately
    NOT negotiated: the index is tens of MB and httpx's streaming Brotli decoder
    (brotlicffi, pinned for Discord attachments) raises DecodingError on
    payloads this size — which surfaced as a silently empty Skills Hub. The
    identity retry covers proxies that ignore the header and return Brotli
    anyway.

    Each host gets an equal share of the ONE 15 s fetch allowance
    (HERMES_INDEX_FETCH_BUDGET), and the identity retry counts against the same
    host's share — two stalled hosts must still fit the 30 s search fan-out.
    """
    deadline = time.monotonic() + HERMES_INDEX_FETCH_BUDGET / len(HERMES_INDEX_URLS)
    # A weak ETag (W/"...", which CDN77 sends with gzip) goes back byte for byte.
    conditional = {"If-None-Match": etag} if etag else {}
    last_decode_error: Optional[Exception] = None
    for accept_encoding in ("gzip, deflate", "identity"):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            resp = hub()._skills_hub_http_get(
                url, timeout=min(remaining, HERMES_INDEX_FETCH_TIMEOUT),
                headers={**conditional, "Accept-Encoding": accept_encoding},
            )
            if resp.status_code == 304 and etag:
                return _Unchanged()
            if resp.status_code != 200:
                if failures is not None:
                    failures.append(f"{url}: index endpoint returned HTTP {resp.status_code}")
                logger.debug("Hermes index fetch from %s returned %d", url, resp.status_code)
                return None
            # F2 (folded, actually applied): the per-phase httpx timeouts ARE the
            # fetch budget. A post-hoc total-deadline check was removed — it did
            # not bound the wall clock (it ran only after the full body arrived),
            # threw away completed downloads, and made a slow-link first run
            # lose the catalog it had just fetched. A slow trickling body now
            # degrades via the phase read timeout like any other failure.
            data = resp.json()
            if not (isinstance(data, dict) and isinstance(data.get("skills"), list)):
                if failures is not None:
                    failures.append(f"{url}: response was not a catalog payload")
                return None
            new_etag = resp.headers.get("ETag")
            return _Changed(data, new_etag if isinstance(new_etag, str) else "", url)
        except httpx.DecodingError as exc:
            logger.debug("Hermes index decode failed (%s, Accept-Encoding=%s): %s",
                         url, accept_encoding, exc)
            last_decode_error = exc
        except (httpx.HTTPError, ValueError, UnicodeError) as exc:  # F5: guarded guards, bad JSON/UTF-8
            if failures is not None:
                failures.append(f"{url}: index fetch failed: {type(exc).__name__}: {exc}")
            return None
    if last_decode_error is not None and failures is not None:
        failures.append(
            f"{url}: index decode failed on every encoding attempt: {last_decode_error}")
    return None


def _fetch_index_payload() -> dict:
    """Fetch the upstream index JSON from the first of HERMES_INDEX_URLS that
    answers, sending each host's own If-None-Match validator when the cached
    bytes were confirmed by it. A 304 returns the cached payload (the caller
    re-publishes it and records the new confirmation). Raises RefreshFailure
    on any failure.

    TIMEOUT SEMANTICS (DECLARED DEVIATION, GPT-r4-F2): the scalar timeout is
    httpx per-phase (connect/read/write inactivity), NOT a total wall-clock
    deadline — a peer trickling bytes before every read timeout could in
    principle hold the refresh lock longer. A post-hoc wall-clock deadline was
    evaluated and REJECTED (Claude-v2 F2: it bounds nothing while the lock is
    held, wastes completed downloads, and permanently starves first-run /
    slow-link users). The accepted bounds are: 15s shared by the hosts (a 7.5s
    per-host deadline, at most 10s per request), the 30s lock-acquisition bound, the 30s total wall-clock
    budget (caller-only replace: a timed-out worker is physically incapable of
    publishing), and one refresh attempt per content generation (the strict
    memo; failed generations are never retried while the bytes are unchanged)."""
    path = _FETCH_CACHE_FILE.get() or _hermes_index_cache_file()
    raw = _read_bytes(path)
    validator = _read_validator(path, raw) if raw is not None else None
    cached_body: Optional[dict] = None
    if validator is not None and raw is not None:
        try:
            parsed = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            parsed = None
        if isinstance(parsed, dict) and isinstance(parsed.get("skills"), list):
            cached_body = parsed
    # Each host issues its own ETags, so a validator goes back only to the URL that issued it.
    etags = {validator.url: validator.etag} if validator is not None else {}
    failures: list = []
    for url in HERMES_INDEX_URLS:
        outcome = _fetch_hermes_index(url, etags.get(url, ""), failures)
        if outcome is None:
            continue
        if isinstance(outcome, _Unchanged):
            if cached_body is None or validator is None:
                continue
            confirmation = _FETCH_CONFIRMATION.get()
            if confirmation is not None:
                confirmation.update({"url": validator.url, "etag": validator.etag})
            return cached_body
        confirmation = _FETCH_CONFIRMATION.get()
        if confirmation is not None:
            confirmation.update({"url": outcome.url, "etag": outcome.etag})
        return outcome.body
    raise RefreshFailure(
        "index fetch failed: " + ("; ".join(failures) if failures else "no host answered"))


def _stage_validated_temp(cache_file: Path, envelope: dict) -> Path:
    """Schema+JSON-validate the candidate to a same-filesystem temp file and
    return its path. OWNERSHIP TRANSFERS to the caller: only the caller may
    ``os.replace`` (or unlink) it. The previous generation survives any
    intermediate failure — nothing here touches the cache file itself."""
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
        return tmp
    except BaseException:
        with suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise


# ---------------------------------------------------------------------------
# Reader entry: refresh-on-use, memoized per file-content generation
# ---------------------------------------------------------------------------

_MEMO_LOCK = threading.RLock()  # reentrant: _memo_hit may evict under a held lock
_LOAD_MEMO: dict[str, tuple[str, Optional[float], IndexLoad]] = {}
# GPT-r5-F1: in-flight leader registry. Followers with the SAME (path, digest)
# share the leader's outcome instead of re-fetching (N callers -> exactly ONE
# upstream attempt per content generation, even under concurrency).
_INFLIGHT: dict[tuple[str, str], dict] = {}  # value: {"event": Event, "result": IndexLoad}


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


class _LeaderOutcome(NamedTuple):
    token: str
    result: IndexLoad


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

    # GPT-r4-F3 fold: the memo keys STRICTLY by the content digest of the bytes —
    # no stat pre-key (a same-inode/size/rewound-mtime rewrite must not serve a
    # stale memo result). F3's single-read rule still holds: this read builds
    # both the view and the digest.
    raw = _read_bytes(cache_file)
    file_digest = hashlib.sha256(raw).hexdigest() if raw is not None else None
    with _MEMO_LOCK:
        hit = _memo_hit(_LOAD_MEMO.get(key), file_digest)
    if hit is not None:
        return hit

    view = _attach_confirmation(_view_from_bytes(raw), cache_file, raw)
    inflight_key = (key, file_digest if file_digest is not None else "missing")
    leader_slot = None
    follower_slot = None
    if refresh_needed(view):
        # GPT-r5-F1: get-or-create under ONE lock acquisition. The thread that
        # CREATES the slot leads the single upstream attempt for this (path,
        # generation); every concurrent first load of the same bytes becomes a
        # follower that waits on the leader's event and consumes its outcome —
        # N simultaneous callers, ONE upstream request. A COMPLETED slot (event
        # set) is replaced by a fresh one: its outcome already lives in the
        # per-generation memo, and a re-lead re-checks freshness under the lock
        # before any fetch (a late arrival after publication costs nothing).
        with _MEMO_LOCK:
            slot = _INFLIGHT.get(inflight_key)
            if slot is not None and not slot["event"].is_set():
                follower_slot = slot  # a leader is running RIGHT NOW: wait
            else:
                leader_slot = {"event": threading.Event(), "result": None}
                _INFLIGHT[inflight_key] = leader_slot
        if follower_slot is not None:
            follower_slot["event"].wait(
                HERMES_INDEX_FETCH_TOTAL + HERMES_INDEX_LOCK_TIMEOUT)
            outcome = follower_slot["result"]
            if isinstance(outcome, _LeaderOutcome) and outcome.result is not None:
                return outcome.result  # the leader's served view IS ours
            # Leader unresponsive past every bound (its fetch budget and lock
            # wait are both smaller than this wait): serve what we already
            # hold rather than amplify upstream attempts — one attempt per
            # generation is the guarantee this fold exists to keep.
            with _MEMO_LOCK:
                hit = _memo_hit(_LOAD_MEMO.get(key), file_digest)
            if hit is not None:
                return hit
            if view.payload is not None:
                return _served_view_result(
                    view, status=STATUS_STALE, stamp=_stale_cause(view),
                    reason="refresh leader unresponsive")
            return _served_view_result(
                view, status=STATUS_UNAVAILABLE, stamp="",
                reason="refresh leader unresponsive")
    else:
        leader_slot = None
    try:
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
            served = _attach_confirmation(_view_from_bytes(served_raw), cache_file, served_raw)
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
            anchor_view = served if served is not None else view
            anchor = anchor_view.fresh_anchor
            if anchor is not None:
                expires_at = anchor + HERMES_INDEX_MAX_AGE.total_seconds()
        token = result_digest if result_digest is not None else "missing"
        with _MEMO_LOCK:
            _LOAD_MEMO[key] = (token, expires_at, result)
            # GPT-r5-F1: release followers of OUR (path, generation) slot with the
            # outcome (they serve the same result without a second fetch).
            if leader_slot is not None and _INFLIGHT.get(inflight_key) is leader_slot:
                leader_slot["result"] = _LeaderOutcome(token, result)
                leader_slot["event"].set()
                if len(_INFLIGHT) > 64:  # bound: drop only COMPLETED entries
                    for k2, sl2 in list(_INFLIGHT.items()):
                        if sl2["event"].is_set():
                            _INFLIGHT.pop(k2, None)
        return result
    finally:
        # run51 fold: a leader that dies before its memo-store tail must not
        # strand followers for the full bounded wait — release them with the
        # unresponsive marker; they re-check the memo and serve the held view.
        if leader_slot is not None and not leader_slot["event"].is_set():
            leader_slot["result"] = _LeaderOutcome(None, None)
            leader_slot["event"].set()


def _stale_cause(view: CacheView) -> str:
    """Human cause for a stale serve (design 2.1: stamped, never silent)."""
    if view.envelope == ENVELOPE_CORRUPT:
        return "cache envelope corrupt"
    if view.generated_moment is None:
        return "generation time unknown/invalid"
    return "catalog older than 14 days"
