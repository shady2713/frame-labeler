"""Unit tests for M2-03 security/secrets.py: URL normalization, 0600 store, fail-closed, scrub."""

from __future__ import annotations

import json
import logging
import os
import stat
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from frame_labeler.security.secrets import (
    REDACTED,
    SecretBindingError,
    SecretScrubFilter,
    SecretStore,
    normalize_base_url,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("http://192.168.1.50:8000/v1/", "http://192.168.1.50:8000/v1"),
        ("  HTTP://Example.COM:80/v1///  ", "http://example.com/v1"),
        ("https://api.example.com:443/openai/v1/", "https://api.example.com/openai/v1"),
        ("https://api.example.com:8443/", "https://api.example.com:8443"),
        ("http://[::1]:8000/v1/", "http://[::1]:8000/v1"),
        ("http://localhost:8000", "http://localhost:8000"),
    ],
)
def test_normalize_base_url_canonical(raw: str, expected: str) -> None:
    assert normalize_base_url(raw) == expected


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "   ",
        "ftp://127.0.0.1:8000/v1",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "http://user:pass@127.0.0.1:8000/v1",
        "http://user@127.0.0.1:8000/v1",
        "http://127.0.0.1:8000/v1?key=1",
        "http://127.0.0.1:8000/v1?",
        "http://127.0.0.1:8000/v1#section",
        "http://127.0.0.1:8000/v1#",
        "http://127.0.0.1:0/v1",
        "http://127.0.0.1:99999/v1",
        "http://127.0.0.1:8000/v1\nheader",
        "http://127.0.0.1:8000/v 1",
        "http://127.0.0.1:8000\\v1",
        "http:///v1",
    ],
)
def test_normalize_base_url_rejects_invalid(bad_url: str) -> None:
    with pytest.raises(ValueError):
        normalize_base_url(bad_url)


def test_secret_store_0600_atomic_write_and_schema(tmp_path: Path, monkeypatch) -> None:
    secrets_path = tmp_path / "secrets.json"
    fsync_calls: list[int] = []
    real_fsync = os.fsync

    def spy_fsync(fd: int) -> None:
        fsync_calls.append(fd)
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", spy_fsync)

    old_umask = os.umask(0o000)
    try:
        store = SecretStore(secrets_path)
        assert not store.has_api_key("ep_1")
        assert store.get_bound_api_key("ep_1", "http://127.0.0.1:8000/v1", 1) is None

        store.set_api_key("ep_1", "sk-secret-alpha", "HTTP://127.0.0.1:8000/v1/", 1)
    finally:
        os.umask(old_umask)

    assert secrets_path.is_file()
    assert fsync_calls
    assert stat.S_IMODE(secrets_path.stat().st_mode) == 0o600
    assert list(tmp_path.glob("*.tmp")) == []

    raw_json = json.loads(secrets_path.read_text(encoding="utf-8"))
    assert raw_json == {
        "endpoints": {
            "ep_1": {
                "api_key": "sk-secret-alpha",
                "bound_base_url": "http://127.0.0.1:8000/v1",
                "config_version": 1,
            }
        }
    }
    assert store.has_api_key("ep_1")
    assert store.get_bound_api_key("ep_1", "http://127.0.0.1:8000/v1/", 1) == "sk-secret-alpha"
    assert store.known_secrets() == {"sk-secret-alpha"}

    assert store.delete_api_key("ep_1") is True
    assert store.delete_api_key("ep_1") is False
    assert not store.has_api_key("ep_1")
    assert store.known_secrets() == set()
    assert stat.S_IMODE(secrets_path.stat().st_mode) == 0o600


