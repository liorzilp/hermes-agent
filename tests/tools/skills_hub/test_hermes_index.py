"""_load_hermes_index: the centralized skills index fetch behind Browse-hub landing and search.

Ported from official v1.1.2 (3d71b1f21e) onto the branch's loader in
``tools.skills_hub_index``: the hermes-assets mirror first (then the docs feed),
ETag/If-None-Match revalidation of a stale cache with 304 handling (commit
89d051cef4), and ONE 15 s fetch allowance shared by the hosts (732b81d62b).
"""

import json
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest

from tools import skills_hub as hub
from tools import skills_hub_index as hub_index
from tools import skills_hub_search as search
from tools.skills_hub_index import HERMES_INDEX_MAX_AGE, HERMES_INDEX_URLS

MIRROR, DOCS = HERMES_INDEX_URLS
MAX_AGE = HERMES_INDEX_MAX_AGE.total_seconds()
_NOW_Z = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _payload(name, **overrides):
    """A schema-valid branch catalog payload generated now."""
    body = {
        "version": 1,
        "skill_count": 1,
        "generated_at": _NOW_Z,
        "skills": [{"name": name, "description": f"{name} skill",
                    "identifier": f"test/{name}"}],
    }
    body.update(overrides)
    return body


@pytest.fixture(autouse=True)
def _fresh_load_memo():
    hub_index.clear_load_memo()
    yield
    hub_index.clear_load_memo()


@pytest.fixture
def cache_file(monkeypatch, tmp_path):
    """Point the on-disk cache at an empty tmp dir so no real cache leaks in."""
    path = tmp_path / "hermes-index.json"
    monkeypatch.setattr(search, "_hermes_index_cache_file", lambda: path)
    return path


@pytest.fixture
def allow_public_skill_fetches(monkeypatch):
    monkeypatch.setattr("tools.skills_hub.is_safe_url", lambda _url: True)
    monkeypatch.setattr("tools.skills_hub.check_website_access", lambda _url: None)


