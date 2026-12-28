"""Security, hardening and store-regression tests that need no FastAPI."""

from __future__ import annotations

import os
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from seatlab.auth import (
    AuthConfig,
    AuthError,
    AuthService,
    Identity,
    consteq,
    insecure_header_allowed,
    resolve_public_base,
)
from seatlab.cli import build_parser
from seatlab.metrics import OTHER_PATH, bump_path, prom_escape, route_label
from seatlab.ratelimit import RateLimiter
from seatlab.service import OpsService
from seatlab.store import Store

ROOT = Path(__file__).resolve().parents[1]

CAS_OK = """<?xml version="1.0" encoding="UTF-8"?>
<cas:serviceResponse xmlns:cas="http://www.yale.edu/tp/cas">
  <cas:authenticationSuccess>
    <cas:user>20241001</cas:user>
    <cas:attributes>
      <cas:displayName>王小明</cas:displayName>
      <cas:mail>student@example.edu</cas:mail>
    </cas:attributes>
  </cas:authenticationSuccess>
</cas:serviceResponse>"""


def cas_config(**overrides) -> AuthConfig:
    base = dict(
        mode="cas",
        trust_header=False,
        public_url="https://lib.example.edu",
        session_secret="test-secret-" * 4,
        cas_base="https://cas.example.edu/cas",
        cas_validate="https://cas.example.edu/cas/serviceValidate",
        cas_service="https://lib.example.edu/auth/callback",
        cookie_secure=False,
    )
    base.update(overrides)
    return AuthConfig(**base)


def test_compose_has_no_default_admin_key_and_binds_loopback() -> None:
    text = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "change-me-admin" not in text
    assert "SEATLAB_ADMIN_KEY: ${SEATLAB_ADMIN_KEY:?set SEATLAB_ADMIN_KEY}" in text
    assert "127.0.0.1:${SEATLAB_PORT:-8000}:8000" in text


def test_serve_defaults_to_loopback() -> None:
    args = build_parser().parse_args(["serve"])
    assert args.host == "127.0.0.1"


def test_auth_config_reads_insecure_and_forwarded_flags() -> None:
    with patch.dict(os.environ, {}, clear=True):
        cfg = AuthConfig.from_env()
        assert cfg.allow_insecure_header is False
        assert cfg.trust_forwarded_headers is False
    with patch.dict(
        os.environ,
        {
            "SEATLAB_ALLOW_INSECURE_HEADER": "1",
            "SEATLAB_TRUST_FORWARDED_HEADERS": "true",
        },
        clear=True,
    ):
        cfg = AuthConfig.from_env()
        assert cfg.allow_insecure_header is True
        assert cfg.trust_forwarded_headers is True


def test_insecure_header_allowed_only_loopback_or_opt_in() -> None:
    cfg = AuthConfig(mode="header")
    assert insecure_header_allowed(cfg, "127.0.0.1") is True
    assert insecure_header_allowed(cfg, "::1") is True
    assert insecure_header_allowed(cfg, "testclient") is True
    assert insecure_header_allowed(cfg, "10.0.0.5") is False
    opted_in = AuthConfig(mode="header", allow_insecure_header=True)
    assert insecure_header_allowed(opted_in, "10.0.0.5") is True
    with patch.dict(os.environ, {}, clear=True):
        assert insecure_header_allowed(None, "10.0.0.5") is False
    with patch.dict(os.environ, {"SEATLAB_ALLOW_INSECURE_HEADER": "1"}, clear=True):
        assert insecure_header_allowed(None, "10.0.0.5") is True


def test_consteq_handles_non_ascii() -> None:
    assert consteq("密码", "密码") is True
    assert consteq("密码", "e") is False
    assert consteq("abc", "abc") is True
    assert consteq("密码", "密码".encode("utf-8")) is True


def test_verify_state_and_csrf_reject_non_ascii_without_typeerror() -> None:
    store = Store(":memory:")
    auth = AuthService(cas_config(), store)
    _, cookie = auth.login_target("https://lib.example.edu", "/app")
    with pytest.raises(AuthError) as state_err:
        auth.verify_state("密码", cookie)
    assert state_err.value.status == 400
    token, session = auth.issue_session(Identity("20241001", name="王小明"))
    assert token
    request = SimpleNamespace(
        method="POST",
        headers={"X-CSRF-Token": "密码"},
        cookies={},
    )
    with pytest.raises(AuthError) as csrf_err:
        auth.require_csrf(request, session)
    assert csrf_err.value.status == 403
    store.close()


def test_resolve_public_base_ignores_forwarded_headers_by_default() -> None:
    cfg = AuthConfig(mode="cas", public_url="", trust_forwarded_headers=False)
    assert (
        resolve_public_base(
            cfg,
            request_base_url="http://testserver/",
            request_scheme="http",
            forwarded_proto="https",
            forwarded_host="evil.example",
        )
        == "http://testserver"
    )
    trusted = AuthConfig(mode="cas", public_url="", trust_forwarded_headers=True)
    assert (
        resolve_public_base(
            trusted,
            request_base_url="http://testserver/",
            request_scheme="http",
            forwarded_proto="https",
            forwarded_host="lib.example.edu",
        )
        == "https://lib.example.edu"
    )
    assert (
        resolve_public_base(
            trusted,
            request_base_url="http://testserver/",
            request_scheme="http",
            forwarded_host="evil.example/path",
        )
        == "http://testserver"
    )
    fixed = AuthConfig(mode="cas", public_url="https://lib.example.edu/")
    assert (
        resolve_public_base(
            fixed,
            request_base_url="http://testserver/",
            request_scheme="http",
            forwarded_host="evil.example",
        )
        == "https://lib.example.edu"
    )


