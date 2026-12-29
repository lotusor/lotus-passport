"""External security-report hardening regressions (2026-12-29).

Covers:
- dev/status & dev/login 404 when ENABLE_DEV_LOGIN=False (production default)
- JSON 404 instead of Django's HTML Not Found page
- Per-IP password-spraying rate limit on password & email-code login
- Public OAuth policy discovery endpoint stays available for boot self-check
"""
from __future__ import annotations

import uuid

import pytest
from django.test import override_settings


@pytest.mark.django_db
@override_settings(ENABLE_DEV_LOGIN=False, DEBUG=False)
def test_dev_endpoints_return_404_when_disabled(client):
    r = client.get("/api/v1/dev/status/")
    assert r.status_code == 404
    assert r["Content-Type"].startswith("application/json")

    r2 = client.get("/api/v1/dev/login/")
    assert r2.status_code == 404


@pytest.mark.django_db
@override_settings(ENABLE_DEV_LOGIN=True, DEBUG=True)
def test_dev_status_still_available_in_dev_mode(client):
    r = client.get("/api/v1/dev/status/")
    assert r.status_code == 200
    data = r.json()
    assert data["dev_login_enabled"] is True
    assert isinstance(data["providers"], list) and len(data["providers"]) > 0


@pytest.mark.django_db
def test_unknown_api_path_returns_json_404(client):
    r = client.get("/api/v1/does-not-exist-sec-test/", HTTP_ACCEPT="application/json")
    assert r.status_code == 404
    assert r["Content-Type"].startswith("application/json")
    assert r.json()["error"]["code"] == 404


@pytest.mark.django_db
def test_password_spraying_blocked_by_per_ip_login_limit(client, settings):
    settings.RATE_LIMIT_LOGIN_IP = (5, 60)
    ip = f"203.0.113.{uuid.uuid4().int % 250 + 1}"
    other_ip = f"198.51.100.{uuid.uuid4().int % 250 + 1}"

    codes = []
    for i in range(6):
        r = client.post(
            "/api/v1/login/",
            {"identifier": f"probe-{uuid.uuid4().hex[:10]}@example.invalid", "password": "Wrong123!"},
            content_type="application/json",
            REMOTE_ADDR=ip,
        )
        codes.append(r.status_code)
    assert codes[:5] == [401] * 5
    assert codes[5] == 429

    # A different source IP is not blocked by the first IP's bucket.
    r_other = client.post(
        "/api/v1/login/",
        {"identifier": f"probe-{uuid.uuid4().hex[:10]}@example.invalid", "password": "Wrong123!"},
        content_type="application/json",
        REMOTE_ADDR=other_ip,
    )
    assert r_other.status_code == 401


@pytest.mark.django_db
def test_email_login_also_has_per_ip_login_limit(client, settings):
    settings.RATE_LIMIT_LOGIN_IP = (3, 60)
    ip = f"203.0.113.{uuid.uuid4().int % 250 + 1}"
    codes = []
    for i in range(4):
        r = client.post(
            "/api/v1/login/email/",
            {"email": f"probe-{uuid.uuid4().hex[:10]}@example.invalid", "code": "000000"},
            content_type="application/json",
            REMOTE_ADDR=ip,
        )
        codes.append(r.status_code)
    assert all(c != 429 for c in codes[:3])
    assert codes[3] == 429


@pytest.mark.django_db
def test_oauth_policy_discovery_endpoint_public(client):
    r = client.get("/.well-known/passport-configuration")
    assert r.status_code == 200
    assert r["Content-Type"].startswith("application/json")


@pytest.mark.django_db
@override_settings(
    SECURE_SSL_REDIRECT=True,
    SECURE_REDIRECT_EXEMPT=["api/v1/health/", "/api/v1/health/"],
)
def test_health_endpoint_exempt_from_http_to_https_redirect(client):
    r = client.get("http://127.0.0.1:8000/api/v1/health/")
    assert r.status_code == 200
