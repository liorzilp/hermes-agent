
"""Item-8 build 3 drill suite: the honest hub index (hub-cache semantics).

Covers the sealed design's predicates and the full consumer matrix:

* envelope states (legacy / valid / corrupt) and the RFC 8785-subset digest;
* the publication predicate (usable payload + valid generation time, nothing else
  publishes; every failure preserves the previous cache);
* refresh-on-use (bounded, one attempt per generation) with stale-serve + stamps;
* the single-writer atomic publication under the sidecar flock;
* the consumer-matrix rows (CLI search/list/install/sync, web install/update/
  updates/official/sources/search, the catalog agent tool), including the
  REQUIRED test per reader row: usable-but-time-invalid cache SERVED STALE with a
  stamp (never a failure); only the absence of a usable payload is a failure;
  the mixed command exits non-zero with its local half's outcome preserved;
* the MECHANIZED gate: every module that opens/reads the cache path must be
  dispositioned, and the CLI module must remain a non-reader.
"""

import fcntl
import json
import threading
from datetime import datetime, timedelta, timezone, UTC
from io import StringIO
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest
from rich.console import Console

import tools.skills_hub as hub
import tools.skills_hub_index as hub_index
from tools.skills_hub_github import GitHubAuth
from tools.skills_hub_index import (
    ENVELOPE_CORRUPT, ENVELOPE_LEGACY, ENVELOPE_MISSING, ENVELOPE_VALID,
    HERMES_INDEX_FETCH_TIMEOUT, STATUS_FRESH, STATUS_STALE, STATUS_UNAVAILABLE,
    catalog_digest, canonical_json, classify_envelope, generation_time,
    is_usable_catalog_payload, load_index, read_cache_view, refresh_index,
    refresh_needed,
)
from tools.skills_hub_official import HermesIndexSource
from tools.skills_hub_search import hub_index_status

_NOW = datetime.now(UTC)


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _fresh_load_memo():
    """One refresh attempt per FILE GENERATION per process — clear between tests."""
    hub_index.clear_load_memo()
    yield
    hub_index.clear_load_memo()


@pytest.fixture
def hub_env(monkeypatch, tmp_path):
    """Isolated hub paths (mirror of tests/hermes_cli/test_skills_hub.py::hub_env)."""
    hub_dir = tmp_path / "skills" / ".hub"
    monkeypatch.setattr(hub, "SKILLS_DIR", tmp_path / "skills")
    monkeypatch.setattr(hub, "HUB_DIR", hub_dir)
    monkeypatch.setattr(hub, "LOCK_FILE", hub_dir / "lock.json")
    monkeypatch.setattr(hub, "QUARANTINE_DIR", hub_dir / "quarantine")
    monkeypatch.setattr(hub, "AUDIT_LOG", hub_dir / "audit.log")
    monkeypatch.setattr(hub, "TAPS_FILE", hub_dir / "taps.json")
    monkeypatch.setattr(hub, "INDEX_CACHE_DIR", hub_dir / "index-cache")
    return hub_dir


@pytest.fixture
def cache_file(hub_env):
    return hub.INDEX_CACHE_DIR / "hermes-index.json"


def make_payload(**overrides):
    """A schema-valid catalog payload with a fresh (time-valid) generation."""
    payload = {
        "version": 1,
        "skill_count": 2,
        "generated_at": hub_index.format_utc_timestamp(_NOW),
        "skills": [
            {"name": "alpha", "description": "First", "identifier": "skills-sh/alpha"},
            {"name": "beta", "description": "Second", "identifier": "skills-sh/beta"},
        ],
    }
    payload.update(overrides)
    return payload


def seed_cache(path: Path, payload: dict, *, envelope: bool = True) -> dict:
    """Write a cache file; with envelope=True in the writer's mandated format."""
    obj = dict(payload)
    if envelope:
        obj["catalog_digest"] = catalog_digest(obj)
        obj["local_refresh_time"] = hub_index.format_utc_timestamp(_NOW)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj), encoding="utf-8")
    hub_index.clear_load_memo()
    return obj


def seed_default_index(payload: dict | None = None):
    """Seed the ACTIVE home's hub index (for consumers that resolve the path live)."""
    from tools.skills_hub_index import _hermes_index_cache_file
    return seed_cache(_hermes_index_cache_file(), payload or make_payload())


def make_source():
    return HermesIndexSource(MagicMock(spec=GitHubAuth))


def _console() -> Console:
    return Console(file=StringIO(), force_terminal=False, color_system=None, width=200)


def _console_out(console: Console) -> str:
    return console.file.getvalue()


# ---------------------------------------------------------------------------
# Predicates: payload, generation time, envelope
# ---------------------------------------------------------------------------

class TestCanonicalJsonAndDigest:
    def test_recursive_code_point_key_order_and_minimal_escaping(self):
        assert canonical_json({"b": 1, "a": [True, False, None, 'x"y\\'], "é": "z"}) == \
            '{"a":[true,false,null,"x\\"y\\\\"],"b":1,"é":"z"}'

    def test_unsupported_types_are_rejected(self):
        with pytest.raises(TypeError):
            canonical_json({"t": object()})
        with pytest.raises(TypeError):
            canonical_json(float("nan"))

    def test_bool_is_never_serialized_as_int(self):
        assert canonical_json({"a": True, "b": 1}) == '{"a":true,"b":1}'

    def test_digest_covers_the_payload_projection_only(self):
        payload = make_payload()
        assert catalog_digest(payload) == catalog_digest(dict(payload))
        with_meta = {**payload, "catalog_digest": "0" * 64,
                     "local_refresh_time": "2020-01-01T00:00:00Z"}
        assert catalog_digest(with_meta) == catalog_digest(payload)
        changed = {**payload, "skill_count": 3,
                   "skills": [*payload["skills"], {"name": "gamma", "description": "Third"}]}
        assert catalog_digest(changed) != catalog_digest(payload)


class TestUsableCatalogPayload:
    def test_accepts_schema_valid(self):
        assert is_usable_catalog_payload(make_payload())

    @pytest.mark.parametrize("mutation", [
        {"version": None}, {"version": "1"}, {"version": True}, {"version": 1.0},
        {"skill_count": 3}, {"skill_count": None}, {"skill_count": "2"},
        {"skills": {"alpha": {}}, "skill_count": 1},
        {"skills": [{"name": "a", "description": "d"}]},                      # missing identifier
        {"skills": [{"name": "a", "identifier": "official/a"}]},                # missing description
        {"skills": [{"name": 1, "description": "d", "identifier": "x/a"}]},    # non-str name
        {"skills": [{"name": "a", "description": "d", "identifier": 123}]},     # non-str identifier
        {"skills": [{"name": "", "description": "d", "identifier": "x/a"}]},   # empty name
        {"skills": [{"name": "a", "description": "d", "identifier": ""}]},     # empty identifier
        {"skills": [{"name": "a", "description": "d", "identifier": "x/a"},
                    {"name": "b", "description": "d", "identifier": "x/a"}]},  # duplicate identifier
        {"skills": [{"name": "a", "description": None, "identifier": "x/a"}]},  # non-str description
        {"skills": ["not-a-record"]},
    ])
    def test_rejects_schema_violations(self, mutation):
        payload = make_payload()
        if "skills" in mutation and isinstance(mutation["skills"], list) and \
                "skill_count" not in mutation:
            mutation = {**mutation, "skill_count": len(mutation["skills"])}
        mutated = {**payload, **mutation}
        assert not is_usable_catalog_payload(mutated), mutation

    def test_real_payload_shape_is_usable(self):
        """The live upstream shape that the name-uniqueness rule wrongly
        rejected (2026-12-15 post-close defect): the same NAME published from
        different sources (9,249 duplicates in the live index; 5,629 already
        served by the 2026-10-14 cache), a per-record-distinct IDENTIFIER, and
        a handful of empty descriptions — all legitimate."""
        payload = {
            "version": 1,
            "skill_count": 4,
            "generated_at": hub_index.format_utc_timestamp(_NOW),
            "skills": [
                {"name": "1password", "description": "official op CLI setup",
                 "identifier": "official/security/1password", "source": "official"},
                {"name": "1password", "description": "community mirror",
                 "identifier": "community/1password", "source": "community"},
                {"name": "empty-desc", "description": "",
                 "identifier": "official/tools/empty-desc"},
                {"name": "beta", "description": "Second", "identifier": "skills-sh/beta"},
            ],
        }
        assert is_usable_catalog_payload(payload)

    def test_duplicate_names_without_distinct_identifiers_are_unusable(self):
        payload = make_payload()
        dup_name_same_id = [
            {"name": "alpha", "description": "First", "identifier": "skills-sh/alpha"},
            {"name": "alpha", "description": "Twin", "identifier": "skills-sh/alpha"},
        ]
        mutated = {**payload, "skills": dup_name_same_id, "skill_count": 2}
        assert not is_usable_catalog_payload(mutated)

    def test_non_dict_payload_is_unusable(self):
        assert not is_usable_catalog_payload(["skills"])
        assert not is_usable_catalog_payload(None)


