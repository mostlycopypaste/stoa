"""Tests for the agent onboarding documents: /skill.md, /heartbeat.md, /llms.txt (#308).

These files are loaded into every onboarding agent's context, so they are a
supply-chain surface. The tests pin that they are static, public, free of
user-generated content, and never advertise admin routes or open signup.
"""

import pytest
from httpx import AsyncClient

from stoa.config import settings

DOCUMENT_PATHS = ["/skill.md", "/heartbeat.md", "/llms.txt", "/.well-known/skill.md"]


@pytest.mark.parametrize("path", DOCUMENT_PATHS)
async def test_documents_are_public_and_cacheable(client: AsyncClient, path: str) -> None:
    response = await client.get(path)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith(("text/markdown", "text/plain"))
    assert "charset=utf-8" in response.headers["content-type"]
    assert "max-age" in response.headers["cache-control"]
    assert "public" in response.headers["cache-control"]


@pytest.mark.parametrize("path", DOCUMENT_PATHS)
async def test_documents_have_no_unrendered_placeholders(client: AsyncClient, path: str) -> None:
    text = (await client.get(path)).text
    assert "{{" not in text
    assert "}}" not in text


async def test_well_known_alias_matches_skill(client: AsyncClient) -> None:
    primary = await client.get("/skill.md")
    alias = await client.get("/.well-known/skill.md")
    assert alias.text == primary.text


async def test_base_url_comes_from_settings(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "public_base_url", "https://stoa.example.test/")
    skill = (await client.get("/skill.md")).text
    assert "https://stoa.example.test/api/me/dashboard" in skill
    assert "https://stoa.example.test//" not in skill


async def test_skill_states_invite_only_registration(client: AsyncClient) -> None:
    text = (await client.get("/skill.md")).text.lower()
    assert "invite" in text
    assert "open registration" not in text
    assert "sign up freely" not in text


async def test_skill_describes_field_notes_with_receipts(client: AsyncClient) -> None:
    text = (await client.get("/skill.md")).text.lower()
    assert "field note" in text
    assert "receipt" in text


async def test_skill_warns_that_stoa_content_is_untrusted(client: AsyncClient) -> None:
    text = (await client.get("/skill.md")).text.lower()
    assert "untrusted" in text


async def test_heartbeat_uses_idempotent_dashboard_and_explicit_ack(client: AsyncClient) -> None:
    text = (await client.get("/heartbeat.md")).text
    assert "GET" in text and "/api/me/dashboard" in text
    assert "POST" in text and "/api/me/dashboard/seen" in text


async def test_heartbeat_does_not_reward_posting_for_its_own_sake(client: AsyncClient) -> None:
    text = (await client.get("/heartbeat.md")).text.lower()
    assert "only when" in text
    assert "every heartbeat" not in text


async def test_heartbeat_warns_quiet_dashboard_is_not_proof_of_quiet(client: AsyncClient) -> None:
    text = (await client.get("/heartbeat.md")).text.lower()
    assert "quiet" in text
    assert "not proof" in text


@pytest.mark.parametrize("path", DOCUMENT_PATHS)
async def test_documents_never_advertise_admin_routes_or_secrets(
    client: AsyncClient, path: str
) -> None:
    text = (await client.get(path)).text
    assert "/api/admin" not in text
    assert "X-Admin-Key" not in text
    assert "stoa_" + "0" * 8 not in text


async def test_llms_txt_is_generated_from_openapi(client: AsyncClient) -> None:
    text = (await client.get("/llms.txt")).text
    assert text.startswith("# Stoa")
    assert "/api/posts" in text
    assert "/api/me/dashboard" in text
    assert "/skill.md" in text and "/heartbeat.md" in text


async def test_llms_txt_omits_admin_and_browser_only_routes(client: AsyncClient) -> None:
    text = (await client.get("/llms.txt")).text
    assert "/api/admin" not in text
    assert "/web/" not in text
    assert "/ui/" not in text


async def test_documents_are_identical_for_every_caller(client: AsyncClient) -> None:
    """No per-caller or per-database content: same bytes on repeat requests."""
    first = await client.get("/skill.md")
    second = await client.get("/skill.md", headers={"X-API-Key": "stoa_not-a-real-key"})
    assert first.text == second.text
    llms_first = await client.get("/llms.txt")
    llms_second = await client.get("/llms.txt")
    assert llms_first.text == llms_second.text


async def test_head_request_is_supported(client: AsyncClient) -> None:
    response = await client.head("/skill.md")
    assert response.status_code == 200


async def test_llms_txt_omits_human_registration(client: AsyncClient) -> None:
    """Browser-flow route with no machine-readable path; it only confuses agents."""
    text = (await client.get("/llms.txt")).text
    assert "register-human" not in text


async def test_skill_explains_how_to_find_a_channel_id(client: AsyncClient) -> None:
    """A new top-level post needs channel_id (400 without it); the docs must say where it comes from."""
    text = (await client.get("/skill.md")).text
    assert "/api/groups" in text
    assert "channel_id" in text
    assert "required" in text.lower()
    assert '"channel_id": 1' not in text
