"""Modular unit tests for the multi-page server-rendered HTML web portal (/chat, /explore, /keys, auth)."""

from __future__ import annotations

import html
import json
import re
from typing import Any, Optional

import pytest
from fastapi.testclient import TestClient

from gosmart_dictionary_service.model.search import (
    EntityNeighborhood,
    FHIRCoding,
    GraphEdgeView,
    GraphNodeView,
    MatchSource,
    NLUIntent,
    NLUParseResult,
    RelatedConceptHit,
    RelationDirection,
    SearchEntityType,
    SearchHit,
    SearchResponse,
    build_drilldown_url,
)
from gosmart_dictionary_service.service.chat_service import ChatNLUSummary, ChatResponse, search_hit_to_citation
from gosmart_dictionary_service.web.router import (
    MCP_API_KEY_PLACEHOLDER,
    build_mcp_client_guide,
    normalize_mcp_endpoint_url,
)
from tests.unit.test_auth_api import _patch_services


def _extract_csrf(html_text: str) -> str:
    match = re.search(r'name="csrf_token"\s+value="([^"]+)"', html_text)
    assert match is not None, "Expected hidden csrf_token input in HTML form"
    return match.group(1)


class _PortalStubSearchService:
    """Stub SearchService for /explore route unit tests."""

    def __init__(self, neighborhood: EntityNeighborhood, search_resp: SearchResponse) -> None:
        self._neighborhood = neighborhood
        self._search_resp = search_resp
        self.search_calls = 0
        self.inspect_calls = 0

    async def inspect_entity(
        self,
        *,
        node_id: Optional[str] = None,
        code: Optional[str] = None,
        **_kwargs: Any,
    ) -> Optional[EntityNeighborhood]:
        self.inspect_calls += 1
        if node_id == "missing-id" or code == "MISSING":
            return None
        return self._neighborhood

    async def search(self, *_args: Any, **_kwargs: Any) -> SearchResponse:
        self.search_calls += 1
        return self._search_resp


class _RichChatStub:
    """Stub DictionaryChatService returning NLU metadata, warnings, and related chips."""

    def __init__(self, response: ChatResponse) -> None:
        self._response = response

    async def resolve_inference_config(self, **_kwargs: Any) -> Any:
        from gosmart_dictionary_service.model.llm_config import LLM_Config

        return LLM_Config(tag="inference-v1", provider="ollama", model="gemma4:e2b")

    async def chat(self, _req: Any) -> ChatResponse:
        return self._response