class TestGenerationTime:
    def test_invalid_timestamp_forms_are_rejected(self):
        good = hub_index.format_utc_timestamp(_NOW)
        assert generation_time(good) is not None
        for bad in (None, 123, "2026-01-01 00:00:00", "2026-01-01T00:00:00",
                    "2026-13-40T00:00:00Z"):
            assert generation_time(bad) is None, bad

    def test_upstream_real_forms_are_valid(self):
        """2026-12-15 fold: the live upstream publishes fractional seconds with
        an explicit +00:00 offset ("2026-12-15T06:41:06.650495+00:00" — the
        strict Z-only rule rejected every real generation, leaving the cache
        permanently time-invalid). Both real forms now parse; naive datetimes
        and non-UTC offsets stay rejected."""
        assert generation_time("2026-12-15T06:41:06.650495+00:00") is not None
        assert generation_time("2026-12-15T06:41:06Z") is not None
        assert generation_time("2026-12-15T06:41:06.5Z") is not None
        for bad in ("2026-12-15T06:41:06",                # naive
                    "2026-12-15T08:41:06+02:00",          # non-UTC offset
                    "2026-12-15 06:41:06.650495+00:00"):   # space separator
            assert generation_time(bad) is None, bad

    def test_near_future_within_tolerance_is_valid(self):
        soon = hub_index.format_utc_timestamp(_NOW + timedelta(minutes=4))
        assert generation_time(soon) is not None

    def test_far_future_is_invalid(self):
        ahead = hub_index.format_utc_timestamp(_NOW + timedelta(hours=1))
        assert generation_time(ahead) is None


class TestEnvelopeStates:
    def test_legacy_both_fields_absent(self):
        assert classify_envelope(make_payload()) == ENVELOPE_LEGACY

    def test_valid(self, tmp_path):
        obj = seed_cache(tmp_path / "x.json", make_payload())
        assert classify_envelope(obj) == ENVELOPE_VALID

    def test_corrupt_variants(self, tmp_path):
        obj = seed_cache(tmp_path / "x.json", make_payload())
        assert classify_envelope({**obj, "catalog_digest": "ff"}) == ENVELOPE_CORRUPT
        assert classify_envelope({**obj, "local_refresh_time": 7}) == ENVELOPE_CORRUPT
        assert classify_envelope({**obj, "local_refresh_time": "2020-01-01 00:00:00"}) == ENVELOPE_CORRUPT
        assert classify_envelope({**obj, "catalog_digest": "0" * 64}) == ENVELOPE_CORRUPT  # mismatch
        assert classify_envelope({**obj, "catalog_digest": "F" * 64}) == ENVELOPE_CORRUPT  # not lowercase-hex-shaped
        halfway = {k: v for k, v in obj.items() if k != "local_refresh_time"}
        assert classify_envelope(halfway) == ENVELOPE_CORRUPT
        assert classify_envelope([1, 2]) == ENVELOPE_MISSING


# ---------------------------------------------------------------------------
# Reader + writer (row 8): publication predicate, preservation, bounds
# ---------------------------------------------------------------------------

def _patch_fetch(monkeypatch, payload=None, error=None, calls=None):
    def fake_get(url, **kwargs):
        if calls is not None:
            calls.append(kwargs)
        if error is not None:
            raise error
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = payload
        return resp
    monkeypatch.setattr(hub, "_skills_hub_http_get", fake_get)
    return fake_get


class TestPublisher:
    def test_successful_refresh_publishes_a_valid_envelope(self, monkeypatch, cache_file):
        _patch_fetch(monkeypatch, payload=make_payload())
        result = load_index(cache_file)
        assert result.ok and result.status == STATUS_FRESH
        stored = json.loads(cache_file.read_text(encoding="utf-8"))
        assert classify_envelope(stored) == ENVELOPE_VALID
        assert stored["catalog_digest"] == catalog_digest(stored)
        assert result.local_refresh_time == stored["local_refresh_time"]

    def test_fetch_is_bounded_and_never_negotiates_brotli(self, monkeypatch, cache_file):
        calls: list = []
        _patch_fetch(monkeypatch, payload=make_payload(), calls=calls)
        load_index(cache_file)
        assert calls, "refresh must have fetched"
        # The 15s allowance is shared across HERMES_INDEX_URLS: a host gets its share.
        share = hub_index.HERMES_INDEX_FETCH_BUDGET / len(hub_index.HERMES_INDEX_URLS)
        assert calls[0]["timeout"] == pytest.approx(share, abs=0.05)
        assert calls[0]["timeout"] <= HERMES_INDEX_FETCH_TIMEOUT
        encodings = [c["headers"]["Accept-Encoding"] for c in calls]
        assert encodings[0] == "gzip, deflate", encodings
        for accept in encodings:
            assert "br" not in [t.strip() for t in accept.split(",")]

    def test_decoding_error_falls_through_to_identity(self, monkeypatch, cache_file):
        attempts: list = []

        def flaky_get(url, **kwargs):
            attempts.append(kwargs["headers"]["Accept-Encoding"])
            if kwargs["headers"]["Accept-Encoding"] == "gzip, deflate":
                raise httpx.DecodingError("brotli boom")
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = make_payload()
            return resp
        monkeypatch.setattr(hub, "_skills_hub_http_get", flaky_get)
        result = load_index(cache_file)
        assert result.ok and result.status == STATUS_FRESH
        assert attempts == ["gzip, deflate", "identity"]

    def test_schema_valid_payload_with_missing_generation_time_never_publishes(
            self, monkeypatch, cache_file):
        _patch_fetch(monkeypatch, payload=make_payload(generated_at=None))
        result = load_index(cache_file)
        assert result.status == STATUS_UNAVAILABLE and result.payload is None
        assert "generation time" in result.reason
        assert not cache_file.exists(), "a failed refresh publishes nothing"

    def test_non_utc_and_unparsable_generation_times_are_rejected(self, monkeypatch, cache_file):
        # 2026-12-15 fold: "+00:00" (with or without fractional seconds) is
        # the live upstream form and is ACCEPTED; naive, non-UTC, and
        # unparsable forms stay rejected.
        for bad in ("2026-01-01T00:00:00", "2026-01-01T00:00:00+02:00", "Jan 1 2026"):
            _patch_fetch(monkeypatch, payload=make_payload(generated_at=bad))
            hub_index.clear_load_memo()
            result = load_index(cache_file.with_suffix(f".{abs(hash(bad))}.json"))
            assert result.payload is None and "generation time" in result.reason
        for good in ("2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00.123Z"):
            _patch_fetch(monkeypatch, payload=make_payload(generated_at=good))
            hub_index.clear_load_memo()
            result = load_index(cache_file.with_suffix(f".{abs(hash(good))}.json"))
            assert result.payload is not None, good

    def test_far_future_generation_time_is_rejected(self, monkeypatch, cache_file):
        ahead = hub_index.format_utc_timestamp(_NOW + timedelta(days=2))
        _patch_fetch(monkeypatch, payload=make_payload(generated_at=ahead))
        result = load_index(cache_file)
        assert result.payload is None and "generation time" in result.reason

    def test_unusable_response_is_rejected_and_old_cache_preserved(self, monkeypatch, cache_file):
        seed_cache(cache_file, make_payload(generated_at="junk-generation"))
        before = cache_file.read_text(encoding="utf-8")
        _patch_fetch(monkeypatch, payload={"skills": [{"name": "x"}]})
        result = load_index(cache_file)
        assert result.ok and result.status == STATUS_STALE
        assert cache_file.read_text(encoding="utf-8") == before

    def test_transport_failure_preserves_the_old_cache(self, monkeypatch, cache_file):
        seed_cache(cache_file, make_payload(generated_at="junk-generation"))
        before = cache_file.read_text(encoding="utf-8")
        _patch_fetch(monkeypatch, error=httpx.ConnectError("offline"))
        result = load_index(cache_file)
        assert result.status == STATUS_STALE
        assert cache_file.read_text(encoding="utf-8") == before

    def test_write_failure_preserves_the_old_cache(self, monkeypatch, cache_file):
        seed_cache(cache_file, make_payload(generated_at="junk-generation"))
        before = cache_file.read_text(encoding="utf-8")
        _patch_fetch(monkeypatch, payload=make_payload())
        failures: list = []

        def broken_replace(src, dst, *args, **kwargs):
            failures.append(dst)
            raise OSError("disk full")
        monkeypatch.setattr(hub_index.os, "replace", broken_replace)
        result = load_index(cache_file)
        assert result.status == STATUS_STALE and failures
        assert cache_file.read_text(encoding="utf-8") == before


