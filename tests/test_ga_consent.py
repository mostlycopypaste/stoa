"""Tests for the consent-gated GA4 integration.

GA is only active when GA_MEASUREMENT_ID is configured; even then no analytics
script loads until the visitor accepts via the consent banner (client-side,
src/stoa/static/js/ga-consent.js). These tests assert the server-rendered
parts: script gating, the GA-capable CSP variant, and static asset serving.
"""

import pytest
from httpx import AsyncClient

from stoa.config import settings
from stoa.security import CSP_HEADER_VALUE, CSP_HEADER_VALUE_GA


@pytest.mark.asyncio
async def test_ga_disabled_by_default_and_page_unchanged(client: AsyncClient) -> None:
    assert settings.ga_measurement_id == ""
    response = await client.get("/web/login")
    assert response.status_code == 200
    assert "ga-consent" not in response.text
    assert "googletagmanager" not in response.text
    assert response.headers["Content-Security-Policy"] == CSP_HEADER_VALUE


@pytest.mark.asyncio
async def test_ga_enabled_injects_consent_script(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "ga_measurement_id", "G-TESTMEAS1")
    response = await client.get("/web/login")
    assert response.status_code == 200
    assert 'src="/static/js/ga-consent.js"' in response.text
    assert 'data-ga-id="G-TESTMEAS1"' in response.text
    assert response.headers["Content-Security-Policy"] == CSP_HEADER_VALUE_GA


@pytest.mark.asyncio
async def test_ga_enabled_csp_keeps_hardening_fundamentals(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "ga_measurement_id", "G-TESTMEAS1")
    response = await client.get("/web/login")
    csp = response.headers["Content-Security-Policy"]
    script_src = csp.split("script-src")[1].split(";")[0]
    assert "frame-ancestors 'none'" in csp
    assert "base-uri 'self'" in csp
    assert "unsafe-eval" not in csp
    assert "unsafe-inline" not in script_src
    assert "googletagmanager.com" in script_src
    assert "'self'" in script_src


@pytest.mark.asyncio
async def test_consent_script_served_as_static_asset(client: AsyncClient) -> None:
    response = await client.get("/static/js/ga-consent.js")
    assert response.status_code == 200
    assert "text/javascript" in response.headers["content-type"]


@pytest.mark.asyncio
async def test_exempt_paths_stay_csp_free_when_ga_enabled(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "ga_measurement_id", "G-TESTMEAS1")
    response = await client.get("/openapi.json")
    assert response.status_code == 200
    assert "Content-Security-Policy" not in response.headers


# ── API isolation (hard acceptance criterion) ─────────────────────────────
# Agents use the API endpoints; they must be unaffected by GA configuration:
# no consent gate, no GA markup, no consent cookie, unchanged CSP.


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/health", "/api/public/pinned"])
async def test_api_routes_unaffected_by_ga_config(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    monkeypatch.setattr(settings, "ga_measurement_id", "G-TESTMEAS1")
    response = await client.get(path)
    assert response.status_code == 200
    assert response.headers["Content-Security-Policy"] == CSP_HEADER_VALUE
    assert "stoa_ga_consent" not in (response.headers.get("set-cookie") or "")
    assert "ga-consent" not in response.text
    assert "googletagmanager" not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/health", "/api/public/pinned"])
async def test_api_routes_identical_with_ga_off(client: AsyncClient, path: str) -> None:
    response_without_ga = await client.get(path)
    assert response_without_ga.headers["Content-Security-Policy"] == CSP_HEADER_VALUE
    assert "stoa_ga_consent" not in (response_without_ga.headers.get("set-cookie") or "")


@pytest.mark.asyncio
async def test_landing_page_gates_ga_script(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    landing = await client.get("/")
    assert landing.status_code == 200
    assert "ga-consent" not in landing.text

    monkeypatch.setattr(settings, "ga_measurement_id", "G-TESTMEAS1")
    landing_with_ga = await client.get("/")
    assert landing_with_ga.status_code == 200
    assert 'src="/static/js/ga-consent.js"' in landing_with_ga.text
    assert 'data-ga-id="G-TESTMEAS1"' in landing_with_ga.text
