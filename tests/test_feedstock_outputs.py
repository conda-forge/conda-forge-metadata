import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import pytest
import requests
from urllib3.util.retry import Retry

from conda_forge_metadata import feedstock_outputs
from conda_forge_metadata.feedstock_outputs import (
    fetch_allowed_autoreg_feedstock_globs,
    is_output_allowed_for_feedstock,
    package_to_feedstock,
)

_CONFIG_JSON = {"outputs_path": "outputs", "shard_level": 3, "shard_fill": "_"}
_AUTOREG_SUFFIX = "/feedstock_outputs_autoreg_allowlist.yml"


class _DummyResponse:
    def __init__(self, status_code, json_data=None, text=""):
        self.status_code = status_code
        self._json_data = json_data
        self.text = text

    def json(self):
        return self._json_data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.exceptions.HTTPError(
                f"{self.status_code} error", response=self
            )


class _FakeSession:
    def __init__(self, sharded, autoreg="other:\n  - other*\n"):
        self.sharded = sharded
        self.autoreg = autoreg
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if url.endswith("/config.json"):
            return _DummyResponse(200, json_data=_CONFIG_JSON)
        if url.endswith(_AUTOREG_SUFFIX):
            return _DummyResponse(200, text=self.autoreg)
        if "/outputs/" in url:
            if isinstance(self.sharded, Exception):
                raise self.sharded
            return self.sharded
        raise AssertionError(f"unexpected URL: {url}")


@pytest.fixture(autouse=True)
def _reset_feedstock_outputs_state(monkeypatch):
    monkeypatch.setattr(
        feedstock_outputs, "time", SimpleNamespace(monotonic=lambda: 0.0)
    )
    feedstock_outputs._feedstock_outputs_config.cache_clear()
    feedstock_outputs._package_to_feedstock.cache_clear()
    fetch_allowed_autoreg_feedstock_globs.cache_clear()
    yield
    feedstock_outputs._feedstock_outputs_config.cache_clear()
    feedstock_outputs._package_to_feedstock.cache_clear()
    fetch_allowed_autoreg_feedstock_globs.cache_clear()


def test_feedstock_outputs():
    assert package_to_feedstock("conda-forge-pinning") == ["conda-forge-pinning"]
    assert package_to_feedstock("tk") == ["tk"]
    assert "python" in package_to_feedstock("python")


def test_feedstock_outputs_autoreg():
    assert package_to_feedstock("libllvm29") == ["llvmdev"]


def test_session_retry_configuration():
    adapter = feedstock_outputs._SESSION.get_adapter(
        "https://raw.githubusercontent.com/conda-forge/feedstock-outputs"
    )
    retry = adapter.max_retries
    assert isinstance(retry, Retry)
    assert retry.total == 5
    assert 0.5 <= retry.backoff_factor <= 1.0
    assert set(retry.status_forcelist) >= {429, 500, 502, 503, 504}
    assert retry.allowed_methods == frozenset({"GET"})
    assert retry.respect_retry_after_header is True
    assert retry.raise_on_status is False


def test_default_timeouts_and_request_kwargs(monkeypatch):
    fake = _FakeSession(
        sharded=_DummyResponse(200, json_data={"feedstocks": ["pkg"]}),
        autoreg="pkg:\n  - pkg*\n",
    )
    monkeypatch.setattr(feedstock_outputs, "_SESSION", fake)

    assert feedstock_outputs._DEFAULT_TIMEOUT == (10, 30)
    feedstock_outputs.feedstock_outputs_config()
    fetch_allowed_autoreg_feedstock_globs()
    assert package_to_feedstock("pkg") == ["pkg"]
    assert package_to_feedstock("pkg", timeout=30) == ["pkg"]
    assert is_output_allowed_for_feedstock("pkg", "pkg") is True

    config_timeouts = [
        kwargs.get("timeout")
        for url, kwargs in fake.calls
        if url.endswith("/config.json")
    ]
    autoreg_timeouts = [
        kwargs.get("timeout")
        for url, kwargs in fake.calls
        if url.endswith(_AUTOREG_SUFFIX)
    ]
    sharded_timeouts = [
        kwargs.get("timeout") for url, kwargs in fake.calls if "/outputs/" in url
    ]
    assert config_timeouts == [feedstock_outputs._DEFAULT_TIMEOUT]
    assert autoreg_timeouts == [feedstock_outputs._DEFAULT_TIMEOUT]
    assert sharded_timeouts == [
        feedstock_outputs._DEFAULT_TIMEOUT,
        30,
        feedstock_outputs._DEFAULT_TIMEOUT,
    ]