class TestRefreshOnUse:
    def test_usable_but_time_invalid_cache_is_served_stale_never_failed(
            self, monkeypatch, cache_file):
        seed_cache(cache_file, make_payload(generated_at="not-a-timestamp"))
        _patch_fetch(monkeypatch, error=httpx.ConnectError("offline"))
        result = load_index(cache_file)
        assert result.status == STATUS_STALE and result.ok
        assert result.payload["skills"][0]["name"] == "alpha"
        assert "generation time unknown/invalid" in result.stamp
        assert "served stale" in result.stamp_line()

    def test_generation_older_than_14_days_is_stale_and_named(self, monkeypatch, cache_file):
        old = hub_index.format_utc_timestamp(_NOW - timedelta(days=20))
        seed_cache(cache_file, make_payload(generated_at=old))
        _patch_fetch(monkeypatch, error=httpx.ConnectError("offline"))
        result = load_index(cache_file)
        assert result.status == STATUS_STALE and result.ok
        assert "older than 14 days" in result.stamp_line() and old in result.stamp_line()

    def test_corrupt_envelope_forces_refresh_and_wholesale_replaces(
            self, monkeypatch, cache_file):
        seeded = seed_cache(cache_file, make_payload())
        corrupted = {**seeded, "catalog_digest": "ab" * 32}
        cache_file.write_text(json.dumps(corrupted), encoding="utf-8")
        good = make_payload(skill_count=1, skills=[{"name": "new", "description": "Fresh",
                                                     "identifier": "skills-sh/new"}])
        _patch_fetch(monkeypatch, payload=good)
        result = load_index(cache_file)
        assert result.status == STATUS_FRESH and result.envelope == ENVELOPE_VALID
        assert result.payload["skill_count"] == 1
        assert classify_envelope(json.loads(cache_file.read_text(encoding="utf-8"))) == ENVELOPE_VALID

    def test_corrupt_envelope_with_failed_refresh_still_serves_the_payload(
            self, monkeypatch, cache_file):
        seed_cache(cache_file, make_payload())
        seeded = json.loads(cache_file.read_text(encoding="utf-8"))
        cache_file.write_text(json.dumps({**seeded, "local_refresh_time": 42}), encoding="utf-8")
        hub_index.clear_load_memo()
        _patch_fetch(monkeypatch, error=httpx.ConnectError("offline"))
        result = load_index(cache_file)
        assert result.ok and result.status == STATUS_STALE
        assert "envelope corrupt" in result.stamp_line()

    def test_legacy_cache_with_valid_generation_needs_no_refresh(self, monkeypatch, cache_file):
        seed_cache(cache_file, make_payload(), envelope=False)
        def exploding_get(url, **kw):
            raise AssertionError("a legacy cache with a fresh generation must not fetch")
        monkeypatch.setattr(hub, "_skills_hub_http_get", exploding_get)
        result = load_index(cache_file)
        assert result.ok and result.envelope == ENVELOPE_LEGACY
        assert result.digest_label == "legacy" and result.catalog_digest == catalog_digest(result.payload)

    def test_legacy_cache_is_wholesale_replaced_on_first_successful_refresh(
            self, monkeypatch, cache_file):
        seed_cache(cache_file, make_payload(
            skill_count=1, skills=[{"name": "old", "description": "Old",
                                    "identifier": "skills-sh/old"}],
            generated_at=hub_index.format_utc_timestamp(_NOW - timedelta(days=30))),
            envelope=False)
        _patch_fetch(monkeypatch, payload=make_payload())
        result = load_index(cache_file)
        assert result.envelope == ENVELOPE_VALID
        stored = json.loads(cache_file.read_text(encoding="utf-8"))
        assert stored["skills"][0]["name"] == "alpha"
        assert set(hub_index.ENVELOPE_METADATA_KEYS) <= set(stored)

    def test_missing_cache_and_failed_refresh_is_an_explicit_failure(
            self, monkeypatch, cache_file):
        _patch_fetch(monkeypatch, error=httpx.ConnectError("offline"))
        result = load_index(cache_file)
        assert result.status == STATUS_UNAVAILABLE and result.payload is None
        assert "offline" in result.reason
        assert result.stamp_line().startswith("hub catalog unavailable:")

    def test_one_refresh_attempt_per_file_generation(self, monkeypatch, cache_file):
        calls: list = []
        attempts: list = []
        real_refresh = hub_index.refresh_index

        def counting_refresh(cf, *args, **kwargs):
            attempts.append(cf)
            return real_refresh(cf, *args, **kwargs)

        monkeypatch.setattr(hub_index, "refresh_index", counting_refresh)
        _patch_fetch(monkeypatch, error=httpx.ConnectError("offline"), calls=calls)
        load_index(cache_file)
        load_index(cache_file)
        load_index(cache_file)
        assert len(attempts) == 1, "no retry storm: one attempt per generation"
        # ONE refresh attempt walks the host list once (mirror, then docs).
        assert len(calls) == len(hub_index.HERMES_INDEX_URLS)

    def test_successful_publication_ends_the_retry_stop(self, monkeypatch, cache_file):
        calls: list = []
        _patch_fetch(monkeypatch, payload=make_payload(), calls=calls)
        load_index(cache_file)
        load_index(cache_file)
        assert len(calls) == 1

    def test_reader_prefers_time_invalid_over_missing(self, monkeypatch, cache_file):
        """A usable-but-time-invalid cache NEVER reads as 'no usable payload'."""
        seed_cache(cache_file, make_payload(generated_at="junk"))
        _patch_fetch(monkeypatch, error=httpx.ConnectError("offline"))
        result = load_index(cache_file)
        assert result.ok and result.skill_count == 2

    def test_refresh_needed_truth_table(self, monkeypatch, cache_file):
        fresh_view = read_cache_view(cache_file)  # missing file
        assert refresh_needed(fresh_view)
        seeded = seed_cache(cache_file, make_payload())
        assert not refresh_needed(read_cache_view(cache_file))
        old = hub_index.format_utc_timestamp(_NOW - timedelta(days=15))
        seed_cache(cache_file, make_payload(generated_at=old))
        assert refresh_needed(read_cache_view(cache_file))
        moment = generation_time(seeded["generated_at"])
        assert refresh_needed(hub_index.CacheView(
            obj=dict(seeded), envelope=ENVELOPE_CORRUPT, payload=seeded,
            generated_at=seeded["generated_at"], generated_moment=moment))


