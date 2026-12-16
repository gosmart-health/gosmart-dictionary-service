"""Modular unit tests for the Interactive Ontology Graph Explorer API and /explore?mode=graph UI."""

from __future__ import annotations

import html
import json
import re
import shutil
import subprocess
from pathlib import Path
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

    # 3. Graph mode renders wide workspace, mount root, header DOM hooks, payload with API URL, and vendored scripts
    graph_page = client.get("/explore?id=seed-uuid-snomed-233604007&mode=graph")
    assert graph_page.status_code == 200
    assert "container-wide" in graph_page.text
    assert 'id="graph-explorer-root"' in graph_page.text
    for header_id in (
        "graph-seed-badge",
        "graph-seed-identifier",
        "graph-seed-status",
        "graph-seed-neighborhood",
        "graph-seed-title",
        "graph-table-mode-link",
        "graph-ask-chat-link",
    ):
        assert f'id="{header_id}"' in graph_page.text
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

    # 4. Vendored JS and explore_graph.js assets are served cleanly (including Re-anchor support)
    for asset_path in (
        "/static/vendor/cytoscape.min.js",
        "/static/vendor/mithril.min.js",
        "/static/explore_graph.js",
    ):
        asset_resp = client.get(asset_path)
        assert asset_resp.status_code == 200
        assert len(asset_resp.content) > 1000
    js_text = client.get("/static/explore_graph.js").text
    assert "reanchorNode" in js_text
    assert '"Re-anchor"' in js_text
    assert "pushState" in js_text
    assert "popstate" in js_text