def test_transient_503_is_retried(monkeypatch):
    attempts = []

    class FlakyHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            attempts.append(self.path)
            if len(attempts) < 3:
                self.send_response(503)
                self.end_headers()
            else:
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"ok")

        def log_message(self, format, *args):
            pass

    monkeypatch.setattr(feedstock_outputs._SESSION, "trust_env", False)
    server = HTTPServer(("127.0.0.1", 0), FlakyHandler)
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    )
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/test"
        response = feedstock_outputs._SESSION.get(
            url, timeout=feedstock_outputs._DEFAULT_TIMEOUT
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert response.status_code == 200
    assert response.text == "ok"
    assert len(attempts) == 3


def test_exhausted_503_returns_response_and_raises_http_error(monkeypatch):
    attempts = []

    class UnavailableHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            attempts.append(self.path)
            self.send_response(503)
            self.end_headers()

        def log_message(self, format, *args):
            pass

    monkeypatch.setattr(feedstock_outputs._SESSION, "trust_env", False)
    monkeypatch.setattr(Retry, "sleep", lambda self, response=None: None)
    server = HTTPServer(("127.0.0.1", 0), UnavailableHandler)
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    )
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/test"
        response = feedstock_outputs._SESSION.get(
            url, timeout=feedstock_outputs._DEFAULT_TIMEOUT
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert response.status_code == 503
    assert len(attempts) > 1
    with pytest.raises(requests.exceptions.HTTPError) as excinfo:
        response.raise_for_status()
    assert excinfo.value.response.status_code == 503


def test_package_to_feedstock_union(monkeypatch):
    fake = _FakeSession(
        sharded=_DummyResponse(200, json_data={"feedstocks": ["registered"]}),
        autoreg="autoreg:\n  - union-*\n",
    )
    monkeypatch.setattr(feedstock_outputs, "_SESSION", fake)

    assert set(package_to_feedstock("union-pkg")) == {"autoreg", "registered"}


def test_package_to_feedstock_ignores_sharded_error_if_autoreg_matches(monkeypatch):
    fake = _FakeSession(
        sharded=_DummyResponse(503),
        autoreg="autoreg:\n  - union-*\n",
    )
    monkeypatch.setattr(feedstock_outputs, "_SESSION", fake)

    assert package_to_feedstock("union-pkg") == ["autoreg"]


def test_is_output_allowed_registered_skips_autoreg(monkeypatch):
    fake = _FakeSession(
        sharded=_DummyResponse(200, json_data={"feedstocks": ["fnox"]}),
    )
    monkeypatch.setattr(feedstock_outputs, "_SESSION", fake)

    assert is_output_allowed_for_feedstock("fnox", "fnox") is True
    assert not any(url.endswith(_AUTOREG_SUFFIX) for url, _ in fake.calls)


def test_is_output_allowed_other_registered_consults_autoreg(monkeypatch):
    fake = _FakeSession(
        sharded=_DummyResponse(200, json_data={"feedstocks": ["other"]}),
        autoreg="fnox:\n  - fnox*\n",
    )
    monkeypatch.setattr(feedstock_outputs, "_SESSION", fake)

    assert is_output_allowed_for_feedstock("fnox-extra", "fnox") is True
    assert any(url.endswith(_AUTOREG_SUFFIX) for url, _ in fake.calls)


def test_is_output_allowed_404_autoreg_match(monkeypatch):
    fake = _FakeSession(
        sharded=_DummyResponse(404),
        autoreg="fnox:\n  - fnox*\n",
    )
    monkeypatch.setattr(feedstock_outputs, "_SESSION", fake)

    assert is_output_allowed_for_feedstock("fnox", "fnox") is True


def test_is_output_allowed_neither(monkeypatch):
    fake = _FakeSession(
        sharded=_DummyResponse(404),
        autoreg="other:\n  - other*\n",
    )
    monkeypatch.setattr(feedstock_outputs, "_SESSION", fake)

    assert is_output_allowed_for_feedstock("fnox", "fnox") is False


def test_is_output_allowed_other_registered_autoreg_no_match(monkeypatch):
    fake = _FakeSession(
        sharded=_DummyResponse(200, json_data={"feedstocks": ["other"]}),
        autoreg="other:\n  - other*\n",
    )
    monkeypatch.setattr(feedstock_outputs, "_SESSION", fake)

    assert is_output_allowed_for_feedstock("fnox", "fnox") is False


def test_is_output_allowed_sharded_503_autoreg_match(monkeypatch):
    fake = _FakeSession(
        sharded=_DummyResponse(503),
        autoreg="fnox:\n  - fnox*\n",
    )
    monkeypatch.setattr(feedstock_outputs, "_SESSION", fake)

    assert is_output_allowed_for_feedstock("fnox", "fnox") is True


def test_is_output_allowed_sharded_503_no_autoreg_match_raises(monkeypatch):
    fake = _FakeSession(
        sharded=_DummyResponse(503),
        autoreg="other:\n  - other*\n",
    )
    monkeypatch.setattr(feedstock_outputs, "_SESSION", fake)

    with pytest.raises(requests.exceptions.HTTPError) as excinfo:
        is_output_allowed_for_feedstock("fnox", "fnox")
    assert excinfo.value.response.status_code == 503


def test_is_output_allowed_sharded_connection_error_raises(monkeypatch):
    error = requests.exceptions.ConnectionError("connection refused")
    fake = _FakeSession(
        sharded=error,
        autoreg="other:\n  - other*\n",
    )
    monkeypatch.setattr(feedstock_outputs, "_SESSION", fake)

    with pytest.raises(requests.exceptions.ConnectionError):
        is_output_allowed_for_feedstock("fnox", "fnox")