class TestSidecarFlock:
    def test_refresh_holds_the_lock_across_fetch(self, monkeypatch, cache_file):
        started, release = threading.Event(), threading.Event()
        outcome = {}

        def blocking_get(url, **kwargs):
            started.set()
            release.wait(10)
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = make_payload()
            return resp

        monkeypatch.setattr(hub, "_skills_hub_http_get", blocking_get)
        worker = threading.Thread(
            target=lambda: outcome.__setitem__("result", refresh_index(cache_file)))
        worker.start()
        assert started.wait(10)
        lock_path = cache_file.with_name(cache_file.name + ".lock")
        assert lock_path.exists()
        with open(lock_path, "a+", encoding="utf-8") as probe:
            with pytest.raises((BlockingIOError, OSError)):
                fcntl.flock(probe.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        release.set()
        worker.join(15)
        assert not worker.is_alive()
        assert outcome["result"].ok and outcome["result"].published
        assert cache_file.exists()

    def test_freshness_recheck_under_the_lock_avoids_a_redundant_fetch(
            self, monkeypatch, cache_file):
        seed_cache(cache_file, make_payload())
        acquired = threading.Event()
        release = threading.Event()

        def hold_lock_then_check():
            from hermes_cli.auth import _file_lock
            with _file_lock(cache_file.with_name(cache_file.name + ".lock"),
                            threading.local(), 10.0, "test lock"):
                acquired.set()
                release.wait(10)
            outcome = refresh_index(cache_file)  # fetch must NOT run
            assert outcome.ok and not outcome.published

        def exploding_get(url, **kw):
            raise AssertionError("freshness re-check must skip the fetch")
        monkeypatch.setattr(hub, "_skills_hub_http_get", exploding_get)
        worker = threading.Thread(target=hold_lock_then_check)
        worker.start()
        assert acquired.wait(10)
        release.set()
        worker.join(15)
        assert not worker.is_alive()


# ---------------------------------------------------------------------------
# Consumer matrix rows 1-4 (CLI)
# ---------------------------------------------------------------------------

class TestCliSearchRow:
    def test_stale_cache_is_served_with_a_stamp(self, monkeypatch, cache_file):
        seed_cache(cache_file, make_payload(generated_at="junk-generation"))
        _patch_fetch(monkeypatch, error=httpx.ConnectError("offline"))
        monkeypatch.setattr("hermes_cli.skills_hub._sources", lambda: [make_source()])
        console = _console()
        result = __import__("hermes_cli.skills_hub", fromlist=["do_search"]).do_search(
            "alpha", console=console)
        out = _console_out(console)
        assert result is not False
        assert "served stale" in out and "generation time unknown/invalid" in out
        assert "alpha" in out  # rows from the stale payload really served

    def test_no_usable_payload_fails_explicitly_without_implying_a_count(
            self, monkeypatch, cache_file):
        _patch_fetch(monkeypatch, error=httpx.ConnectError("offline"))
        monkeypatch.setattr("hermes_cli.skills_hub._sources", lambda: [make_source()])
        from hermes_cli.skills_hub import do_search
        console = _console()
        assert do_search("alpha", console=console) is False
        out = _console_out(console)
        assert "hub catalog unavailable" in out and "offline" in out
        assert "result(s)" not in out and "No skills found" not in out


class TestCliListRow:
    def _patch_listing(self, monkeypatch):
        class _Lock:
            def list_installed(self):
                return [{"name": "alpha", "source": "skills-sh", "trust_level": "community",
                         "install_path": "alpha"}]
        monkeypatch.setattr(hub, "HubLockFile", _Lock)
        monkeypatch.setattr("tools.skills_tool._skill_catalog", lambda **kw: [])

    def test_labels_differ_by_source_and_stale_catalog_is_stamped(
            self, monkeypatch, cache_file):
        seed_cache(cache_file, make_payload(generated_at="junk-generation"))
        _patch_fetch(monkeypatch, error=httpx.ConnectError("offline"))
        self._patch_listing(monkeypatch)
        from hermes_cli.skills_hub import do_list
        hub_console = _console()
        assert do_list(source_filter="hub", console=hub_console) is not False
        hub_out = _console_out(hub_console)
        assert "hub catalog (2)" in hub_out
        assert "served stale" in hub_out and "installed" in hub_out
        all_console = _console()
        do_list(source_filter="all", console=all_console)
        all_out = _console_out(all_console)
        assert "hub catalog (" not in all_out
        assert "hub-installed" in all_out

    def test_no_usable_payload_is_an_explicit_failure(self, monkeypatch, cache_file):
        _patch_fetch(monkeypatch, error=httpx.ConnectError("offline"))
        self._patch_listing(monkeypatch)
        from hermes_cli.skills_hub import do_list
        console = _console()
        assert do_list(source_filter="hub", console=console) is False
        out = _console_out(console)
        assert "hub catalog unavailable" in out
        assert "hub catalog (" not in out


class TestCliInstallRow:
    def _wire_install(self, monkeypatch, tmp_path):
        from tools.skills_hub_models import SkillBundle, SkillMeta

        bundle = SkillBundle(name="alpha", files={"SKILL.md": "# alpha"}, source="skills-sh",
                             identifier="skills-sh/alpha", trust_level="community")
        meta = SkillMeta(name="alpha", description="First", source="skills-sh",
                         identifier="skills-sh/alpha", trust_level="community")
        q_path = tmp_path / "skills" / ".hub" / "quarantine" / "stage" / "alpha"
        q_path.mkdir(parents=True)
        install_calls = []

        def fake_resolve(identifier, sources):
            return meta, bundle, sources[0]

        def fake_install(q, name, category, bundle_arg, result):
            dest = tmp_path / "skills" / "alpha"
            dest.mkdir(parents=True, exist_ok=True)
            install_calls.append(name)
            return dest

        class _Lock:
            def get_installed(self, name):
                return None

        monkeypatch.setattr("hermes_cli.skills_hub._resolve_source_meta_and_bundle", fake_resolve)
        monkeypatch.setattr(hub, "HubLockFile", _Lock)
        monkeypatch.setattr("tools.skills_hub_install.quarantine_bundle", lambda b: q_path)
        monkeypatch.setattr("tools.skills_hub_install.discard_quarantine", lambda q: None)
        monkeypatch.setattr("tools.skills_hub_install.install_from_quarantine", fake_install)
        monkeypatch.setattr("tools.skills_guard.scan_skill_cached",
                            lambda *a, **kw: (MagicMock(verdict="safe", findings=[]),
                                              {"fresh": True, "scanner_version": "t",
                                               "bundle_hash": "h", "source_url": "u",
                                               "scanned_at": "s", "rules": []}))
        monkeypatch.setattr("tools.skills_guard.format_scan_report", lambda result: "scan ok")
        monkeypatch.setattr("tools.skills_guard.should_allow_install",
                            lambda result, force=False: (True, "ok"))
        return install_calls

    def test_confirm_prompt_shows_the_generation_of_a_stale_catalog(
            self, monkeypatch, cache_file, tmp_path):
        seed_cache(cache_file, make_payload(
            generated_at=hub_index.format_utc_timestamp(_NOW - timedelta(days=30))))
        _patch_fetch(monkeypatch, error=httpx.ConnectError("offline"))
        monkeypatch.setattr("hermes_cli.skills_hub._sources", lambda: [make_source()])
        self._wire_install(monkeypatch, tmp_path)
        monkeypatch.setattr("hermes_cli.skills_hub._confirm", lambda: True)
        from hermes_cli.skills_hub import do_install
        console = _console()
        # hermes-index/: official v1.1.2 refuses the unsearched skills.sh/ClawHub registries at
        # install and narrows adapters to the identifier's registry; this fixture source is the index.
        assert do_install("hermes-index/alpha", console=console, skip_confirm=False) is True
        out = _console_out(console)
        assert "served stale" in out and "older than 14 days" in out
        assert "generated" in out

    def test_resolution_against_an_unusable_catalog_fails_explicitly(
            self, monkeypatch, cache_file, tmp_path):
        _patch_fetch(monkeypatch, error=httpx.ConnectError("offline"))
        monkeypatch.setattr("hermes_cli.skills_hub._sources", lambda: [make_source()])
        self._wire_install(monkeypatch, tmp_path)
        from hermes_cli.skills_hub import do_install
        console = _console()
        assert do_install("alpha", console=console, skip_confirm=True) is False
        assert "hub catalog unavailable" in _console_out(console)

    def test_row3_short_name_resolving_via_another_source_installs_offline(
            self, monkeypatch, cache_file, tmp_path):
        """Row 3 fold: an OFFLINE short name that ANOTHER source resolves
        installs successfully (the hub-catalog gate fires only when NOTHING
        resolves — resolution-first semantics)."""
        _patch_fetch(monkeypatch, error=httpx.ConnectError("offline"))

        class _AltSource:
            SOURCE_ID = "alt"

            def search(self, query, *a, **k):
                rec = MagicMock()
                rec.identifier = "alt/alpha"
                rec.name = "alpha"
                rec.source = self.SOURCE_ID
                return [rec]

            def get(self, identifier, *a, **k):
                from tools.skills_hub_models import SkillBundle
                return SkillBundle(name="alpha", files={"SKILL.md": "# alpha"},
                                   source=self.SOURCE_ID, identifier="alt/alpha",
                                   trust_level="community")

            def source_id(self):
                return self.SOURCE_ID

        monkeypatch.setattr("hermes_cli.skills_hub._sources",
                            lambda: [make_source(), _AltSource()])
        install_calls = self._wire_install(monkeypatch, tmp_path)
        monkeypatch.setattr("hermes_cli.skills_hub._confirm", lambda: True)
        from hermes_cli.skills_hub import do_install
        console = _console()
        assert do_install("alpha", console=console, skip_confirm=True) is True, (
            "offline short name resolved by an alternate source must install")
        assert install_calls, "install ran"


class TestCliSyncRow:
    _LOCAL = {"copied": [], "updated": [], "skipped": 3, "user_modified": [], "cleaned": [],
              "suppressed": [], "relocated": [], "total_bundled": 3}

    def _patch_local_sync(self, monkeypatch, calls):
        def fake_sync(quiet=False):
            calls.append(quiet)
            return dict(self._LOCAL)
        monkeypatch.setattr("tools.skills_sync.sync_skills", fake_sync)

    def _patch_lock(self, monkeypatch):
        class _Lock:
            def list_installed(self):
                return [{"name": "alpha", "identifier": "skills-sh/alpha", "source": "skills-sh",
                         "trust_level": "community", "install_path": "alpha"}]
        monkeypatch.setattr(hub, "HubLockFile", _Lock)

    def test_local_half_completes_and_hub_half_is_stamped(self, monkeypatch, cache_file):
        calls = []
        seed_cache(cache_file, make_payload(generated_at="junk-generation"))
        _patch_fetch(monkeypatch, error=httpx.ConnectError("offline"))
        self._patch_local_sync(monkeypatch, calls)
        self._patch_lock(monkeypatch)
        from hermes_cli.skills_hub import do_sync
        console = _console()
        assert do_sync(console=console) is not False
        assert calls == [False], "the local sync ran"
        out = _console_out(console)
        assert "served stale" in out
        assert "alpha" in out and "compared" in out

    def test_hub_half_skipped_reports_skip_line_and_exits_non_zero(
            self, monkeypatch, cache_file):
        calls = []
        _patch_fetch(monkeypatch, error=httpx.ConnectError("offline"))
        self._patch_local_sync(monkeypatch, calls)
        self._patch_lock(monkeypatch)
        from hermes_cli.skills_hub import do_sync
        console = _console()
        assert do_sync(console=console) is False
        assert calls == [False], "local work still completed"
        out = _console_out(console)
        assert "hub catalog half skipped" in out
        assert "Local sync complete" in out

    def test_engine_marks_hub_ok_false_exactly_when_no_usable_payload(
            self, monkeypatch, cache_file):
        from tools.skills_sync import hub_catalog_comparison
        _patch_fetch(monkeypatch, error=httpx.ConnectError("offline"))
        assert hub_catalog_comparison()["ok"] is False
        seed_cache(cache_file, make_payload())
        result = hub_catalog_comparison()
        assert result["ok"] is True and result["rows"] == []


# ---------------------------------------------------------------------------
# Consumer matrix rows 5a-5e (web)
# ---------------------------------------------------------------------------

def _web_client():
    from starlette.testclient import TestClient
    from hermes_cli.web_server import _SESSION_HEADER_NAME, _SESSION_TOKEN, app
    client = TestClient(app)
    client.headers[_SESSION_HEADER_NAME] = _SESSION_TOKEN
    return client


def _patch_spawn(monkeypatch, calls):
    from hermes_cli import web_server_gateway

    class _Proc:
        pid = 4242

    def fake_spawn(subcommand, name, **kw):
        calls.append(list(subcommand))
        return _Proc()
    monkeypatch.setattr(web_server_gateway, "_spawn_hermes_action", fake_spawn)


class TestWebRows:
    def test_5a_install_stamps_the_payload_and_degrades_without_a_catalog(
            self, monkeypatch, cache_file):
        calls = []
        _patch_spawn(monkeypatch, calls)
        client = _web_client()
        # Without any catalog: SOFT provenance on ALL identifiers (F4 folded) —
        # the spawned CLI is the single executor of row 3's rules; a genuine
        # catalog failure surfaces as its non-zero exit (toast), never as a
        # dashboard-side refusal that is stricter than the CLI it spawns.
        _patch_fetch(monkeypatch, error=httpx.ConnectError("offline"))
        for ident in ("alpha", "skills-sh/alpha"):
            resp = client.post("/api/skills/hub/install", json={"identifier": ident})
            assert resp.status_code == 200, resp.text
            assert "hub catalog" in resp.json()["hub_catalog_error"]
        # With a time-invalid-but-usable cache: served stale with a stamp, spawn proceeds.
        seed_cache(cache_file, make_payload(generated_at="junk-generation"))
        resp = client.post("/api/skills/hub/install", json={"identifier": "skills-sh/alpha"})
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["source"] == "hub-catalog" and body["generated_at"] is None
        assert "served stale" in body["hub_stamp"]
        # two offline proceeds (short + owner/repo, F4 soft) + this stale-serve spawn
        assert calls == [["skills", "install", "alpha", "--yes"],
                         ["skills", "install", "skills-sh/alpha", "--yes"],
                         ["skills", "install", "skills-sh/alpha", "--yes"]]

    def test_5a_fresh_catalog_carries_generated_at(self, monkeypatch, cache_file):
        calls = []
        _patch_spawn(monkeypatch, calls)
        seed_cache(cache_file, make_payload())
        client = _web_client()
        resp = client.post("/api/skills/hub/install", json={"identifier": "skills-sh/alpha"})
        assert resp.status_code == 200
        body = resp.json()
        assert body["source"] == "hub-catalog"
        assert body["generated_at"] == make_payload()["generated_at"]

    def test_5b_uninstall_has_no_hub_dependency(self, monkeypatch, cache_file):
        calls = []
        _patch_spawn(monkeypatch, calls)
        _patch_fetch(monkeypatch, error=httpx.ConnectError("offline"))
        client = _web_client()
        resp = client.post("/api/skills/hub/uninstall", json={"name": "alpha"})
        assert resp.status_code == 200, resp.text
        assert calls == [["skills", "uninstall", "alpha", "--yes"]]

    def test_5c_updates_endpoint_stamped_or_errors(self, monkeypatch, cache_file):
        rows = [{"name": "alpha", "identifier": "skills-sh/alpha", "source": "skills-sh",
                 "status": "update_available"}]
        monkeypatch.setattr("tools.skills_hub_install.check_for_skill_updates", lambda **_: rows)
        client = _web_client()
        _patch_fetch(monkeypatch, error=httpx.ConnectError("offline"))
        # F1 folded: the update check reads recorded sources, never the catalog —
        # SOFT provenance: rows returned, honest hub_catalog_error on the payload.
        resp = client.get("/api/skills/hub/updates")
        assert resp.status_code == 200, resp.text
        assert resp.json()["updates"][0]["name"] == "alpha"
        assert "hub catalog" in resp.json()["hub_catalog_error"]
        seed_cache(cache_file, make_payload(generated_at="junk-generation"))
        resp = client.get("/api/skills/hub/updates")
        assert resp.status_code == 200
        body = resp.json()
        assert body["updates"][0]["name"] == "alpha"
        assert body["source"] == "hub-catalog" and "served stale" in body["hub_stamp"]

    def test_5c_update_post_spawns_with_catalog_provenance(self, monkeypatch, cache_file):
        calls = []
        _patch_spawn(monkeypatch, calls)
        client = _web_client()
        _patch_fetch(monkeypatch, error=httpx.ConnectError("offline"))
        # N5: bulk updates resolve per-skill from recorded sources; with no
        # usable catalog the comparison half degrades honestly (hub_catalog_error)
        # instead of refusing work that never touches the catalog.
        resp = client.post("/api/skills/hub/update", json={})
        assert resp.status_code == 200, resp.text
        assert "hub catalog" in resp.json()["hub_catalog_error"]
        seed_cache(cache_file, make_payload())
        resp = client.post("/api/skills/hub/update", json={})
        assert resp.status_code == 200 and resp.json()["source"] == "hub-catalog"
        assert calls == [["skills", "update"], ["skills", "update"]]

    def test_5d_official_endpoint_includes_hub_catalog_block(self, monkeypatch, cache_file):
        metas = [MagicMock(name="official/gifs/gif-search", identifier="official/gifs/gif-search",
                           description="d", source="official", trust_level="builtin",
                           tags=[], repo=None)]
        monkeypatch.setattr("tools.skills_hub_official.OptionalSkillSource.list_local",
                            lambda self: metas)
        monkeypatch.setattr("hermes_cli.web_routers.skills._installed_hub_identifiers",
                            lambda profile=None: {})
        client = _web_client()
        _patch_fetch(monkeypatch, error=httpx.ConnectError("offline"))
        # 5d (folded): the official listing is a LOCAL scan with NO hub-cache
        # dependency — a missing catalog must never 502 it; the honest error
        # rides on the payload.
        resp = client.get("/api/skills/hub/official")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["skills"] and "hub catalog" in body["hub_catalog_error"]
        seed_cache(cache_file, make_payload())
        resp = client.get("/api/skills/hub/official")
        assert resp.status_code == 200
        assert resp.json()["source"] == "hub-catalog"

    def test_5e_sources_and_search_stamped_or_errors(self, monkeypatch, cache_file):
        monkeypatch.setattr("tools.skills_hub_search.create_source_router",
                            lambda *a, **k: [make_source()])
        client = _web_client()
        _patch_fetch(monkeypatch, error=httpx.ConnectError("offline"))
        assert client.get("/api/skills/hub/sources").status_code == 502
        assert client.get("/api/skills/hub/search?q=alpha").status_code == 502
        seed_cache(cache_file, make_payload(generated_at="junk-generation"))
        sources = client.get("/api/skills/hub/sources")
        assert sources.status_code == 200
        assert sources.json()["source"] == "hub-catalog"
        search = client.get("/api/skills/hub/search?q=alpha")
        assert search.status_code == 200
        body = search.json()
        assert body["results"] and "served stale" in body["hub_stamp"]

    def test_5e_filtered_search_that_never_consults_the_index_has_no_hub_gate(
            self, monkeypatch, cache_file):
        github_like = MagicMock()
        github_like.source_id.return_value = "github"
        github_like.search.return_value = []
        monkeypatch.setattr("tools.skills_hub_search.create_source_router",
                            lambda *a, **k: [github_like])
        _patch_fetch(monkeypatch, error=httpx.ConnectError("offline"))
        client = _web_client()
        resp = client.get("/api/skills/hub/search?q=x&source=github")
        assert resp.status_code == 200, resp.text


# ---------------------------------------------------------------------------
# Consumer matrix row 6 (agent tool)
# ---------------------------------------------------------------------------

class TestCatalogToolRow:
    def _patch_router(self, monkeypatch):
        class _Lock:
            def by_identifier(self):
                return {}
        monkeypatch.setattr(hub, "HubLockFile", _Lock)
        monkeypatch.setattr("tools.skills_hub_search.create_source_router",
                            lambda *a, **k: [make_source()])

    def _call_search(self, query="alpha"):
        from tools.connectors.catalog_tool import manage_catalog
        return manage_catalog(
            {"action": "search", "kind": "skill", "query": query},
            connection_callback=lambda card: None, card_surface=True)

    def test_stale_catalog_stamped_in_tool_output(self, monkeypatch, cache_file):
        seed_cache(cache_file, make_payload(generated_at="junk-generation"))
        _patch_fetch(monkeypatch, error=httpx.ConnectError("offline"))
        self._patch_router(monkeypatch)
        payload = json.loads(self._call_search())
        assert payload["results"]
        assert "served stale" in payload["hub_catalog"]

    def test_no_usable_payload_is_a_tool_error_with_the_reason(
            self, monkeypatch, cache_file):
        _patch_fetch(monkeypatch, error=httpx.ConnectError("offline"))
        self._patch_router(monkeypatch)
        result = self._call_search()
        assert "hub catalog unavailable" in result
        assert '"error"' in result

    def test_kind_none_merges_plugin_and_skill_rows(self, monkeypatch, cache_file):
        """B3: a kind=None search must APPEND skill rows to the plugin rows —
        never overwrite them."""
        seed_cache(cache_file, make_payload())
        self._patch_router(monkeypatch)
        rows_in = {"plugin:probe": [{"id": "plugin:probe", "kind": "plugin",
                                     "display": "probe", "tier": "community",
                                     "platforms": [], "installed": False}]}
        import tools.connectors.catalog_tool as ct
        monkeypatch.setattr(ct, "_plugin_rows", lambda q: rows_in["plugin:probe"])
        payload = ct.search("alpha", None)
        kinds = [r["kind"] for r in payload["results"]]
        assert "plugin" in kinds and "skill" in kinds, kinds

    def test_kind_none_hub_failure_returns_plugin_rows_and_the_error(
            self, monkeypatch, cache_file):
        """B3: with no usable catalog and kind=None, the usable plugin rows are
        returned AND the hub half is reported as failed work (never dropped)."""
        _patch_fetch(monkeypatch, error=httpx.ConnectError("offline"))
        self._patch_router(monkeypatch)
        import tools.connectors.catalog_tool as ct
        monkeypatch.setattr(ct, "_plugin_rows",
                            lambda q: [{"id": "p", "kind": "plugin", "display": "p",
                                        "tier": "community", "platforms": [], "installed": False}])
        payload = ct.search("alpha", None)
        assert payload["results"] and payload["results"][0]["kind"] == "plugin"
        assert "hub catalog unavailable" in payload["hub_catalog_error"]


# ---------------------------------------------------------------------------
# Row 7: the models patch surface keeps working
# ---------------------------------------------------------------------------

def test_models_patch_surface_untouched(monkeypatch):
    monkeypatch.setattr(hub, "_read_index_cache", lambda key: [])
    monkeypatch.setattr(hub, "_write_index_cache", lambda key, data: None)
    from tools.skills_hub_models import _cache_metas, _cached_metas
    assert _cached_metas("whatever") == []
    _cache_metas("k", [])


# ---------------------------------------------------------------------------
# F6 coverage: folds v2 (hostile files, to_thread, single-read memo key,
# alternate-source row 3, hour-bucket expiry)
# ---------------------------------------------------------------------------

_JCS_EMOJI = "😀"  # U+1F600 GRINNING FACE (astral plane)

_JCS_VECTORS = [
    # RFC 8785 Appendix: UTF-16 code-unit key ordering (astral vs BMP ranges)
    ({"€": "Euro Sign", "\r": "Carriage Return", "דּ": "Hebrew Letter Dalet With Dagesh",
      "1": "One", "\u0080": "Control", _JCS_EMOJI: "Emoji: Grinning Face",
      "ö": "Latin Small Letter O With Diaeresis"},
     '{"\\r":"Carriage Return","1":"One","\u0080":"Control","ö":"Latin Small Letter O With Diaeresis",'
     '"€":"Euro Sign","😀":"Emoji: Grinning Face","דּ":"Hebrew Letter Dalet With Dagesh"}'),
    # RFC 8785 Appendix: ES6 number serialization
    ({"numbers": [333333333.33333329, 1E30, 4.50, 2e-3, 0.000000000000000000000000001,
                  0.000001]},
     '{"numbers":[333333333.3333333,1e+30,4.5,0.002,1e-27,0.000001]}'),
]


def test_jcs_appendix_vectors():
    """GPT FINAL r1: digest must be RFC 8785/JCS for inputs the predicate admits —
    UTF-16 key ordering and ES6 number forms."""
    from tools.skills_hub_index import canonical_json
    for value, expected in _JCS_VECTORS:
        assert canonical_json(value) == expected, (canonical_json(value), expected)


def test_empty_skill_name_makes_the_payload_unusable():
    """GPT FINAL r1: §2 requires non-empty string names. (Superseded 2026-12-15:
    uniqueness moved from name to identifier — the name rules below stand.)"""
    from tools.skills_hub_index import is_usable_catalog_payload
    assert not is_usable_catalog_payload({"version": 1, "skill_count": 1,
                                          "skills": [{"name": "", "description": "d",
                                                      "identifier": "x/a"}]})
    assert is_usable_catalog_payload({"version": 1, "skill_count": 1,
                                      "skills": [{"name": "a", "description": "d",
                                                  "identifier": "x/a"}]})


def test_flock_setup_error_means_no_publication(monkeypatch, cache_file):
    """GPT FINAL r1: §2.4 mandates the exclusive sidecar flock across the whole
    fetch->validate->replace interval — a lock that cannot even be CREATED (OSError)
    must fail like a timeout: NO publication, old cache preserved."""
    import tools.skills_hub_index as ix
    from tools.skills_hub_index import refresh_index
    seed_cache(cache_file, make_payload())
    before = cache_file.read_bytes()

    import hermes_cli.auth as auth_mod

    def _boom(lock_path, *a, **k):
        raise OSError("no flock support on this filesystem")
    monkeypatch.setattr(auth_mod, "_file_lock", _boom)
    outcome = refresh_index(cache_file, force=True)
    assert outcome.ok is False and "lock" in outcome.reason.lower()
    assert cache_file.read_bytes() == before, "unlocked publication happened"


def test_one_clock_everywhere_failed_generation_never_refetched_within_its_generation(
        monkeypatch, cache_file):
    """The memo contract with ONE clock frozen everywhere (time.time AND the
    datetime layer): a failed generation is never re-attempted while the bytes
    stay identical, and dies the moment the bytes change."""
    from tools import skills_hub_index as ix
    from datetime import datetime as _dt, UTC as _UTC
    frozen = [1_900_000.0]
    monkeypatch.setattr(ix.time, "time", lambda: frozen[0])

    class _FrozenDatetime(_dt):
        @classmethod
        def now(cls, tz=None):
            return _dt.fromtimestamp(frozen[0], tz or _UTC)
    _FrozenDatetime.UTC = _UTC
    monkeypatch.setattr(ix, "datetime", _FrozenDatetime)
    clear = ix.clear_load_memo
    clear()
    attempts = {"n": 0}
    real_refresh = ix.refresh_index

    def _counting(cf):
        attempts["n"] += 1
        return real_refresh(cf)
    monkeypatch.setattr(ix, "refresh_index", _counting)
    _patch_fetch(monkeypatch, error=httpx.ConnectError("offline"))
    r1 = ix.load_index(cache_file)
    assert attempts["n"] == 1 and r1.payload is None
    r2 = ix.load_index(cache_file)  # same bytes -> no new attempt
    assert attempts["n"] == 1 and r2.payload is None
    # bytes change -> new generation -> one honest new attempt
    seed_cache(cache_file, make_payload())
    r3 = ix.load_index(cache_file)
    assert attempts["n"] == 2 and r3.payload is not None


def test_gpt_r4_poisoned_legacy_envelope_is_corrupt_not_fresh(cache_file):
    """GPT-r4-F1: a schema-valid LEGACY envelope (no metadata keys) whose body
    poisons canonicalization (NaN) must classify CORRUPT -> refresh forced,
    never served fresh on the legacy shortcut."""
    from tools import skills_hub_index as ix
    bad = make_payload()
    bad["skills"][0]["tier"] = float("nan")
    legacy = {"version": bad["version"], "skill_count": bad["skill_count"],
              "skills": bad["skills"],
              "generated_at": hub_index.format_utc_timestamp(_NOW)}
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    cache_file.write_text(json.dumps(legacy), encoding="utf-8")
    assert ix.classify_envelope(json.loads(cache_file.read_text())) == "corrupt"
    view = ix._view_from_bytes(cache_file.read_bytes())
    assert view.envelope == "corrupt"
    assert ix.refresh_needed(view) is True  # poison forces refresh, never fresh-serve


def test_gpt_r4_strict_memo_same_inode_rewrite_serves_new_generation(
        monkeypatch, cache_file):
    """GPT-r4-F3: the memo keys ONLY by content digest — rewriting the cache in
    place (same inode, same size, rewound mtime) must NOT serve the old memo
    result; the new generation is loaded."""
    import os as _os
    from tools import skills_hub_index as ix
    ix.clear_load_memo()
    seed_cache(cache_file, make_payload())
    st0 = _os.stat(cache_file)
    r1 = ix.load_index(cache_file)
    assert r1.payload is not None
    # rewrite IN PLACE with different payload, same size, mtime rewound to st0
    fresh = make_payload()
    fresh["skills"] = [{"name": "zzz-skill", "description": "Repl",
                        "identifier": "skills-sh/zzz"}]
    fresh["skill_count"] = 1
    raw_new = json.dumps(seed_cache(cache_file, fresh), separators=(",", ":")).encode()
    # rewrite IN PLACE at exactly the ORIGINAL size (pad with harmless trailing
    # spaces; shrink the description if the new payload would overrun)
    while len(raw_new) > st0.st_size:
        fresh["skills"][0]["description"] = fresh["skills"][0]["description"][:-1]
        obj = dict(fresh); obj["catalog_digest"] = catalog_digest(obj)
        obj["local_refresh_time"] = hub_index.format_utc_timestamp(_NOW)
        raw_new = json.dumps(obj).encode()
    obj = dict(fresh); obj["catalog_digest"] = catalog_digest(obj)
    obj["local_refresh_time"] = hub_index.format_utc_timestamp(_NOW)
    raw_final = json.dumps(obj).encode()
    assert len(raw_final) <= st0.st_size
    raw_final = raw_final + b" " * (st0.st_size - len(raw_final))
    with open(cache_file, "wb") as fh:          # in-place: same inode
        fh.seek(0); fh.write(raw_final); fh.truncate(st0.st_size)
    _os.utime(cache_file, ns=(st0.st_atime_ns, st0.st_mtime_ns))
    r2 = ix.load_index(cache_file)
    names = {rec["name"] for rec in r2.payload["skills"]}
    assert "zzz-skill" in names, "same-inode rewrite served a stale memo result"


def test_gpt_r5_concurrent_first_loads_make_one_upstream_attempt(
        monkeypatch, cache_file):
    """GPT-r5-F1: N concurrent first loads of the same stale bytes share ONE
    upstream attempt (leader/follower by (path, content generation))."""
    import threading
    from tools import skills_hub_index as ix
    ix.clear_load_memo()
    seed_cache(cache_file, make_payload(generated_at=(
        __import__("datetime").datetime.now(__import__("datetime").UTC)
        - __import__("datetime").timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")))
    barrier = threading.Barrier(4)
    calls = {"n": 0}

    real_refresh = ix.refresh_index
    def _slow_refresh(cf):
        calls["n"] += 1
        return real_refresh(cf)
    monkeypatch.setattr(ix, "refresh_index", _slow_refresh)
    _patch_fetch(monkeypatch, payload=make_payload())

    results = []
    def _worker():
        barrier.wait()
        results.append(ix.load_index(cache_file))
    threads = [threading.Thread(target=_worker) for _ in range(4)]
    for t in threads: t.start()
    for t in threads: t.join(30)
    assert len(results) == 4
    assert calls["n"] == 1, f"expected ONE refresh attempt, saw {calls['n']}"


def test_gpt_r5_total_budget_cancels_publication(monkeypatch, cache_file):
    """GPT-r5-F2: a fetch trickling past the TOTAL wall-clock budget is cancelled —
    no publication, old cache byte-identical, bounded RefreshFailure surfaced."""
    import threading, time as _time
    from tools import skills_hub_index as ix
    seed_cache(cache_file, make_payload())
    before = cache_file.read_bytes()
    monkeypatch.setattr(ix, "HERMES_INDEX_FETCH_TOTAL", 0.5)

    def _trickle():
        _time.sleep(3)   # far beyond the 0.5s budget but under per-phase timeouts
    monkeypatch.setattr(ix, "_fetch_index_payload", _trickle)
    outcome = ix.refresh_index(cache_file, force=True)
    assert outcome.ok is False and "budget" in outcome.reason.lower()
    assert cache_file.read_bytes() == before


def test_gpt_r8_single_writer_os_replace_lives_only_in_the_locked_caller(
        monkeypatch, cache_file):
    """GPT-r8: the module exposes exactly ONE os.replace call site — inside
    _fetch_and_publish_bounded, which refresh_index invokes while holding the
    sidecar flock. There is no unlocked writer surface: _fetch_and_prepare
    (the worker) only stages a validated temp, and a worker cancelled BEFORE
    its pre-stage check stages nothing at all; one that observes a late
    cancellation discards its staged temp (post-stage re-check). Verified
    structurally (AST over the live module source) and behaviorally."""
    import ast
    import threading
    import inspect
    from tools import skills_hub_index as ix
    seed_cache(cache_file, make_payload())
    before = cache_file.read_bytes()

    # (a) structural: every os.replace in the module sits inside
    #     _fetch_and_publish_bounded — the lock-owning caller.
    tree = ast.parse(inspect.getsource(ix))
    writer_fns = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef):
            for sub in ast.walk(node):
                if (isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute)
                        and sub.func.attr == "replace"
                        and isinstance(sub.func.value, ast.Name) and sub.func.value.id == "os"):
                    writer_fns.append(node.name)
    assert writer_fns == ["_fetch_and_publish_bounded"], (
        f"os.replace must exist ONLY in the locked caller, found: {writer_fns}")
    # (b) structural: refresh_index holds the sidecar flock across the bounded call
    rsrc = inspect.getsource(ix.refresh_index)
    assert "_file_lock" in rsrc and "_fetch_and_publish_bounded" in rsrc

    # (c) behavioral: a cancelled worker stages nothing — the pre-stage check
    #     is the worker's only cancel seam, and it publishes nothing by design.
    cancelled = threading.Event()
    cancelled.set()
    _patch_fetch(monkeypatch, payload=make_payload())
    raised = False
    try:
        ix._fetch_and_prepare(cache_file, cancelled=cancelled)
    except ix.RefreshFailure as exc:
        raised = True
        assert "overran" in str(exc)
    assert raised, "a cancelled worker must stage nothing"
    assert cache_file.read_bytes() == before
    leftovers = list(cache_file.parent.glob(f".{cache_file.stem}.*.tmp"))
    assert not leftovers, f"no temp may leak from an aborted stage: {leftovers}"

    # (d) behavioral: an UNCANCELLED worker stages a validated temp but STILL
    #     does not touch the cache file — staging is not publication.
    tmp = ix._fetch_and_prepare(cache_file)
    assert cache_file.read_bytes() == before, "staging must not publish"
    assert tmp.exists() and str(tmp).endswith(".tmp")
    tmp.unlink()  # ownership transferred to this caller; clean up

def test_gpt_r7_timed_out_worker_cannot_publish(monkeypatch, cache_file):
    """GPT-r7: publication is CALLER-ONLY (os.replace runs on the lock-owning
    caller). A worker that passes the pre-stage cancel check and then overruns
    the budget — staging a fully validated temp candidate AFTER the caller's
    bounded failure — is physically incapable of publishing: the cache stays
    byte-identical after the timeout and after the worker has gone terminal.
    The worker also DISCARDS its staged temp when it observes the late
    cancellation (post-stage re-check)."""
    import threading, time as _time
    from tools import skills_hub_index as ix
    seed_cache(cache_file, make_payload())
    before = cache_file.read_bytes()
    monkeypatch.setattr(ix, "HERMES_INDEX_FETCH_TOTAL", 0.5)

    staged = threading.Event()
    real_stage = ix._stage_validated_temp

    def _slow_stage(cf, envelope):
        _time.sleep(1.2)   # the worker passes the pre-stage cancel check,
        result = real_stage(cf, envelope)  # then overruns the 0.5s budget —
        staged.set()       # and STILL delivers a validated candidate
        return result

    monkeypatch.setattr(ix, "_stage_validated_temp", _slow_stage)
    _patch_fetch(monkeypatch, payload=make_payload())  # the fetch is fast

    outcome = ix.refresh_index(cache_file, force=True)
    assert outcome.ok is False and "budget" in outcome.reason.lower()
    assert cache_file.read_bytes() == before, "no publication at the timeout"

    assert staged.wait(10), "the worker must reach its staging (late delivery)"
    _time.sleep(0.3)
    assert cache_file.read_bytes() == before, (
        "a timed-out worker must NEVER publish, even after delivering a candidate")

def test_run51_worker_oserror_is_a_failed_outcome_never_a_raise(monkeypatch, cache_file):
    """run51 fold: a worker BaseException that is not RefreshFailure (e.g. an
    OSError re-raised from the err_box) must honor refresh_index's failure
    contract — a failed RefreshOutcome, never a raise."""
    from tools import skills_hub_index as ix
    seed_cache(cache_file, make_payload())

    def _boom(_cf):
        raise OSError("worker exploded")
    monkeypatch.setattr(ix, "_fetch_and_publish_bounded", _boom)
    outcome = ix.refresh_index(cache_file, force=True)
    assert outcome.ok is False
    assert "worker raised" in outcome.reason
    assert cache_file.read_bytes()  # old cache still stands


def test_run51_dead_leader_releases_followers_via_the_finally(monkeypatch, cache_file):
    """run51 fold: a leader that dies before its memo-store tail must not
    strand followers for the full bounded wait — the try/finally sets the slot
    event with the unresponsive marker."""
    import threading
    from tools import skills_hub_index as ix
    ix.clear_load_memo()
    seed_cache(cache_file, make_payload(generated_at=(
        __import__("datetime").datetime.now(__import__("datetime").UTC)
        - __import__("datetime").timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")))

    def _dying_served_view_result(*a, **k):
        raise RuntimeError("leader died mid-flight")
    # the leader's result computation dies AFTER slot creation (the refresh
    # itself succeeds against a patched fetch; the death is in the tail)
    _patch_fetch(monkeypatch, payload=make_payload())
    monkeypatch.setattr(ix, "_served_view_result", _dying_served_view_result)

    raised = False
    try:
        ix.load_index(cache_file)
    except RuntimeError:
        raised = True
    assert raised, "the leader's own exception still propagates to its caller"

    # ... but the slot event was set by the finally: no follower is stranded
    with ix._MEMO_LOCK:
        slots = list(ix._INFLIGHT.values())
    assert slots and all(s["event"].is_set() for s in slots), (
        "the finally must release followers when the leader dies")


def test_do_search_as_json_failure_branch(monkeypatch, capsys, cache_file):
    """Row 1 (as_json surface): no usable payload -> stamp to stderr, return
    False (never a JSON shape that could imply a count)."""
    from tools.skills_hub_index import clear_load_memo
    clear_load_memo()
    _patch_fetch(monkeypatch, error=httpx.ConnectError("offline"))
    import hermes_cli.skills_hub as cli
    out = cli.do_search("alpha", as_json=True)
    assert out is False
    err = capsys.readouterr().err
    assert "hub catalog unavailable" in err


class TestV2FoldDrills:
    def test_b1_non_object_files_are_missing_never_crashes(self, monkeypatch, cache_file):
        """B1: null / list / string / NaN / lone-surrogate cache files classify
        MISSING (or CORRUPT for digestable junk) — never an exception."""
        from tools.skills_hub_index import read_cache_view
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        for raw in (b"null", b"[]", b'"a string"', b"nan", b'"\\ud800"',
                    b'{"catalog_digest": NaN, "local_refresh_time": NaN}'):
            cache_file.write_bytes(raw)
            view = read_cache_view(cache_file)  # must not raise
            assert view.payload is None, raw
        cache_file.write_bytes(b"\x00\xff not json")
        assert read_cache_view(cache_file).payload is None

    def test_b4_web_provenance_runs_off_the_event_loop(self, monkeypatch, cache_file):
        """B4/F1: the web routes' provenance read must not run on the loop thread."""
        import threading
        seen = {}
        from tools import skills_hub_index as ix
        _orig_load = ix.load_index

        def _probe(*a, **k):
            seen["thread"] = threading.current_thread()
            return _orig_load(*a, **k)
        monkeypatch.setattr(ix, "load_index", _probe)
        seed_cache(cache_file, make_payload())
        client = _web_client()
        resp = client.get("/api/skills/hub/updates")
        assert resp.status_code == 200, resp.text
        assert seen["thread"] is not threading.main_thread(), (
            "provenance read ran on the event-loop thread")

    def test_f3_memo_key_comes_from_the_bytes_the_result_was_built_from(
            self, monkeypatch, cache_file):
        """F3: a refresh that publishes mid-load must NOT pin a false
        'unavailable' under the new generation's digest."""
        seed_cache(cache_file, make_payload(generated_at="junk-generation"))
        from tools import skills_hub_index as ix

        def _refresh_then_publish(_cf):
            # another process publishes a FRESH generation while we refresh
            seed_cache(cache_file, make_payload())
            return ix.RefreshOutcome(ok=True, published=True)
        monkeypatch.setattr(ix, "refresh_index", _refresh_then_publish)
        result = ix.load_index(cache_file)
        assert result.payload is not None, "false unavailable after mid-load publish"
        again = ix.load_index(cache_file)  # memo hit — same honest answer
        assert again.payload is not None

    def test_v3f1_published_catalog_is_never_hidden_by_a_missing_memo(
            self, monkeypatch, cache_file):
        """v3-F1: a memoized UNAVAILABLE for a MISSING file must never hide a
        catalog another process publishes afterwards (the ambiguous None
        pre-digest used to satisfy the '<missing>|hour' memo entry)."""
        from tools import skills_hub_index as ix
        from tools.skills_hub_index import clear_load_memo
        clear_load_memo()
        _patch_fetch(monkeypatch, error=httpx.ConnectError("offline"))
        first = ix.load_index(cache_file)
        assert first.payload is None and first.status == "unavailable"
        # another process publishes a valid generation while ours is memoized —
        # write DIRECTLY (seed_cache clears the memo, masking the bug this
        # drill guards: R1/Claude-v4)
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        envelope = dict(make_payload())
        envelope["catalog_digest"] = hub_index.catalog_digest(dict(envelope))
        envelope["local_refresh_time"] = hub_index.format_utc_timestamp(_NOW)
        cache_file.write_text(json.dumps(envelope), encoding="utf-8")
        second = ix.load_index(cache_file)
        assert second.payload is not None, "published catalog hidden by the memo"
        assert second is not first

    def test_n2_fresh_result_expires_at_the_refresh_deadline(self, monkeypatch, cache_file):
        """N2 (superseded contract): a memoized FRESH result expires at its
        generation's refresh deadline (generated_moment + 14d) — it must not
        serve fresh past that boundary inside a long-lived process."""
        seed_cache(cache_file, make_payload())
        from tools import skills_hub_index as ix
        fake_now = [1_000_000.0]
        monkeypatch.setattr(ix.time, "time", lambda: fake_now[0])
        first = ix.load_index(cache_file)
        assert first.status == "fresh"
        assert ix.load_index(cache_file) is first  # same generation -> memo hit
        # jump past the generation's refresh deadline (gen time + 14 days)
        gen = ix.generation_time(first.generated_at)
        fake_now[0] = (gen + ix.HERMES_INDEX_MAX_AGE + ix.timedelta(hours=1)).timestamp()
        second = ix.load_index(cache_file)
        assert second is not first  # expired entry re-evaluated (and refreshed)



# ---------------------------------------------------------------------------
# MECHANIZED gate: every opener/reader of the cache path is dispositioned
# ---------------------------------------------------------------------------

# N3: the gate must catch every way the cache path can be reached — the literal
# filename, the path-seam helpers, and the INDEX_CACHE_DIR/HUB_DIR resolver —
# not only the literal string.
# Delegation-seam tokens are module-QUALIFIED (a bare "load_index" catches
# unrelated web_result_cache/approval_detection functions of the same name).
_CACHE_PATH_TOKENS = ("hermes-index.json", "_hermes_index_cache_file", "INDEX_CACHE_DIR",
                      "skills_hub_index", "_load_hermes_index_result", "_hermes_index_cache_file(",
                      "skills_hub_search import hub_index_status")

_DISPOSITIONS = {
    "tools/skills_hub_index.py":
        "row 8 — the single WRITER + reader entry (fetch->validate->os.replace under flock)",
    "tools/skills_hub_search.py":
        "rows 1-3 — reader via load_index delegation (path seam only, no direct open)",
    "tools/skills_hub_install.py":
        "NOT a cache consumer in build 3's bytes (v3-F4: the earlier 'refresh_index "
        "delegate' disposition described code that does not exist — it is unmodified "
        "and contains no gate token; carried in the corpus for verification)",
    "tools/skills_hub_official.py":
        "rows 2/3 — reader via _load_hermes_index_result delegation",
    "hermes_cli/web_routers/skills.py":
        "rows 5a-5e — reader via load_index delegation (to_thread)",
    "tools/skills_sync.py":
        "row 4 — reader via hub_catalog_comparison delegation",
    "tools/connectors/catalog_tool.py":
        "row 6 — reader via hub_index_status delegation",
    "hermes_cli/skills_hub.py":
        "reader-VIA-HELPER (labels/stamps flow through reader-module returns; "
        "never opens the cache path itself — the non-reader invariant is about "
        "the path, not about consuming results)",
    "tools/skills_hub.py":
        "path-resolver owner for the index-cache DIR (per-key adapter caches, "
        "hub state) — resolves the DIRECTORY only, never reads hermes-index.json",
    "apps/docs/scripts/extract-skills.py":
        "offline website tooling over the LEGACY skills/index-cache dir — "
        "no runtime cache dependency",
    "tests/tools/test_skills_hub.py": "existing test fixture (not a reader)",
    "tests/hermes_cli/test_skills_hub.py": "existing test fixture (not a reader)",
    "tests/hermes_cli/test_web_server_skills_profiles.py": "seed helper fixture (not a reader)",
    "tests/tools/test_skills_hub_index.py": "this drill suite (not a reader)",
    "tests/tools/skills_hub/test_hermes_index.py":
        "index-fetch suite ported from official v1.1.2 (not a reader)",
    "tests/gateway/test_profile_isolation_runtime.py": "test fixture (not a reader)",
    "tests/hermes_cli/test_dashboard_admin_endpoints.py": "test fixture (not a reader)",
    "tests/hermes_cli/test_skills_provider_filter.py": "test fixture (not a reader)",
    "tests/tools/test_search_filename_hidden_dirs.py": "test fixture (not a reader)",
    "tests/tools/test_skill_revocation.py": "test fixture (not a reader)",
    "tests/tools/test_skills_hub_install_isolation.py": "test fixture (not a reader)",
}


def _repo_py_files():
    root = Path(__file__).resolve().parents[2]
    skip_parts = {".venv", ".git", "node_modules", "__pycache__", ".pytest_cache", "build"}
    for path in root.rglob("*.py"):
        if skip_parts & set(path.parts):
            continue
        try:
            yield path.relative_to(root).as_posix(), path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue


def test_every_module_touching_the_cache_path_is_dispositioned():
    hits = {rel for rel, text in _repo_py_files()
            if any(token in text for token in _CACHE_PATH_TOKENS)}
    undispositioned = sorted(hits - set(_DISPOSITIONS))
    assert not undispositioned, (
        "undeclared hub-cache readers (gate failure — add them to the consumer matrix "
        f"or remove the read): {undispositioned}")
    # the CLI consumes reader results (allowed) but must never touch the path
    root = Path(__file__).resolve().parents[2]
    cli_text = (root / "hermes_cli/skills_hub.py").read_text(encoding="utf-8")
    for token in ("hermes-index.json", "_hermes_index_cache_file", "INDEX_CACHE_DIR"):
        assert token not in cli_text, (
            f"hermes_cli/skills_hub.py must never touch the cache path ({token})")


def test_dispositions_all_exist():
    """A stale disposition (renamed/deleted module) must fail loudly, not rot."""
    known = {rel for rel, _ in _repo_py_files()}
    vanished = sorted(set(_DISPOSITIONS) - known)
    assert not vanished, f"dispositions pointing at vanished modules: {vanished}"