@pytest.mark.usefixtures("allow_public_skill_fetches")
class TestLoadHermesIndex:
    """Regression coverage for the Skills-Hub index fetch.

    The centralized index is a large body served with Content-Encoding: br.
    httpx's streaming Brotli decoder (brotlicffi 1.2.0.1, pinned for Discord
    attachment decoding) raises DecodingError on payloads this size, which
    used to cascade into a silently-empty Skills Hub. The fetch must therefore
    (a) not ask for Brotli, and (b) survive a DecodingError by retrying
    uncompressed instead of blanking the hub.
    """

    def test_fetch_does_not_request_brotli(self, monkeypatch, cache_file):
        """The index fetch must not negotiate Brotli (the broken decoder path)."""
        captured = {}

        def fake_get(url, *args, **kwargs):
            captured["headers"] = kwargs.get("headers", {})
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = _payload("x")
            return resp

        monkeypatch.setattr("tools.skills_hub._ssrf_safe_http_get", fake_get)

        data = search._load_hermes_index()
        assert [s["name"] for s in data["skills"]] == ["x"]
        assert data["version"] == 1 and data["skill_count"] == 1

        accept = captured["headers"].get("Accept-Encoding", "")
        assert "br" not in [tok.strip() for tok in accept.split(",")], (
            f"index fetch must not request Brotli, got Accept-Encoding={accept!r}"
        )

    def test_persistent_decoding_error_falls_back_to_stale_cache(
        self, monkeypatch, cache_file
    ):
        """If every attempt fails to decode, serve the stale cache rather than None."""
        stale = _payload("stale", generated_at="not-a-timestamp")  # forces refresh-on-use
        cache_file.write_text(json.dumps(stale), encoding="utf-8")

        def fake_get(url, *args, **kwargs):
            raise httpx.DecodingError("brotli boom")

        monkeypatch.setattr("tools.skills_hub._ssrf_safe_http_get", fake_get)

        data = search._load_hermes_index()
        assert data["skills"] == stale["skills"]

    @pytest.mark.parametrize(
        "mirror_answer",
        [404, {"not": "an index"}, {"skills": "oops"}, UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad")],
    )
    def test_the_cdn_mirror_is_read_first_and_the_docs_url_when_it_fails(
        self, monkeypatch, cache_file, mirror_answer
    ):
        """hermes-assets serves the index; a mirror outage or a broken mirror copy falls back to docs."""
        asked = []

        def fake_get(url, *args, **kwargs):
            asked.append(httpx.URL(url).host)
            resp = MagicMock()
            if url.startswith("https://hermes-assets.nousresearch.com/"):
                resp.status_code = mirror_answer if isinstance(mirror_answer, int) else 200
                if isinstance(mirror_answer, Exception):
                    resp.json.side_effect = mirror_answer
                else:
                    resp.json.return_value = mirror_answer
            else:
                resp.status_code = 200
                resp.json.return_value = _payload("from-docs")
            return resp

        monkeypatch.setattr("tools.skills_hub._ssrf_safe_http_get", fake_get)

        data = search._load_hermes_index()
        assert [s["name"] for s in data["skills"]] == ["from-docs"]
        assert asked == ["hermes-assets.nousresearch.com", "hermes-agent.nousresearch.com"]

    def test_stalled_hosts_share_one_fetch_allowance(self, monkeypatch, cache_file):
        """Both hosts stalling must not outlast the single-URL 15s wait: search runs in a 30s fan-out."""
        stale = _payload("stale", generated_at="not-a-timestamp")  # forces refresh-on-use
        cache_file.write_text(json.dumps(stale), encoding="utf-8")
        waits = []

        def fake_get(url, *args, timeout=None, **kwargs):
            waits.append(timeout)
            raise httpx.ReadTimeout("stalled")

        monkeypatch.setattr("tools.skills_hub._ssrf_safe_http_get", fake_get)

        data = search._load_hermes_index()
        assert data["skills"] == stale["skills"]
        assert len(waits) == 2 and sum(waits) <= 15.0


@pytest.fixture
def hosts(monkeypatch, cache_file):
    """Both index hosts, each with its own body and ETag; a host answers 304 only to its own ETag."""
    sites = {url: SimpleNamespace(name=name, etag=etag, up=True) for url, name, etag in
             ((MIRROR, "first", 'W/"1"'), (DOCS, "docs", '"d1"'))}
    requests = []

    def get(url, *, headers, **kwargs):
        site, sent = sites[url], headers.get("If-None-Match")
        requests.append((url, sent))
        if not site.up:
            return httpx.Response(503)
        if sent == site.etag:
            return httpx.Response(304)
        return httpx.Response(200, json=_payload(site.name), headers={"ETag": site.etag})

    monkeypatch.setattr(hub, "_skills_hub_http_get", get)
    return SimpleNamespace(mirror=sites[MIRROR], docs=sites[DOCS], requests=requests)


def _browse():
    return [skill["name"] for skill in search._load_hermes_index()["skills"]]


def _advance(monkeypatch, seconds=MAX_AGE + 1):
    now = time.time() + seconds
    monkeypatch.setattr(time, "time", lambda: now)


def _status():
    return search._load_hermes_index_result()


def test_304_keeps_the_index_fresh_for_another_ttl(hosts, monkeypatch):
    assert _browse() == ["first"]
    _advance(monkeypatch)
    assert _browse() == ["first"]
    _advance(monkeypatch, MAX_AGE - 1)
    assert _browse() == ["first"]
    assert hosts.requests == [(MIRROR, None), (MIRROR, 'W/"1"')]
    assert _status().status == "fresh"


def test_new_etag_only_validates_the_matching_body(hosts, monkeypatch):
    assert _browse() == ["first"]
    hosts.mirror.name, hosts.mirror.etag = "second", '"2"'
    _advance(monkeypatch)
    assert _browse() == ["second"]
    _advance(monkeypatch)
    assert _browse() == ["second"]
    search._hermes_index_cache_file().write_bytes(b'{"skills":[{"name":"other!"}]}')
    hub_index.clear_load_memo()
    _advance(monkeypatch)
    assert _browse() == ["second"]
    assert [sent for _, sent in hosts.requests] == [None, 'W/"1"', '"2"', None]


def test_an_etag_goes_back_only_to_the_host_that_issued_it(hosts, monkeypatch):
    hosts.mirror.up = False
    assert _browse() == ["docs"]
    _advance(monkeypatch)
    assert _browse() == ["docs"]
    # The mirror comes back carrying the same ETag value: the docs validator must not confirm its body.
    hosts.mirror.up, hosts.mirror.etag = True, hosts.docs.etag
    _advance(monkeypatch)
    assert _browse() == ["first"]
    assert hosts.requests == [
        (MIRROR, None), (DOCS, None),
        (MIRROR, None), (DOCS, '"d1"'),
        (MIRROR, None),
    ]