def test_secret_store_fail_closed_binding_checks(tmp_path: Path) -> None:
    secrets_path = tmp_path / "secrets.json"
    store = SecretStore(secrets_path)
    store.set_api_key("ep_1", "sk-bound-token-999", "http://192.168.1.50:8000/v1", 2)

    # Exact match succeeds (even with different casing/trailing slash).
    assert (
        store.get_bound_api_key("ep_1", "HTTP://192.168.1.50:8000/v1/", 2) == "sk-bound-token-999"
    )

    # Mismatched host, port, path, or scheme -> fail-closed SecretBindingError without leaking key.
    for wrong_url in (
        "http://192.168.1.51:8000/v1",
        "http://192.168.1.50:8001/v1",
        "http://192.168.1.50:8000/v2",
        "https://192.168.1.50:8000/v1",
    ):
        with pytest.raises(SecretBindingError) as exc_info:
            store.get_bound_api_key("ep_1", wrong_url, 2)
        assert "sk-bound-token-999" not in str(exc_info.value)

    # Mismatched config_version -> fail-closed SecretBindingError.
    with pytest.raises(SecretBindingError) as exc_info:
        store.get_bound_api_key("ep_1", "http://192.168.1.50:8000/v1", 3)
    assert "sk-bound-token-999" not in str(exc_info.value)

    # rebind_api_key_version refuses mismatched URL or old version.
    with pytest.raises(SecretBindingError):
        store.rebind_api_key_version("ep_1", "http://other.local/v1", 2, 3)
    with pytest.raises(SecretBindingError):
        store.rebind_api_key_version("ep_1", "http://192.168.1.50:8000/v1", 1, 3)

    # Valid rebind updates config_version cleanly.
    assert store.rebind_api_key_version("ep_1", "http://192.168.1.50:8000/v1", 2, 3) is True
    assert store.get_bound_api_key("ep_1", "http://192.168.1.50:8000/v1", 3) == "sk-bound-token-999"
    with pytest.raises(SecretBindingError):
        store.get_bound_api_key("ep_1", "http://192.168.1.50:8000/v1", 2)


def test_secret_store_corrupt_json_and_symlink_fail_closed(tmp_path: Path) -> None:
    corrupt_path = tmp_path / "corrupt_secrets.json"
    corrupt_path.write_text("{invalid json", encoding="utf-8")
    corrupt_store = SecretStore(corrupt_path)
    with pytest.raises(SecretBindingError):
        corrupt_store.get_bound_api_key("ep_1", "http://127.0.0.1:8000/v1", 1)
    # Logging helper must never raise on corrupt file.
    assert corrupt_store.known_secrets() == set()

    target = tmp_path / "real.json"
    target.write_text('{"endpoints": {}}', encoding="utf-8")
    link = tmp_path / "link_secrets.json"
    link.symlink_to(target)
    link_store = SecretStore(link)
    with pytest.raises(SecretBindingError):
        link_store.set_api_key("ep_1", "sk-1", "http://127.0.0.1:8000/v1", 1)
    with pytest.raises(SecretBindingError):
        link_store.get_bound_api_key("ep_1", "http://127.0.0.1:8000/v1", 1)


def test_secret_store_thread_safe_concurrent_updates(tmp_path: Path) -> None:
    store = SecretStore(tmp_path / "secrets.json")

    def worker(idx: int) -> None:
        ep_id = f"ep_{idx}"
        url = f"http://127.0.0.1:{8000 + idx}/v1"
        key = f"sk-thread-key-{idx}"
        store.set_api_key(ep_id, key, url, 1)
        assert store.get_bound_api_key(ep_id, url, 1) == key

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(worker, range(16)))

    assert len(store.known_secrets()) == 16


def test_secret_scrub_filter_scrubs_headers_known_keys_args_and_exceptions(tmp_path: Path) -> None:
    store = SecretStore(tmp_path / "secrets.json")
    known_key = "sk-live-super-secret-value-42"
    unknown_bearer = "sk-ephemeral-bearer-token-99"
    store.set_api_key("ep_1", known_key, "http://127.0.0.1:8000/v1", 1)

    records: list[str] = []

    class CaptureHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(self.format(record))

    logger = logging.getLogger(f"test.scrub.{tmp_path.name}")
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    handler = CaptureHandler()
    handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
    handler.addFilter(SecretScrubFilter(store))
    logger.addHandler(handler)

    try:
        logger.info("Sending Authorization: Bearer %s to endpoint", unknown_bearer)
        logger.warning("Raw key leaked in message: %s", known_key)
        logger.warning("Header dict: {'authorization': 'Bearer %s'}", unknown_bearer)
        try:
            raise RuntimeError(f"Upstream rejected Authorization: Bearer {known_key}")
        except RuntimeError:
            logger.exception("Request failed with key %s", known_key)
    finally:
        logger.removeHandler(handler)

    assert len(records) == 4
    joined = "\n".join(records)
    assert known_key not in joined
    assert unknown_bearer not in joined
    assert joined.count(REDACTED) >= 5
