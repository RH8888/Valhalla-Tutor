import asyncio
from pathlib import Path
import ipaddress

from starlette.requests import Request
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from app.core.config import settings
from app.core.rate_limit import LoginRateLimiter, get_client_ip, is_trusted_proxy
from app.main import _is_https_request


def test_rate_limiter_allows_and_blocks():
    limiter = LoginRateLimiter(max_requests=3, window_seconds=10)
    key = "192.168.1.100"

    allowed, _ = limiter.check_allowed(key)
    assert allowed is True
    limiter.record_attempt(key)

    allowed, _ = limiter.check_allowed(key)
    assert allowed is True
    limiter.record_attempt(key)

    allowed, _ = limiter.check_allowed(key)
    assert allowed is True
    limiter.record_attempt(key)

    # 4th attempt should be blocked
    allowed, retry_after = limiter.check_allowed(key)
    assert allowed is False
    assert retry_after > 0

    # Different key is still allowed
    allowed_other, _ = limiter.check_allowed("192.168.1.101")
    assert allowed_other is True

    # After reset
    limiter.reset()
    allowed_reset, _ = limiter.check_allowed(key)
    assert allowed_reset is True


def test_shared_sqlite_rate_limiter_across_worker_instances(tmp_path: Path):
    db_file = str(tmp_path / "shared_limits.sqlite3")
    worker1 = LoginRateLimiter(max_requests=2, window_seconds=60, db_path=db_file, namespace="login")
    worker2 = LoginRateLimiter(max_requests=2, window_seconds=60, db_path=db_file, namespace="login")
    other_ns = LoginRateLimiter(max_requests=2, window_seconds=60, db_path=db_file, namespace="message")

    key = "203.0.113.10"
    assert worker1.check_allowed(key)[0] is True
    worker1.record_attempt(key)

    # Worker 2 sees attempt recorded by Worker 1
    assert worker2.check_allowed(key)[0] is True
    worker2.record_attempt(key)

    # Both workers now block the 3rd attempt
    allowed1, retry1 = worker1.check_allowed(key)
    allowed2, retry2 = worker2.check_allowed(key)
    assert allowed1 is False and retry1 > 0
    assert allowed2 is False and retry2 > 0

    # Separate namespace is unaffected
    assert other_ns.check_allowed(key)[0] is True

    # Resetting clears shared state for this namespace
    worker1.reset()
    assert worker2.check_allowed(key)[0] is True


def test_rate_limiter_clear_key(tmp_path: Path):
    mem_limiter = LoginRateLimiter(max_requests=2, window_seconds=60)
    mem_limiter.record_attempt("user:a")
    mem_limiter.record_attempt("user:a")
    mem_limiter.record_attempt("user:b")
    assert mem_limiter.check_allowed("user:a")[0] is False
    mem_limiter.clear_key("user:a")
    assert mem_limiter.check_allowed("user:a")[0] is True
    assert len(mem_limiter.attempts["user:b"]) == 1

    db_file = str(tmp_path / "clear_key.sqlite3")
    sql_limiter = LoginRateLimiter(max_requests=2, window_seconds=60, db_path=db_file, namespace="2fa")
    sql_limiter.record_attempt("user:a")
    sql_limiter.record_attempt("user:a")
    sql_limiter.record_attempt("user:b")
    assert sql_limiter.check_allowed("user:a")[0] is False
    sql_limiter.clear_key("user:a")
    assert sql_limiter.check_allowed("user:a")[0] is True
    sql_limiter.record_attempt("user:b")
    assert sql_limiter.check_allowed("user:b")[0] is False


def test_explicit_trusted_proxy_headers_reject_spoofing_and_wildcard(monkeypatch):
    def _run_through_uvicorn_proxy(peer_ip: str, xff: str, proto: str):
        captured = {}

        async def _probe(scope, receive, send):
            req = Request(scope)
            captured["ip"] = get_client_ip(req)
            captured["scheme"] = scope.get("scheme")
            captured["https"] = _is_https_request(req)

        trusted_hosts = [item.strip() for item in settings.TRUSTED_PROXIES.split(",") if item.strip()]
        mw = ProxyHeadersMiddleware(_probe, trusted_hosts=trusted_hosts)
        scope = {
            "type": "http",
            "method": "POST",
            "path": "/auth/2fa",
            "scheme": "http",
            "client": (peer_ip, 54321),
            "headers": [
                (b"host", b"valhalla.example.com"),
                (b"x-forwarded-for", xff.encode("ascii")),
                (b"x-forwarded-proto", proto.encode("ascii")),
            ],
        }
        asyncio.run(mw(scope, None, None))
        return captured

    # Trusted Docker bridge proxy: leftmost spoofed XFF is ignored; rightmost real client wins
    trusted_res = _run_through_uvicorn_proxy(
        "172.18.0.1", "198.51.100.77, 203.0.113.50", "https"
    )
    assert trusted_res == {"ip": "203.0.113.50", "scheme": "https", "https": True}

    # Untrusted peer: forwarded client IP and HTTPS proto headers are both ignored
    untrusted_res = _run_through_uvicorn_proxy(
        "198.51.100.99", "203.0.113.50", "https"
    )
    assert untrusted_res == {"ip": "198.51.100.99", "scheme": "http", "https": False}

    # Wildcard '*' in TRUSTED_PROXIES is never honored by is_trusted_proxy
    monkeypatch.setattr(settings, "TRUSTED_PROXIES", "*")
    assert is_trusted_proxy(ipaddress.ip_address("203.0.113.50")) is False

