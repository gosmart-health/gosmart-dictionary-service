"""Modular unit tests for the Interactive Ontology Graph Explorer API and /explore?mode=graph UI."""

from __future__ import annotations

import html
import json
import re
from typing import Any, Optional

import pytest
from fastapi.testclient import TestClient

from gosmart_dictionary_service.api.v1.endpoints import explore as explore_api
from gosmart_dictionary_service.model.search import (
    EntityNeighborhood,
    FHIRCoding,
    MatchSource,
    NLUIntent,
    NLUParseResult,
    RelatedConceptHit,
    RelationDirection,
    SearchEntityType,
    SearchHit,
    SearchResponse,
)
from gosmart_dictionary_service.service.search_service import SearchService
from gosmart_dictionary_service.web import router as web_router_mod
from tests.unit.test_auth_api import _patch_services


def _sample_seed_hit() -> SearchHit:
    return SearchHit(
        id="seed-uuid-snomed-233604007",
        entity_type=SearchEntityType.CONCEPT,
        score=1.0,
        match_sources=[MatchSource.EXACT_CODE],
        coding=FHIRCoding(
            system="http://snomed.info/sct",
            code="233604007",
            display="Pneumonia",
        ),
        macro="http://snomed.info/sct|233604007|Pneumonia",
        properties={
            "vocabulary": "SNOMED",
            "domain": "Condition",
            "concept_class": "Clinical Finding",
            "standard": "S",
        },
        related=[
            RelatedConceptHit(
                id="parent-uuid-snomed-20183005",
                entity_type=SearchEntityType.CONCEPT,
                direction=RelationDirection.FORWARD,
                relation_reason=MatchSource.IS_A_PARENT,
                relationship_id="IS_A",
                score=1.0,
                coding=FHIRCoding(
                    system="http://snomed.info/sct",
                    code="20183005",
                    display="Pneumonitis",
                ),
                macro="http://snomed.info/sct|20183005|Pneumonitis",
                properties={"vocabulary": "SNOMED", "domain": "Condition", "standard": "S"},
            ),
            RelatedConceptHit(
                id="map-uuid-icd10-j189",
                entity_type=SearchEntityType.CONCEPT,
                direction=RelationDirection.REVERSE,
                relation_reason=MatchSource.MAPPED_FROM,
                relationship_id="MAPS_TO",
                score=0.95,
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


class _StubGraphSearchService:
    def __init__(self, neighborhood: EntityNeighborhood, search_resp: SearchResponse) -> None:
        self._neighborhood = neighborhood
        self._search_resp = search_resp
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
        return self._search_resp


def _login_test_user(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> str:
    """Register, verify, and log in a test user via the stubbed auth service."""
    _patch_services(monkeypatch, dev_mode=True)
    reg_page = client.get("/register")
    csrf = re.search(r'name="csrf_token"\s+value="([^"]+)"', reg_page.text)
    assert csrf is not None
    reg_resp = client.post(
        "/register",
        data={
            "email": "graph.tester@gosmart.health",
            "display_name": "Graph Tester",
            "password": "StrongPassword123!",
            "password_confirm": "StrongPassword123!",
            "terms_accepted": "on",
            "csrf_token": csrf.group(1),
        },
    )
    assert reg_resp.status_code == 201
    token_match = re.search(r"/verify-email\?token=([^\s\"'<]+)", reg_resp.text)
    assert token_match is not None
    ver_resp = client.get(f"/verify-email?token={token_match.group(1)}")
    assert ver_resp.status_code == 200

    login_page = client.get("/login")
    login_csrf = re.search(r'name="csrf_token"\s+value="([^"]+)"', login_page.text)
    assert login_csrf is not None
    login_resp = client.post(
        "/login",
        data={
            "email": "graph.tester@gosmart.health",
            "password": "StrongPassword123!",
            "csrf_token": login_csrf.group(1),
        },
        follow_redirects=False,
    )
    assert login_resp.status_code == 303
    return "graph.tester@gosmart.health"


def test_build_entity_neighborhood_populates_system_and_deterministic_edge_ids() -> None:
    seed = _sample_seed_hit()
    neighborhood = SearchService._build_entity_neighborhood(seed)

    nodes_by_id = {n.id: n for n in neighborhood.nodes}
    assert nodes_by_id[seed.id].system == "http://snomed.info/sct"
    assert nodes_by_id["parent-uuid-snomed-20183005"].system == "http://snomed.info/sct"
    assert nodes_by_id["map-uuid-icd10-j189"].system == "http://hl7.org/fhir/sid/icd-10-cm"

    edge_ids = [e.id for e in neighborhood.edges]
    assert len(edge_ids) == 2
    assert all(eid for eid in edge_ids)
    assert len(set(edge_ids)) == 2
    assert "seed-uuid-snomed-233604007|IS_A|parent-uuid-snomed-20183005" in edge_ids
    assert "map-uuid-icd10-j189|MAPS_TO|seed-uuid-snomed-233604007" in edge_ids


def test_explore_neighborhood_api_auth_validation_and_payload(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed = _sample_seed_hit()
    neighborhood = SearchService._build_entity_neighborhood(seed)
    search_resp = SearchResponse(
        query="pneumonia",
        nlu=NLUParseResult(raw_query="pneumonia", normalized_query="pneumonia", intent=NLUIntent.SEARCH),
        total_hits=1,
        hits=[seed],
    )
    stub = _StubGraphSearchService(neighborhood, search_resp)

    # Unauthenticated request rejected with 401
    _patch_services(monkeypatch, dev_mode=True)
    monkeypatch.setattr(explore_api, "search_service", stub)
    unauth = client.get("/api/v1/explore/neighborhood?id=seed-uuid-snomed-233604007")
    assert unauth.status_code == 401

    # Authenticate via web session cookie
    _login_test_user(client, monkeypatch)
    monkeypatch.setattr(explore_api, "search_service", stub)

    # Missing id and code -> 400
    bad = client.get("/api/v1/explore/neighborhood")
    assert bad.status_code == 400

    # Unknown node -> 404
    missing = client.get("/api/v1/explore/neighborhood?id=missing-id")
    assert missing.status_code == 404

    # Valid lookup -> 200 with nodes/edges + system & deterministic edge ids
    ok = client.get("/api/v1/explore/neighborhood?id=seed-uuid-snomed-233604007&related_limit=25")
    assert ok.status_code == 200
    body = ok.json()
    assert body["seed"]["id"] == "seed-uuid-snomed-233604007"
    assert len(body["nodes"]) == 3
    assert len(body["edges"]) == 2
    assert all(edge["id"] for edge in body["edges"])
    assert any(node["system"] == "http://hl7.org/fhir/sid/icd-10-cm" for node in body["nodes"])


def test_explore_web_modes_buttons_and_vendored_assets(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed = _sample_seed_hit()
    neighborhood = SearchService._build_entity_neighborhood(seed)
    search_resp = SearchResponse(
        query="pneumonia",
        nlu=NLUParseResult(raw_query="pneumonia", normalized_query="pneumonia", intent=NLUIntent.SEARCH),
        total_hits=1,
        hits=[seed],
    )
    stub = _StubGraphSearchService(neighborhood, search_resp)

    _login_test_user(client, monkeypatch)
    monkeypatch.setattr(web_router_mod, "search_service", stub)

    # 1. Search results include "Explore Graph" link with mode=graph
    search_page = client.get("/explore?q=pneumonia")
    assert search_page.status_code == 200
    assert "Explore Graph" in search_page.text
    assert "mode=graph" in search_page.text

    # 2. Default table mode includes "Explore Graph" toggle button and omits graph scripts
    table_page = client.get("/explore?id=seed-uuid-snomed-233604007")
    assert table_page.status_code == 200
    assert "Explore Graph" in table_page.text
    assert "/static/vendor/cytoscape.min.js" not in table_page.text

    # 3. Graph mode renders wide workspace, mount root, payload with API URL, and vendored scripts
    graph_page = client.get("/explore?id=seed-uuid-snomed-233604007&mode=graph")
    assert graph_page.status_code == 200
    assert "container-wide" in graph_page.text
    assert 'id="graph-explorer-root"' in graph_page.text
    assert "Table View" in graph_page.text
    assert "/static/vendor/cytoscape.min.js" in graph_page.text
    assert "/static/vendor/mithril.min.js" in graph_page.text
    assert "/static/explore_graph.js" in graph_page.text

    payload_match = re.search(r'data-graph-payload="([^"]+)"', graph_page.text)
    assert payload_match is not None
    parsed_payload = json.loads(html.unescape(payload_match.group(1)))
    assert parsed_payload["seed_id"] == "seed-uuid-snomed-233604007"
    assert parsed_payload["neighborhood_api_url"] == "/api/v1/explore/neighborhood"
    assert len(parsed_payload["nodes"]) == 3
    assert len(parsed_payload["edges"]) == 2

    # 4. Vendored JS and explore_graph.js assets are served cleanly
    for asset_path in (
        "/static/vendor/cytoscape.min.js",
        "/static/vendor/mithril.min.js",
        "/static/explore_graph.js",
    ):
        asset_resp = client.get(asset_path)
        assert asset_resp.status_code == 200
        assert len(asset_resp.content) > 1000