def test_explore_graph_reanchor_clears_path_leaves_unexpanded_and_syncs_chrome() -> None:
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node runtime unavailable")

    js_path = (
        Path(__file__).resolve().parents[2]
        / "src"
        / "gosmart_dictionary_service"
        / "web"
        / "static"
        / "explore_graph.js"
    )
    script = """
const assert = require("assert");
const jsPath = process.argv[1];

const domEls = {};
for (const id of [
  "graph-seed-badge",
  "graph-seed-identifier",
  "graph-seed-status",
  "graph-seed-neighborhood",
  "graph-seed-title",
  "graph-table-mode-link",
  "graph-ask-chat-link"
]) {
  domEls[id] = {
    textContent: "",
    className: "",
    attrs: {},
    setAttribute(k, v) { this.attrs[k] = v; }
  };
}

const pushedHistory = [];
global.document = {
  readyState: "complete",
  title: "ct-image — Ontology Explorer — GoSmart DS",
  getElementById(id) { return domEls[id] || null; }
};
global.window = {
  m: { redraw() {} },
  history: {
    pushState(state, _title, url) { pushedHistory.push({ state, url }); },
    replaceState() {}
  },
  async fetch(url) {
    if (url.includes("id=mod-patient")) {
      return {
        ok: true,
        status: 200,
        async json() {
          return {
            nodes: [
              {
                id: "mod-patient",
                entity_type: "DicomModule",
                code: "patient",
                display: "Patient",
                is_seed: true,
                drilldown_url: "/explore?id=mod-patient&entity_type=DicomModule&code=patient",
                properties: {}
              },
              {
                id: "elem-name",
                entity_type: "DicomElement",
                code: "00100010",
                display: "Patient's Name",
                is_seed: false,
                drilldown_url: "/explore?id=elem-name&entity_type=DicomElement&code=00100010",
                properties: { tag: "(0010,0010)" }
              },
              {
                id: "elem-id",
                entity_type: "DicomElement",
                code: "00100020",
                display: "Patient ID",
                is_seed: false,
                drilldown_url: "/explore?id=elem-id&entity_type=DicomElement&code=00100020",
                properties: { tag: "(0010,0020)" }
              }
            ],
            edges: [
              {
                id: "mod-patient|USES_ELEMENT|elem-name",
                source_id: "mod-patient",
                target_id: "elem-name",
                predicate: "USES_ELEMENT",
                category: "dicom_relation",
                direction: "forward"
              },
              {
                id: "mod-patient|USES_ELEMENT|elem-id",
                source_id: "mod-patient",
                target_id: "elem-id",
                predicate: "USES_ELEMENT",
                category: "dicom_relation",
                direction: "forward"
              }
            ]
          };
        }
      };
    }
    throw new Error("Unexpected fetch: " + url);
  }
};

const { createExplorerStore } = require(jsPath);
const store = createExplorerStore({
  seed_id: "ciod-ct",
  neighborhood_api_url: "/api/v1/explore/neighborhood",
  nodes: [
    {
      id: "ciod-ct",
      entity_type: "DicomCIOD",
      code: "ct-image",
      display: "CT Image",
      is_seed: true,
      drilldown_url: "/explore?id=ciod-ct&entity_type=DicomCIOD&code=ct-image",
      properties: {}
    },
    {
      id: "mod-patient",
      entity_type: "DicomModule",
      code: "patient",
      display: "Patient",
      is_seed: false,
      drilldown_url: "/explore?id=mod-patient&entity_type=DicomModule&code=patient",
      properties: {}
    }
  ],
  edges: [
    {
      id: "ciod-ct|HAS_MODULE|mod-patient",
      source_id: "ciod-ct",
      target_id: "mod-patient",
      predicate: "HAS_MODULE",
      category: "dicom_relation",
      direction: "forward"
    }
  ]
});

// Attach a lightweight Cytoscape mock
let cyNodes = new Map();
let cyEdges = new Map();
let zoomLevel = 2.4;
let centered = false;
function makeEle(item) {
  let pos = item.position || { x: 10, y: 10 };
  const classes = new Set();
  return {
    length: 1,
    id() { return item.data.id; },
    data(k) { return item.data[k]; },
    position(p) { if (p) { pos = p; } return pos; },
    toggleClass(cls, flag) { if (flag) classes.add(cls); else classes.delete(cls); },
    style() {},
    remove() { cyNodes.delete(item.data.id); cyEdges.delete(item.data.id); }
  };
}
store.cy = {
  elements() { return { remove() { cyNodes.clear(); cyEdges.clear(); } }; },
  add(items) {
    for (const item of items) {
      if (item.group === "nodes") cyNodes.set(item.data.id, makeEle(item));
      if (item.group === "edges") cyEdges.set(item.data.id, makeEle(item));
    }
  },
  getElementById(id) { return cyNodes.get(id) || cyEdges.get(id) || { length: 0 }; },
  nodes() { return Array.from(cyNodes.values()); },
  edges() { return Array.from(cyEdges.values()); },
  batch(fn) { fn(); },
  zoom(z) { if (typeof z === "number") zoomLevel = z; return zoomLevel; },
  center() { centered = true; },
  fit() {},
  layout() { return { run() {} }; }
};

// User customizes toolbar settings and expands mod-patient
store.expansionWidth = 5;
store.layoutName = "concentric";
store.activeGroups.crosswalks = false;

(async () => {
  await store.expandNode("mod-patient", 1);
  assert(store.visibleNodeIds["ciod-ct"]);
  assert(store.visibleNodeIds["mod-patient"]);
  assert(store.visibleNodeIds["elem-name"]);

  // Re-anchor to mod-patient
  const ok = await store.reanchorNode("mod-patient");
  assert.strictEqual(ok, true);
  assert.strictEqual(store.seedId, "mod-patient");
  assert.strictEqual(store.nodesById["mod-patient"].is_seed, true);
  assert.strictEqual(store.nodesById["ciod-ct"].is_seed, false);

  // Canvas cleared and left un-expanded (only mod-patient visible)
  assert.deepStrictEqual(Object.keys(store.visibleNodeIds), ["mod-patient"]);
  assert.deepStrictEqual(Array.from(cyNodes.keys()), ["mod-patient"]);
  assert.strictEqual(cyEdges.size, 0);
  assert.deepStrictEqual(store.parentByNodeId, {});
  assert.deepStrictEqual(store.childrenByNodeId, {});
  assert.deepStrictEqual(store.selected, { kind: "node", id: "mod-patient" });
  assert.strictEqual(zoomLevel, 1);
  assert.strictEqual(centered, true);

  // Toolbar preferences preserved
  assert.strictEqual(store.expansionWidth, 5);
  assert.strictEqual(store.layoutName, "concentric");
  assert.strictEqual(store.activeGroups.crosswalks, false);

  // Header chrome, title, and browser history synced
  assert.strictEqual(domEls["graph-seed-badge"].textContent, "DICOM Module");
  assert.strictEqual(domEls["graph-seed-identifier"].textContent, "patient");
  assert.strictEqual(domEls["graph-seed-title"].textContent, "Patient");
  assert.strictEqual(domEls["graph-seed-neighborhood"].textContent, "Seed Neighborhood: 3 nodes · 2 edges");
  assert.strictEqual(
    domEls["graph-table-mode-link"].attrs.href,
    "/explore?id=mod-patient&entity_type=DicomModule&code=patient"
  );
  assert(domEls["graph-ask-chat-link"].attrs.href.startsWith("/chat?q="));
  assert.strictEqual(global.document.title, "patient — Ontology Explorer — GoSmart DS");
  assert.strictEqual(pushedHistory.length, 1);
  assert.strictEqual(pushedHistory[0].state.seedId, "mod-patient");
  assert.strictEqual(pushedHistory[0].url, "/explore?id=mod-patient&entity_type=DicomModule&code=patient&mode=graph");

  // Re-anchoring to already-active seed is a no-op
  const noop = await store.reanchorNode("mod-patient");
  assert.strictEqual(noop, false);

  // Back navigation (skipHistoryPush) re-anchors without adding duplicate history entry
  const backOk = await store.reanchorNode("ciod-ct", { skipHistoryPush: true });
  assert.strictEqual(backOk, true);
  assert.strictEqual(store.seedId, "ciod-ct");
  assert.deepStrictEqual(Object.keys(store.visibleNodeIds), ["ciod-ct"]);
  assert.strictEqual(pushedHistory.length, 1);
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    proc = subprocess.run([node_bin, "-e", script, str(js_path)], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"Node reanchor test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