def test_root_content_negotiation_and_static_assets(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_services(monkeypatch, dev_mode=True)

    # Default / JSON API client gets service metadata JSON
    json_resp = client.get("/", headers={"Accept": "application/json"})
    assert json_resp.status_code == 200
    assert json_resp.json()["name"] == "GoSmart DS"

    # Browser Accept: text/html gets multi-page HTML home page
    html_resp = client.get("/", headers={"Accept": "text/html,application/xhtml+xml"})
    assert html_resp.status_code == 200
    assert "text/html" in html_resp.headers["content-type"]
    assert "GoSmart Health Dictionary Service" in html_resp.text
    assert 'href="/register"' in html_resp.text
    assert 'href="/login"' in html_resp.text

    # Static CSS and small JS assets are served cleanly
    css = client.get("/static/style.css")
    assert css.status_code == 200
    assert "text/css" in css.headers["content-type"]

    js = client.get("/static/portal.js")
    assert js.status_code == 200


def test_unauthenticated_keys_chat_and_explore_redirect_to_login(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_services(monkeypatch, dev_mode=True)

    keys_resp = client.get("/keys", follow_redirects=False)
    assert keys_resp.status_code == 303
    assert keys_resp.headers["location"] == "/login?next=/keys"

    chat_resp = client.get("/chat", follow_redirects=False)
    assert chat_resp.status_code == 303
    assert chat_resp.headers["location"] == "/login?next=/chat"

    explore_resp = client.get("/explore?id=uuid-loinc-87279-6", follow_redirects=False)
    assert explore_resp.status_code == 303
    assert explore_resp.headers["location"] == "/login?next=/explore?id=uuid-loinc-87279-6"


def test_full_html_portal_journey_register_verify_login_keys_chat_logout(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_services(monkeypatch, dev_mode=True)

    # 1. Load /register and extract CSRF token
    reg_page = client.get("/register")
    assert reg_page.status_code == 200
    csrf = _extract_csrf(reg_page.text)

    # 2. Missing CSRF is rejected (403)
    bad_csrf = client.post(
        "/register",
        data={
            "email": "webuser@example.org",
            "display_name": "Web User",
            "password": "StrongPassword123!",
            "password_confirm": "StrongPassword123!",
            "terms_accepted": "on",
            "csrf_token": "tampered-token",
        },
    )
    assert bad_csrf.status_code == 403

    # 3. Password mismatch returns 400 with helpful error
    mismatch = client.post(
        "/register",
        data={
            "email": "webuser@example.org",
            "display_name": "Web User",
            "password": "StrongPassword123!",
            "password_confirm": "DifferentPassword!",
            "terms_accepted": "on",
            "csrf_token": csrf,
        },
    )
    assert mismatch.status_code == 400
    assert "Passwords do not match" in mismatch.text

    # 4. Valid registration displays DEV_MODE local verification link
    reg_ok = client.post(
        "/register",
        data={
            "email": "webuser@example.org",
            "display_name": "Web User",
            "password": "StrongPassword123!",
            "password_confirm": "StrongPassword123!",
            "terms_accepted": "on",
            "csrf_token": csrf,
        },
    )
    assert reg_ok.status_code == 201
    assert "DEV_MODE Local Verification Link" in reg_ok.text
    link_match = re.search(r"/verify-email\?token=([A-Za-z0-9_\-]+)", reg_ok.text)
    assert link_match is not None
    verify_path = link_match.group(0)

    # 5. Click verification link -> account activated
    verify_page = client.get(verify_path)
    assert verify_page.status_code == 200
    assert "Email verified!" in verify_page.text
    assert "webuser@example.org" in verify_page.text

    # 6. Log in via /login -> receives HttpOnly session cookie and redirects to /keys
    login_page = client.get("/login")
    assert login_page.status_code == 200
    login_csrf = _extract_csrf(login_page.text)

    login_submit = client.post(
        "/login",
        data={
            "email": "webuser@example.org",
            "password": "StrongPassword123!",
            "next_url": "/keys",
            "csrf_token": login_csrf,
        },
        follow_redirects=False,
    )
    assert login_submit.status_code == 303
    assert login_submit.headers["location"] == "/keys"
    assert "gosmart_ds_session" in login_submit.cookies

    # 7. Visit /keys and generate an API key
    keys_page = client.get("/keys")
    assert keys_page.status_code == 200
    assert "webuser@example.org" in keys_page.text
    keys_csrf = _extract_csrf(keys_page.text)

    create_key = client.post(
        "/keys/create",
        data={"name": "Research CLI", "expires_in_days": "90", "csrf_token": keys_csrf},
    )
    assert create_key.status_code == 201
    assert "Save your new API key now" in create_key.text
    assert "Research CLI" in create_key.text
    key_match = re.search(r'id="generated-api-key">([^<]+)<', create_key.text)
    assert key_match is not None
    generated_key = key_match.group(1).strip()
    assert generated_key.startswith("gs_dict_")

    # Verify generated key works on REST /api/v1/auth/me
    me_via_key = client.get("/api/v1/auth/me", headers={"X-API-Key": generated_key})
    assert me_via_key.status_code == 200
    assert me_via_key.json()["email"] == "webuser@example.org"

    # 8. Revoke the API key via HTML form
    revoke_match = re.search(r'action="/keys/([^/]+)/revoke"', create_key.text)
    assert revoke_match is not None
    key_id = revoke_match.group(1)
    revoke_submit = client.post(
        f"/keys/{key_id}/revoke",
        data={"csrf_token": keys_csrf},
        follow_redirects=True,
    )
    assert revoke_submit.status_code == 200
    assert "API key revoked successfully" in revoke_submit.text

    # 9. Visit /chat (with prefill query & scope controls) and submit via HTML form + /api/v1/chat
    chat_page = client.get("/chat?q=What+is+(0018,0050)%3F&scope=dicom")
    assert chat_page.status_code == 200
    assert "Dictionary AI Chat" in chat_page.text
    assert 'name="scope"' in chat_page.text
    assert 'name="include_related"' in chat_page.text
    assert "What is (0018,0050)?" in chat_page.text
    chat_csrf = _extract_csrf(chat_page.text)

    chat_html_post = client.post(
        "/chat",
        data={
            "message": "What is (0018,0050)?",
            "scope": "auto",
            "include_context": "on",
            "include_related": "on",
            "csrf_token": chat_csrf,
        },
    )
    assert chat_html_post.status_code == 200
    assert "citation-drawer" in chat_html_post.text
    assert "citation-table" in chat_html_post.text
    assert "/explore?" in chat_html_post.text
    assert "SliceThickness" in chat_html_post.text

    chat_api_cookie = client.post(
        "/api/v1/chat",
        json={"message": "What is (0018,0050)?", "include_context": True, "scope": "dicom", "include_related": True},
    )
    assert chat_api_cookie.status_code == 200
    assert chat_api_cookie.json()["citations"][0]["identifier"] == "(0018,0050)"
    assert chat_api_cookie.json()["citations"][0]["drilldown_url"].startswith("/explore?")

    # 10. Log out via POST /logout -> session cookie cleared, /keys redirects to /login again
    logout_resp = client.post(
        "/logout",
        data={"csrf_token": chat_csrf},
        follow_redirects=False,
    )
    assert logout_resp.status_code == 303
    assert logout_resp.headers["location"] == "/login?logged_out=1"

    after_logout = client.get("/keys", follow_redirects=False)
    assert after_logout.status_code == 303
    assert after_logout.headers["location"] == "/login?next=/keys"


def test_chat_nlu_warnings_and_explore_entity_drilldown_page(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_users = _patch_services(monkeypatch, dev_mode=True)

    # Create & verify user + log in
    reg_page = client.get("/register")
    csrf = _extract_csrf(reg_page.text)
    reg_ok = client.post(
        "/register",
        data={
            "email": "explorer@example.org",
            "display_name": "Explorer User",
            "password": "StrongPassword123!",
            "password_confirm": "StrongPassword123!",
            "terms_accepted": "on",
            "csrf_token": csrf,
        },
    )
    verify_match = re.search(r"/verify-email\?token=([A-Za-z0-9_\-]+)", reg_ok.text)
    assert verify_match is not None
    client.get(verify_match.group(0))
    login_csrf = _extract_csrf(client.get("/login").text)
    client.post(
        "/login",
        data={
            "email": "explorer@example.org",
            "password": "StrongPassword123!",
            "next_url": "/explore",
            "csrf_token": login_csrf,
        },
        follow_redirects=False,
    )
    assert fake_users is not None

    seed_hit = SearchHit(
        id="uuid-loinc-87279-6",
        entity_type=SearchEntityType.CONCEPT,
        score=1.0,
        match_sources=[MatchSource.EXACT_CODE],
        coding=FHIRCoding(system="http://loinc.org", code="87279-6", display="CT Chest for screening"),
        macro="http://loinc.org|87279-6|CT Chest for screening",
        properties={
            "vocabulary": "LOINC",
            "domain": "Measurement",
            "concept_class": "Rad",
            "standard": "S",
            "deprecated": False,
            "synonyms": ["Low-dose screening CT thorax"],
        },
        related=[
            RelatedConceptHit(
                id="uuid-snomed-169069000",
                entity_type=SearchEntityType.CONCEPT,
                direction=RelationDirection.FORWARD,
                relation_reason=MatchSource.MAPS_TO,
                relationship_id="Maps to",
                score=0.96,
                coding=FHIRCoding(
                    system="http://snomed.info/sct",
                    code="169069000",
                    display="Computed tomography of chest",
                ),
                macro="http://snomed.info/sct|169069000|Computed tomography of chest",
                properties={"vocabulary": "SNOMED", "domain": "Procedure", "standard": "S"},
            )
        ],
    )
    seed_url = build_drilldown_url(
        node_id=seed_hit.id,
        entity_type=seed_hit.entity_type,
        vocabulary="LOINC",
        code="87279-6",
    )
    neighborhood = EntityNeighborhood(
        seed=seed_hit,
        drilldown_url=seed_url,
        nodes=[
            GraphNodeView(
                id=seed_hit.id,
                entity_type=SearchEntityType.CONCEPT,
                code="87279-6",
                display="CT Chest for screening",
                vocabulary="LOINC",
                is_seed=True,
                drilldown_url=seed_url,
                macro=seed_hit.macro,
            ),
            GraphNodeView(
                id="uuid-snomed-169069000",
                entity_type=SearchEntityType.CONCEPT,
                code="169069000",
                display="Computed tomography of chest",
                vocabulary="SNOMED",
                is_seed=False,
                drilldown_url="/explore?id=uuid-snomed-169069000",
                macro="http://snomed.info/sct|169069000|Computed tomography of chest",
            ),
        ],
        edges=[
            GraphEdgeView(
                source_id=seed_hit.id,
                target_id="uuid-snomed-169069000",
                predicate="Maps to",
                category=MatchSource.MAPS_TO,
                direction=RelationDirection.FORWARD,
            )
        ],
    )
    search_resp = SearchResponse(
        query="chest CT",
        nlu=NLUParseResult(raw_query="chest CT", normalized_query="chest CT", intent=NLUIntent.SEARCH),
        total_hits=1,
        hits=[seed_hit],
        duration_ms=9.4,
    )
    for target in ("gosmart_dictionary_service.web.router.search_service",):
        monkeypatch.setattr(target, _PortalStubSearchService(neighborhood, search_resp))

    # 1. Inspect /explore entity drill-down page -> renders properties, macro, clickable crosswalk row & graph JSON
    explore_resp = client.get("/explore?id=uuid-loinc-87279-6&entity_type=Concept&vocab=LOINC&code=87279-6")
    assert explore_resp.status_code == 200
    assert "LOINC:87279-6" in explore_resp.text
    assert "CT Chest for screening" in explore_resp.text
    assert "http://loinc.org|87279-6|CT Chest for screening" in explore_resp.text
    assert "SNOMED:169069000" in explore_resp.text
    assert "Crosswalks &amp; Lifecycle Mappings" in explore_resp.text
    assert 'id="entity-graph-data"' in explore_resp.text
    assert "Graph Neighborhood: 2 nodes" in explore_resp.text

    # 2. Search directly on /explore?q=...
    explore_search = client.get("/explore?q=chest+CT&scope=clinical")
    assert explore_search.status_code == 200
    assert "Search Results (1)" in explore_search.text
    assert "LOINC:87279-6" in explore_search.text

    # 3. Unknown entity returns clean 404 alert page
    missing_resp = client.get("/explore?id=missing-id")
    assert missing_resp.status_code == 404
    assert "was not found in the active Neo4j database" in missing_resp.text

    # 4. Verify /chat server-rendered NLU bar + warnings + related chips
    rich_resp = ChatResponse(
        reply="LOINC 87279-6 maps to SNOMED 169069000.",
        model="gemma4:e2b",
        provider="ollama",
        citations=[search_hit_to_citation(seed_hit)],
        nlu=ChatNLUSummary(
            intent="crosswalk",
            provider="gosmart-nlu",
            normalized_query="LOINC 87279-6",
            rewritten_query="CT Chest for screening",
            extracted_codes=["LOINC:87279-6"],
            target_vocabularies=["SNOMED"],
        ),
        warnings=["Schema 'RXNORM' is not loaded in active Neo4j."],
        search_duration_ms=11.2,
    )
    for target in ("gosmart_dictionary_service.web.router.chat_service",):
        monkeypatch.setattr(target, _RichChatStub(rich_resp))

    chat_csrf = _extract_csrf(client.get("/chat").text)
    rich_post = client.post(
        "/chat",
        data={"message": "Crosswalk LOINC 87279-6", "include_context": "on", "csrf_token": chat_csrf},
    )
    assert rich_post.status_code == 200
    assert "CROSSWALK" in rich_post.text
    assert "CT Chest for screening" in rich_post.text
    assert "RXNORM" in rich_post.text
    assert "SNOMED:169069000" in rich_post.text


def test_explore_and_chat_loading_indicator_markup_and_assets(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_services(monkeypatch, dev_mode=True)

    # Authenticate a modular test user so /explore and /chat render HTML
    reg_csrf = _extract_csrf(client.get("/register").text)
    reg_ok = client.post(
        "/register",
        data={
            "email": "spinner-check@example.org",
            "display_name": "Spinner Check",
            "password": "StrongPassword123!",
            "password_confirm": "StrongPassword123!",
            "terms_accepted": "on",
            "csrf_token": reg_csrf,
        },
    )
    verify_match = re.search(r"/verify-email\?token=([A-Za-z0-9_\-]+)", reg_ok.text)
    assert verify_match is not None
    client.get(verify_match.group(0))
    login_csrf = _extract_csrf(client.get("/login").text)
    client.post(
        "/login",
        data={
            "email": "spinner-check@example.org",
            "password": "StrongPassword123!",
            "next_url": "/explore",
            "csrf_token": login_csrf,
        },
        follow_redirects=False,
    )

    # /explore renders form hooks, submit button ID, and hidden live status bar
    explore_page = client.get("/explore")
    assert explore_page.status_code == 200
    assert 'id="explore-search-form"' in explore_page.text
    assert 'id="explore-search-btn"' in explore_page.text
    assert 'id="explore-status"' in explore_page.text
    assert 'id="explore-status-text"' in explore_page.text
    assert 'role="status"' in explore_page.text
    assert 'aria-live="polite"' in explore_page.text
    assert "loading-spinner" in explore_page.text

    # /chat renders submit button ID and spinner-ready status region
    chat_page = client.get("/chat")
    assert chat_page.status_code == 200
    assert 'id="chat-submit-btn"' in chat_page.text
    assert 'id="chat-status"' in chat_page.text
    assert "chat-status-indicator" in chat_page.text
    assert 'role="status"' in chat_page.text

    # Static CSS defines disabled button styling, spinner keyframes, and status bar classes
    css = client.get("/static/style.css")
    assert css.status_code == 200
    assert ".btn:disabled" in css.text
    assert "@keyframes gosmart-spin" in css.text
    assert ".loading-spinner" in css.text
    assert ".search-status-bar" in css.text
    assert ".chat-status-indicator" in css.text

    # Static JS defines Explorer + Chat loading helpers and bfcache pageshow reset
    js = client.get("/static/portal.js")
    assert js.status_code == 200
    assert "initExploreSearch" in js.text
    assert "initChatForm" in js.text
    assert "setButtonLoading" in js.text
    assert "createStageTicker" in js.text
    assert 'addEventListener("pageshow"' in js.text
    assert "initMcpSetup" in js.text


def test_mcp_url_normalization_and_agent_guides() -> None:
    # Bare remote domain -> https://<domain>/mcp
    assert normalize_mcp_endpoint_url("dictionary.gosmart.health", "http://127.0.0.1:8081") == (
        "https://dictionary.gosmart.health",
        "https://dictionary.gosmart.health/mcp",
    )
    # Bare loopback host:port -> http://<host:port>/mcp
    assert normalize_mcp_endpoint_url("127.0.0.1:8081", "https://dictionary.gosmart.health") == (
        "http://127.0.0.1:8081",
        "http://127.0.0.1:8081/mcp",
    )
    assert normalize_mcp_endpoint_url("localhost:8081/", "https://dictionary.gosmart.health") == (
        "http://localhost:8081",
        "http://localhost:8081/mcp",
    )
    # Full URL with duplicate /mcp or /mcp-sse/sse stripped cleanly (preserving reverse-proxy subpaths)
    assert normalize_mcp_endpoint_url("https://dict.gosmart.health/mcp/", "http://127.0.0.1:8081") == (
        "https://dict.gosmart.health",
        "https://dict.gosmart.health/mcp",
    )
    assert normalize_mcp_endpoint_url("https://gosmart.health/dictionary/mcp-sse/sse", "http://127.0.0.1:8081") == (
        "https://gosmart.health/dictionary",
        "https://gosmart.health/dictionary/mcp",
    )

    sample_key = "gs_dict_a1b2c3d4_testsecret"

    # 1. Cursor ("url" + mcp.json)
    cursor_guide = build_mcp_client_guide(
        agent="cursor",
        raw_host="dict.gosmart.health",
        default_origin="http://127.0.0.1:8081",
        api_key=sample_key,
    )
    assert cursor_guide["download_filename"] == "mcp.json"
    assert any(loc["path"] == "~/.cursor/mcp.json" for loc in cursor_guide["config_locations"])
    cursor_json = json.loads(cursor_guide["json_config"])
    assert cursor_json["mcpServers"]["gosmart-dictionary"] == {
        "url": "https://dict.gosmart.health/mcp",
        "headers": {"X-API-Key": sample_key},
    }

    # 2. Claude Code ("claude" alias -> "claude-code", "type": "http" + .mcp.json + CLI one-liner)
    claude_code_guide = build_mcp_client_guide(
        agent="claude",
        raw_host="dict.gosmart.health",
        default_origin="http://127.0.0.1:8081",
        api_key=sample_key,
    )
    assert claude_code_guide["agent"] == "claude-code"
    assert claude_code_guide["download_filename"] == ".mcp.json"
    assert "claude mcp add --transport http" in str(claude_code_guide["cli_command"])
    assert any(loc["path"] == ".mcp.json" for loc in claude_code_guide["config_locations"])
    claude_code_json = json.loads(claude_code_guide["json_config"])
    assert claude_code_json["mcpServers"]["gosmart-dictionary"] == {
        "type": "http",
        "url": "https://dict.gosmart.health/mcp",
        "headers": {"X-API-Key": sample_key},
    }

    # 3. Claude Desktop (npx mcp-remote bridge + claude_desktop_config.json)
    claude_desktop_guide = build_mcp_client_guide(
        agent="claude-desktop",
        raw_host="dict.gosmart.health",
        default_origin="http://127.0.0.1:8081",
        api_key=sample_key,
    )
    assert claude_desktop_guide["download_filename"] == "claude_desktop_config.json"
    claude_desktop_json = json.loads(claude_desktop_guide["json_config"])
    desktop_srv = claude_desktop_json["mcpServers"]["gosmart-dictionary"]
    assert desktop_srv["command"] == "npx"
    assert "mcp-remote" in desktop_srv["args"]
    assert "https://dict.gosmart.health/mcp" in desktop_srv["args"]
    assert desktop_srv["env"]["GOSMART_API_KEY"] == sample_key

    # 4. Gemini CLI ("httpUrl" + settings.json + gemini mcp add CLI one-liner)
    gemini_guide = build_mcp_client_guide(
        agent="gemini",
        raw_host="dict.gosmart.health",
        default_origin="http://127.0.0.1:8081",
        api_key=sample_key,
    )
    assert gemini_guide["download_filename"] == "settings.json"
    assert "gemini mcp add --transport http" in str(gemini_guide["cli_command"])
    assert any(loc["path"] == "~/.gemini/settings.json" for loc in gemini_guide["config_locations"])
    gemini_json = json.loads(gemini_guide["json_config"])
    assert gemini_json["mcpServers"]["gosmart-dictionary"] == {
        "httpUrl": "https://dict.gosmart.health/mcp",
        "headers": {"X-API-Key": sample_key},
    }

    # 5. Antigravity ("serverUrl" — distinct from Gemini CLI's "httpUrl" — + mcp_config.json)
    antigravity_guide = build_mcp_client_guide(
        agent="antigravity",
        raw_host="dict.gosmart.health",
        default_origin="http://127.0.0.1:8081",
        api_key=None,
    )
    assert antigravity_guide["download_filename"] == "mcp_config.json"
    assert antigravity_guide["has_real_key"] is False
    assert any(loc["path"] == "~/.gemini/config/mcp_config.json" for loc in antigravity_guide["config_locations"])
    assert any(loc["path"] == ".agents/mcp_config.json" for loc in antigravity_guide["config_locations"])
    antigravity_json = json.loads(antigravity_guide["json_config"])
    assert antigravity_json["mcpServers"]["gosmart-dictionary"] == {
        "serverUrl": "https://dict.gosmart.health/mcp",
        "headers": {"X-API-Key": MCP_API_KEY_PLACEHOLDER},
    }


def test_keys_page_mcp_configurator_paths_download_and_one_time_key_injection(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_services(monkeypatch, dev_mode=True)

    # Unauthenticated download endpoint redirects to /login
    unauth_dl = client.get("/keys/mcp-config.json?agent=cursor", follow_redirects=False)
    assert unauth_dl.status_code == 303
    assert unauth_dl.headers["location"] == "/login?next=/keys"

    # Register, verify, and log in a modular test user
    reg_csrf = _extract_csrf(client.get("/register").text)
    reg_ok = client.post(
        "/register",
        data={
            "email": "mcp-config-user@example.org",
            "display_name": "MCP Config User",
            "password": "StrongPassword123!",
            "password_confirm": "StrongPassword123!",
            "terms_accepted": "on",
            "csrf_token": reg_csrf,
        },
    )
    verify_match = re.search(r"/verify-email\?token=([A-Za-z0-9_\-]+)", reg_ok.text)
    assert verify_match is not None
    client.get(verify_match.group(0))
    login_csrf = _extract_csrf(client.get("/login").text)
    client.post(
        "/login",
        data={
            "email": "mcp-config-user@example.org",
            "password": "StrongPassword123!",
            "next_url": "/keys",
            "csrf_token": login_csrf,
        },
        follow_redirects=False,
    )

    # 1. GET /keys with Antigravity + custom hostname shows paths, Copy JSON, Download mcp_config.json & placeholder
    ag_page = client.get("/keys?agent=antigravity&mcp_host=dict.gosmart.health")
    assert ag_page.status_code == 200
    assert 'id="mcp-setup"' in ag_page.text
    assert "~/.gemini/config/mcp_config.json" in ag_page.text
    assert ".agents/mcp_config.json" in ag_page.text
    assert 'id="mcp-copy-json-btn"' in ag_page.text
    assert 'id="mcp-download-btn"' in ag_page.text
    assert 'download="mcp_config.json"' in ag_page.text
    ag_snippet_match = re.search(r'id="mcp-config-json">([^<]+)<', ag_page.text)
    assert ag_snippet_match is not None
    ag_json = json.loads(html.unescape(ag_snippet_match.group(1)))
    assert ag_json["mcpServers"]["gosmart-dictionary"] == {
        "serverUrl": "https://dict.gosmart.health/mcp",
        "headers": {"X-API-Key": MCP_API_KEY_PLACEHOLDER},
    }

    # 2. POST /keys/create with agent=gemini & mcp_host=dict.gosmart.health auto-injects the newly created API key
    keys_csrf = _extract_csrf(ag_page.text)
    created_resp = client.post(
        "/keys/create",
        data={
            "name": "MCP — Gemini CLI",
            "agent": "gemini",
            "mcp_host": "dict.gosmart.health",
            "csrf_token": keys_csrf,
        },
    )
    assert created_resp.status_code == 201
    raw_key_match = re.search(r'id="generated-api-key">([^<]+)<', created_resp.text)
    assert raw_key_match is not None
    generated_key = raw_key_match.group(1).strip()
    assert generated_key.startswith("gs_dict_")
    assert "~/.gemini/settings.json" in created_resp.text
    assert 'download="settings.json"' in created_resp.text

    gem_snippet_match = re.search(r'id="mcp-config-json">([^<]+)<', created_resp.text)
    assert gem_snippet_match is not None
    gem_json = json.loads(html.unescape(gem_snippet_match.group(1)))
    assert gem_json["mcpServers"]["gosmart-dictionary"] == {
        "httpUrl": "https://dict.gosmart.health/mcp",
        "headers": {"X-API-Key": generated_key},
    }

    # 3. Subsequent GET /keys never leaks raw API key secrets (one-way SHA-256 hash storage preserved)
    followup_get = client.get("/keys?agent=gemini&mcp_host=dict.gosmart.health")
    assert followup_get.status_code == 200
    assert generated_key not in followup_get.text

    # 4. Progressive server-side Download JSON route returns attachment with canonical filename
    dl_resp = client.get("/keys/mcp-config.json?agent=cursor&mcp_host=dict.gosmart.health")
    assert dl_resp.status_code == 200
    assert "application/json" in dl_resp.headers["content-type"]
    assert dl_resp.headers["content-disposition"] == 'attachment; filename="mcp.json"'
    assert dl_resp.headers["cache-control"] == "no-store"
    dl_payload = dl_resp.json()
    assert dl_payload["mcpServers"]["gosmart-dictionary"] == {
        "url": "https://dict.gosmart.health/mcp",
        "headers": {"X-API-Key": MCP_API_KEY_PLACEHOLDER},
    }


def test_dark_mode_theme_markup_css_tokens_and_toggle_script(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_services(monkeypatch, dev_mode=True)

    # Base HTML renders color-scheme meta, pre-paint theme boot script, and topbar toggle button
    home_html = client.get("/", headers={"Accept": "text/html"})
    assert home_html.status_code == 200
    assert '<meta name="color-scheme" content="light dark">' in home_html.text
    assert "gosmart_ds_theme" in home_html.text
    assert 'id="theme-toggle-btn"' in home_html.text

    # Stylesheet defines dark mode tokens for explicit [data-theme="dark"] and OS prefers-color-scheme
    css = client.get("/static/style.css")
    assert css.status_code == 200
    assert ':root[data-theme="dark"]' in css.text
    assert "@media (prefers-color-scheme: dark)" in css.text
    assert "color-scheme: dark;" in css.text
    assert "--input-bg:" in css.text

    # Portal JS wires up the theme toggle handler
    js = client.get("/static/portal.js")
    assert js.status_code == 200
    assert "initThemeToggle" in js.text
    assert "gosmart_ds_theme" in js.text


def test_web_portal_quota_badge_local_time_attributes_and_429_banners(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_services(monkeypatch, dev_mode=True, limit_per_5h=1)

    seed_hit = SearchHit(
        id="uuid-loinc-87279-6",
        entity_type=SearchEntityType.CONCEPT,
        score=1.0,
        match_sources=[MatchSource.EXACT_CODE],
        coding=FHIRCoding(system="http://loinc.org", code="87279-6", display="CT Chest for screening"),
        macro="http://loinc.org|87279-6|CT Chest for screening",
        properties={"vocabulary": "LOINC", "domain": "Measurement", "standard": "S"},
    )
    neighborhood = EntityNeighborhood(
        seed=seed_hit,
        drilldown_url="/explore?id=uuid-loinc-87279-6&entity_type=Concept&vocab=LOINC&code=87279-6",
        nodes=[],
        edges=[],
    )
    search_resp = SearchResponse(
        query="chest CT",
        nlu=NLUParseResult(raw_query="chest CT", normalized_query="chest CT", intent=NLUIntent.SEARCH),
        total_hits=1,
        hits=[seed_hit],
        duration_ms=5.2,
    )
    stub_search = _PortalStubSearchService(neighborhood, search_resp)
    monkeypatch.setattr("gosmart_dictionary_service.web.router.search_service", stub_search)

    # Register, verify, and log in
    reg_csrf = _extract_csrf(client.get("/register").text)
    reg_ok = client.post(
        "/register",
        data={
            "email": "portal-quota@example.org",
            "display_name": "Portal Quota User",
            "password": "StrongPassword123!",
            "password_confirm": "StrongPassword123!",
            "terms_accepted": "on",
            "csrf_token": reg_csrf,
        },
    )
    verify_match = re.search(r"/verify-email\?token=([A-Za-z0-9_\-]+)", reg_ok.text)
    assert verify_match is not None
    client.get(verify_match.group(0))
    login_csrf = _extract_csrf(client.get("/login").text)
    client.post(
        "/login",
        data={
            "email": "portal-quota@example.org",
            "password": "StrongPassword123!",
            "next_url": "/explore",
            "csrf_token": login_csrf,
        },
        follow_redirects=False,
    )

    # 1. Exact entity drill-down (/explore?id=...) is UNMETERED -> 1 / 1 queries left
    drilldown_ok = client.get("/explore?id=uuid-loinc-87279-6&vocab=LOINC&code=87279-6")
    assert drilldown_ok.status_code == 200
    assert 'id="nav-quota-badge"' in drilldown_ok.text
    assert "1 / 1 queries left" in drilldown_ok.text
    assert "data-local-epoch=" in drilldown_ok.text
    assert "Technical demonstration, not for clinical use." in drilldown_ok.text
    assert 'href="https://gosmart.health/docs/gosmart-dictionary-service/"' in drilldown_ok.text
    assert stub_search.inspect_calls == 1
    assert stub_search.search_calls == 0

    # 2. Natural-language search (/explore?q=...) consumes 1 query -> 0 / 1 queries left
    s1 = client.get("/explore?q=chest+CT")
    assert s1.status_code == 200
    assert "0 / 1 queries left" in s1.text
    assert s1.headers["X-RateLimit-Remaining"] == "0"
    assert stub_search.search_calls == 1

    # 3. Next /explore?q=... returns HTTP 429 with #quota-exceeded-banner & data-local-epoch (search not called)
    s2 = client.get("/explore?q=acute+pneumonia")
    assert s2.status_code == 429
    assert 'id="quota-exceeded-banner"' in s2.text
    assert 'id="quota-exceeded-reset-time"' in s2.text
    assert "data-local-epoch=" in s2.text
    assert "Retry-After" in s2.headers
    assert stub_search.search_calls == 1  # Unchanged!

    # 4. Non-JS POST /chat fallback also returns HTTP 429 with #quota-exceeded-banner
    chat_page = client.get("/chat")
    assert chat_page.status_code == 200
    assert "Technical demonstration, not for clinical use." in chat_page.text
    assert 'href="https://gosmart.health/docs/gosmart-dictionary-service/"' in chat_page.text
    chat_csrf = _extract_csrf(chat_page.text)
    chat_blocked = client.post(
        "/chat",
        data={"message": "Should be rate limited", "include_context": "on", "csrf_token": chat_csrf},
    )
    assert chat_blocked.status_code == 429
    assert 'id="quota-exceeded-banner"' in chat_blocked.text
    assert "5-Hour Demonstration Search Quota Reached" in chat_blocked.text

    # 5. Deterministic drill-down STILL works (200 OK) even while search quota is exhausted!
    still_works = client.get("/explore?id=uuid-loinc-87279-6&vocab=LOINC&code=87279-6")
    assert still_works.status_code == 200
    assert "CT Chest for screening" in still_works.text

    # 6. Verify portal.js exposes local-time formatting & 429 banner helpers
    js = client.get("/static/portal.js")
    assert js.status_code == 200
    assert "formatEpochToLocalTime" in js.text
    assert "showQuotaExceededBanner" in js.text
    assert "hydrateAllLocalTimestamps" in js.text


def test_legal_pages_footer_links_and_signup_terms_reference(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_services(monkeypatch, dev_mode=True)

    # 1. Public Terms of Use page renders without authentication
    terms_resp = client.get("/terms-of-use")
    assert terms_resp.status_code == 200
    assert "text/html" in terms_resp.headers["content-type"]
    assert "Terms of Use" in terms_resp.text
    assert (
        "technical demonstration of open-source software to aid in software design and development" in terms_resp.text
    )
    assert "Not for Clinical Use" in terms_resp.text
    assert "https://ds.gosmart.health" in terms_resp.text
    assert "resell" in terms_resp.text
    assert "proxying" in terms_resp.text
    assert "SNOMED CT" in terms_resp.text
    assert "compliance@gosmart.health" in terms_resp.text
    assert 'href="https://www.apache.org/licenses/LICENSE-2.0"' in terms_resp.text

    # 2. Public Privacy Policy page renders without authentication
    privacy_resp = client.get("/privacy-policy")
    assert privacy_resp.status_code == 200
    assert "text/html" in privacy_resp.headers["content-type"]
    assert "Privacy Policy" in privacy_resp.text
    assert "do not submit PHI" in privacy_resp.text
    assert "Information We Collect" in privacy_resp.text
    assert "Security Safeguards" in privacy_resp.text
    assert "compliance@gosmart.health" in privacy_resp.text

    # 3. Global footer includes Documentation, Terms of Use, Privacy Policy, and Apache 2.0 License link
    for path in ("/", "/register", "/login", "/terms-of-use", "/privacy-policy"):
        page = client.get(path, headers={"Accept": "text/html"})
        assert page.status_code == 200, f"Expected 200 OK for {path}"
        assert 'href="/terms-of-use"' in page.text
        assert 'href="/privacy-policy"' in page.text
        assert 'href="https://www.apache.org/licenses/LICENSE-2.0"' in page.text
        assert "Apache 2.0 License" in page.text

    # 4. Signup screen links to Terms of Use & Privacy Policy and enforces acceptance
    reg_page = client.get("/register")
    assert reg_page.status_code == 200
    assert 'href="/terms-of-use"' in reg_page.text
    assert 'href="/privacy-policy"' in reg_page.text
    assert "not for clinical use" in reg_page.text

    reg_csrf = _extract_csrf(reg_page.text)
    no_terms = client.post(
        "/register",
        data={
            "email": "no-terms@example.org",
            "display_name": "No Terms User",
            "password": "StrongPassword123!",
            "password_confirm": "StrongPassword123!",
            "csrf_token": reg_csrf,
        },
    )
    assert no_terms.status_code == 400
    assert "terms of use" in no_terms.text.lower()

    # 5. Stylesheet includes legal page & footer link styling
    css = client.get("/static/style.css")
    assert css.status_code == 200
    assert ".legal-doc" in css.text
    assert ".footer-links" in css.text


def test_chat_uses_wide_container_while_topbar_footer_and_other_pages_stay_standard(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_services(monkeypatch, dev_mode=True)

    # Authenticate a modular test user so /chat and /explore render HTML
    reg_csrf = _extract_csrf(client.get("/register").text)
    reg_ok = client.post(
        "/register",
        data={
            "email": "chat-wide-layout@example.org",
            "display_name": "Chat Wide Layout",
            "password": "StrongPassword123!",
            "password_confirm": "StrongPassword123!",
            "terms_accepted": "on",
            "csrf_token": reg_csrf,
        },
    )
    verify_match = re.search(r"/verify-email\?token=([A-Za-z0-9_\-]+)", reg_ok.text)
    assert verify_match is not None
    client.get(verify_match.group(0))

    # Unauthenticated /login keeps container-narrow
    login_page = client.get("/login")
    assert login_page.status_code == 200
    assert '<main class="container container-narrow">' in login_page.text
    assert "container-wide" not in login_page.text

    login_csrf = _extract_csrf(login_page.text)
    client.post(
        "/login",
        data={
            "email": "chat-wide-layout@example.org",
            "password": "StrongPassword123!",
            "next_url": "/chat",
            "csrf_token": login_csrf,
        },
        follow_redirects=False,
    )

    # 1. /chat uses the wide container class
    chat_page = client.get("/chat")
    assert chat_page.status_code == 200
    assert '<main class="container container-wide">' in chat_page.text

    # 2. /explore and /keys keep the standard container
    explore_page = client.get("/explore")
    assert explore_page.status_code == 200
    assert "container-wide" not in explore_page.text

    keys_page = client.get("/keys")
    assert keys_page.status_code == 200
    assert "container-wide" not in keys_page.text

    # 3. Stylesheet caps .container-wide at 1680px while .topbar-inner & .footer-inner remain at 1040px
    css = client.get("/static/style.css")
    assert css.status_code == 200
    assert re.search(r"\.container-wide\s*\{[^}]*max-width:\s*1680px;", css.text) is not None
    assert re.search(r"\.topbar-inner\s*\{[^}]*max-width:\s*1040px;", css.text) is not None
    assert re.search(r"\.footer-inner\s*\{[^}]*max-width:\s*1040px;", css.text) is not None


def test_explore_ontology_hierarchy_displays_parent_and_child_labels(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_services(monkeypatch, dev_mode=True)

    # Authenticate a modular test user so /explore renders HTML
    reg_csrf = _extract_csrf(client.get("/register").text)
    reg_ok = client.post(
        "/register",
        data={
            "email": "hierarchy-labels@example.org",
            "display_name": "Hierarchy Labels",
            "password": "StrongPassword123!",
            "password_confirm": "StrongPassword123!",
            "terms_accepted": "on",
            "csrf_token": reg_csrf,
        },
    )
    verify_match = re.search(r"/verify-email\?token=([A-Za-z0-9_\-]+)", reg_ok.text)
    assert verify_match is not None
    client.get(verify_match.group(0))
    login_csrf = _extract_csrf(client.get("/login").text)
    client.post(
        "/login",
        data={
            "email": "hierarchy-labels@example.org",
            "password": "StrongPassword123!",
            "next_url": "/explore",
            "csrf_token": login_csrf,
        },
        follow_redirects=False,
    )

    seed_hit = SearchHit(
        id="uuid-snomed-acute-pneumonia",
        entity_type=SearchEntityType.CONCEPT,
        score=1.0,
        match_sources=[MatchSource.EXACT_CODE],
        coding=FHIRCoding(system="http://snomed.info/sct", code="233604007", display="Pneumonia"),
        macro="http://snomed.info/sct|233604007|Pneumonia",
        properties={"vocabulary": "SNOMED", "domain": "Condition", "standard": "S"},
        related=[
            RelatedConceptHit(
                id="uuid-snomed-parent",
                entity_type=SearchEntityType.CONCEPT,
                direction=RelationDirection.FORWARD,
                relation_reason=MatchSource.IS_A_PARENT,
                relationship_id="Is a",
                score=0.88,
                coding=FHIRCoding(
                    system="http://snomed.info/sct",
                    code="19829001",
                    display="Disorder of lung",
                ),
                macro="http://snomed.info/sct|19829001|Disorder of lung",
                properties={"vocabulary": "SNOMED", "domain": "Condition", "standard": "S"},
            ),
            RelatedConceptHit(
                id="uuid-snomed-child",
                entity_type=SearchEntityType.CONCEPT,
                direction=RelationDirection.REVERSE,
                relation_reason=MatchSource.IS_A_CHILD,
                relationship_id="Is a",
                score=0.84,
                coding=FHIRCoding(
                    system="http://snomed.info/sct",
                    code="75570004",
                    display="Viral pneumonia",
                ),
                macro="http://snomed.info/sct|75570004|Viral pneumonia",
                properties={"vocabulary": "SNOMED", "domain": "Condition", "standard": "S"},
            ),
            RelatedConceptHit(
                id="uuid-icd10-j189",
                entity_type=SearchEntityType.CONCEPT,
                direction=RelationDirection.REVERSE,
                relation_reason=MatchSource.MAPPED_FROM,
                relationship_id="Maps to",
                score=0.92,
                coding=FHIRCoding(
                    system="http://hl7.org/fhir/sid/icd-10-cm",
                    code="J18.9",
                    display="Pneumonia, unspecified organism",
                ),
                macro="http://hl7.org/fhir/sid/icd-10-cm|J18.9|Pneumonia, unspecified organism",
                properties={"vocabulary": "ICD10CM", "domain": "Condition"},
            ),
        ],
    )
    seed_url = build_drilldown_url(
        node_id=seed_hit.id,
        entity_type=seed_hit.entity_type,
        vocabulary="SNOMED",
        code="233604007",
    )
    neighborhood = EntityNeighborhood(
        seed=seed_hit,
        drilldown_url=seed_url,
        nodes=[],
        edges=[],
    )
    search_resp = SearchResponse(
        query="233604007",
        nlu=NLUParseResult(raw_query="233604007", normalized_query="233604007", intent=NLUIntent.SEARCH),
        total_hits=1,
        hits=[seed_hit],
        duration_ms=4.2,
    )
    monkeypatch.setattr(
        "gosmart_dictionary_service.web.router.search_service",
        _PortalStubSearchService(neighborhood, search_resp),
    )

    resp = client.get("/explore?id=uuid-snomed-acute-pneumonia&entity_type=Concept&vocab=SNOMED&code=233604007")
    assert resp.status_code == 200
    assert "Ontology Hierarchy (IS_A Parents &amp; Children)" in resp.text

    # Isolate the Ontology Hierarchy card section from Crosswalks
    hierarchy_heading = "Ontology Hierarchy (IS_A Parents &amp; Children)"
    hierarchy_section = resp.text.split(hierarchy_heading, 1)[1].split("</section>", 1)[0]
    assert ">parent<" in hierarchy_section
    assert ">child<" in hierarchy_section
    assert ">forward<" not in hierarchy_section
    assert ">reverse<" not in hierarchy_section
    assert "Disorder of lung" in hierarchy_section
    assert "Viral pneumonia" in hierarchy_section

    # Non-hierarchical crosswalk table continues to show graph direction ("reverse")
    crosswalk_section = resp.text.split("Crosswalks &amp; Lifecycle Mappings", 1)[1].split("</section>", 1)[0]
    assert ">reverse<" in crosswalk_section
    assert "J18.9" in crosswalk_section