def test_cas_streaming_rejects_oversized_and_unsafe_xml() -> None:
    httpx = pytest.importorskip("httpx")

    def make_auth(content: bytes) -> AuthService:
        client = httpx.Client(
            transport=httpx.MockTransport(lambda request: httpx.Response(200, content=content))
        )
        return AuthService(cas_config(), Store(":memory:"), client=client)

    oversized = make_auth(b"x" * 512_001)
    with pytest.raises(AuthError) as too_big:
        oversized.cas_identity("ST-good", "https://lib.example.edu/auth/callback")
    assert too_big.value.status == 502
    assert "too large" in too_big.value.detail

    doctype = make_auth(
        b'<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
        b'<cas:serviceResponse xmlns:cas="http://www.yale.edu/tp/cas">'
        b"<cas:authenticationSuccess><cas:user>20241001</cas:user>"
        b"</cas:authenticationSuccess></cas:serviceResponse>"
    )
    with pytest.raises(AuthError) as unsafe:
        doctype.cas_identity("ST-good", "https://lib.example.edu/auth/callback")
    assert unsafe.value.status == 502
    assert "unsafe XML" in unsafe.value.detail

    entity = make_auth(b"<!ENTITY xxe SYSTEM 'file:///etc/passwd'>")
    with pytest.raises(AuthError) as entity_err:
        entity.cas_identity("ST-good", "https://lib.example.edu/auth/callback")
    assert entity_err.value.status == 502
    assert "unsafe XML" in entity_err.value.detail

    good = make_auth(CAS_OK.encode("utf-8"))
    identity = good.cas_identity("ST-good", "https://lib.example.edu/auth/callback")
    assert identity.student_id == "20241001"
    assert identity.name == "王小明"


def test_rate_limiter_is_bounded_and_cleans_expired_keys() -> None:
    limiter = RateLimiter(window_seconds=60, max_keys=3, sweep_interval=0)
    assert limiter.allow("a", 2, now=0) is True
    assert limiter.allow("a", 2, now=1) is True
    assert limiter.allow("a", 2, now=2) is False
    assert limiter.allow("a", 2, now=61) is True
    for key in ("b", "c", "d", "e"):
        assert limiter.allow(key, 2, now=100) is True
    assert limiter.size() <= 3
    limiter.clear()
    assert limiter.size() == 0

    cleaner = RateLimiter(window_seconds=10, max_keys=10, sweep_interval=0)
    assert cleaner.allow("old", 1, now=0) is True
    assert cleaner.allow("new", 1, now=20) is True
    assert cleaner.size() == 1


def test_prometheus_helpers_escape_and_bound_labels() -> None:
    assert prom_escape('a"b\\c\nd') == 'a\\"b\\\\c\\nd'
    assert route_label(None) == OTHER_PATH
    assert route_label("x" * 201) == OTHER_PATH
    by_path: dict[str, int] = {}
    bump_path(by_path, "/a")
    bump_path(by_path, "/b")
    bump_path(by_path, "/c", max_labels=2)
    assert by_path == {"/a": 1, "/b": 1, OTHER_PATH: 1}


def test_schema_version_migrates_from_2_to_3(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    store = Store(path)
    store._execute("UPDATE settings SET value='2' WHERE key='schema_version'")
    store._commit()
    store.close()
    reopened = Store(path)
    assert reopened.schema_version == 3
    reopened.close()


def test_newer_schema_version_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "future.db"
    store = Store(path)
    store._execute("UPDATE settings SET value='99' WHERE key='schema_version'")
    store._commit()
    store.close()
    with pytest.raises(RuntimeError, match="newer than this build"):
        Store(path)


def test_concurrent_first_init_is_safe(tmp_path: Path) -> None:
    url = str(tmp_path / "race.db")
    errors: list[BaseException] = []
    stores: list[Store] = []
    services: list[OpsService] = []

    def open_store() -> None:
        try:
            store = Store(url)
            stores.append(store)
            services.append(OpsService(store))
        except BaseException as exc:  # pragma: no cover - failure path
            errors.append(exc)

    threads = [threading.Thread(target=open_store) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    assert len(stores) == 6
    for store in stores:
        assert store.schema_version == 3
        assert store.get_venue()["cap"] == 500
        assert len(store.seats()) == 500
        store.close()


def test_has_active_reservations_ignores_history_limit() -> None:
    store = Store(":memory:")
    active_id = store.insert_reservation(
        {
            "student_id": "active",
            "seat_id": 1,
            "zone": "A",
            "code": "1234",
            "status": "reserved",
            "created_at": "2026-11-21T09:00:00",
            "expires_at": "2026-11-21T09:15:00",
            "minutes": 60,
        }
    )
    assert active_id == 1
    with store.transaction(immediate=True):
        for i in range(10_001):
            store._execute(
                "INSERT INTO reservations(student_id, seat_id, zone, code, status,"
                " created_at, expires_at, minutes, reason)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    f"hist-{i}",
                    2,
                    "A",
                    "0000",
                    "released",
                    "2026-11-21T08:00:00",
                    "2026-11-21T08:15:00",
                    60,
                    "manual",
                ),
            )
    assert store.has_active_reservations() is True
    newest = store.reservations(limit=10_000)
    assert not any(row["status"] == "reserved" for row in newest)
    store.close()
