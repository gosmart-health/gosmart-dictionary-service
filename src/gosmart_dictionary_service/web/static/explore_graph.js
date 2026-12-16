/* Interactive Ontology & Dictionary Graph Explorer (Mithril.js + Cytoscape.js). */
(function () {
  "use strict";

  var m = typeof window !== "undefined" ? window.m : null;
  var cytoscape = typeof window !== "undefined" ? window.cytoscape : null;

  var CATEGORY_GROUPS = {
    hierarchy: {
      label: "Hierarchy",
      matches: { is_a_parent: true, is_a_child: true }
    },
    crosswalks: {
      label: "Crosswalks",
      matches: { maps_to: true, mapped_from: true, replaced_by: true, replaces: true }
    },
    attributes: {
      label: "Attributes",
      matches: {
        has_attribute: true,
        used_as_attribute_by: true,
        shared_attribute: true,
        sibling: true
      }
    },
    dicom: {
      label: "DICOM",
      matches: { dicom_relation: true }
    }
  };

  var CATEGORY_ORDER = ["hierarchy", "crosswalks", "attributes", "dicom"];
  var EXPANSION_WIDTH_OPTIONS = [1, 2, 3, 5, 10, 20, 35, 50];

  var NODE_PALETTE = {
    SNOMED: { bg: "#2563eb", border: "#1d4ed8", label: "SNOMED" },
    LOINC: { bg: "#0891b2", border: "#0e7490", label: "LOINC" },
    ICD10CM: { bg: "#7c3aed", border: "#6d28d9", label: "ICD10CM" },
    ICD10: { bg: "#7c3aed", border: "#6d28d9", label: "ICD10" },
    RxNorm: { bg: "#059669", border: "#047857", label: "RxNorm" },
    Concept: { bg: "#0f62fe", border: "#0043ce", label: "Clinical Concept" },
    DicomCIOD: { bg: "#d97706", border: "#b45309", label: "DICOM CIOD" },
    DicomSOPClass: { bg: "#ea580c", border: "#c2410c", label: "DICOM SOP Class" },
    DicomModule: { bg: "#0d9488", border: "#0f766e", label: "DICOM Module" },
    DicomMacro: { bg: "#4f46e5", border: "#4338ca", label: "DICOM Macro" },
    DicomElement: { bg: "#db2777", border: "#be185d", label: "DICOM Element" },
    DicomConfidentialityProfile: { bg: "#dc2626", border: "#b91c1c", label: "PS3.15 Profile" }
  };

  function getCategoryGroup(category) {
    var key = String(category || "").toLowerCase();
    for (var i = 0; i < CATEGORY_ORDER.length; i++) {
      var groupKey = CATEGORY_ORDER[i];
      if (CATEGORY_GROUPS[groupKey].matches[key]) {
        return groupKey;
      }
    }
    return "attributes";
  }

  function getNodeStyleSpec(node) {
    if (!node) return NODE_PALETTE.Concept;
    if (node.entity_type === "Concept" && node.vocabulary && NODE_PALETTE[node.vocabulary]) {
      return NODE_PALETTE[node.vocabulary];
    }
    if (NODE_PALETTE[node.entity_type]) {
      return NODE_PALETTE[node.entity_type];
    }
    return NODE_PALETTE.Concept;
  }

  function getNodeIdentifier(node) {
    if (!node) return "";
    if (node.entity_type === "Concept" && node.vocabulary) {
      return node.vocabulary + ":" + node.code;
    }
    if (node.entity_type === "DicomElement" && node.properties && node.properties.tag) {
      return String(node.properties.tag);
    }
    return node.code || node.id || "";
  }

  function getNodeBadge(node) {
    if (!node) return "";
    if (node.vocabulary) return node.vocabulary;
    return String(node.entity_type || "").replace(/^Dicom/, "DICOM ");
  }

  function truncateLabel(text, maxLen) {
    var str = String(text || "").trim();
    if (str.length <= maxLen) return str;
    return str.slice(0, maxLen - 1) + "\u2026";
  }

  function formatCanvasNodeLabel(node) {
    var idText = getNodeIdentifier(node);
    var disp = truncateLabel(node.display || idText, 28);
    if (disp && idText && disp !== idText) {
      return disp + "\n(" + truncateLabel(idText, 22) + ")";
    }
    return disp || idText;
  }

  function edgeKey(edge) {
    if (edge && edge.id) return String(edge.id);
    return String(edge.source_id) + "|" + String(edge.predicate) + "|" + String(edge.target_id);
  }

  function readThemeTokens() {
    var styles = window.getComputedStyle(document.documentElement);
    function cssVar(name, fallback) {
      var val = styles.getPropertyValue(name);
      return val && val.trim() ? val.trim() : fallback;
    }
    return {
      text: cssVar("--text", "#162231"),
      textMuted: cssVar("--text-muted", "#526377"),
      surface: cssVar("--surface", "#ffffff"),
      border: cssVar("--border", "#d8e1eb"),
      primary: cssVar("--primary", "#0f62fe"),
      accent: cssVar("--accent", "#0e7490"),
      danger: cssVar("--danger-text", "#991b1b")
    };
  }

  function buildCytoscapeStylesheet(tokens) {
    return [
      {
        selector: "node",
        style: {
          "background-color": "data(bgColor)",
          "border-color": "data(borderColor)",
          "border-width": 2,
          color: tokens.text,
          "font-family": "-apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif",
          "font-size": 11,
          "font-weight": 600,
          label: "data(label)",
          "text-valign": "bottom",
          "text-halign": "center",
          "text-margin-y": 6,
          "text-wrap": "wrap",
          "text-max-width": "135px",
          "text-background-color": tokens.surface,
          "text-background-opacity": 0.86,
          "text-background-padding": "2px",
          "text-background-shape": "roundrectangle",
          width: 34,
          height: 34,
          "overlay-padding": 5
        }
      },
      {
        selector: "node[entity_type = 'DicomCIOD'], node[entity_type = 'DicomSOPClass']",
        style: { shape: "round-rectangle", width: 42, height: 32 }
      },
      {
        selector: "node[entity_type = 'DicomModule'], node[entity_type = 'DicomMacro']",
        style: { shape: "hexagon", width: 38, height: 38 }
      },
      {
        selector: "node[entity_type = 'DicomElement']",
        style: { shape: "diamond", width: 36, height: 36 }
      },
      {
        selector: "node[entity_type = 'DicomConfidentialityProfile']",
        style: { shape: "octagon", width: 36, height: 36 }
      },
      {
        selector: "node.is-seed",
        style: {
          width: 44,
          height: 44,
          "border-width": 4,
          "border-color": tokens.primary,
          "font-size": 12,
          "font-weight": 700
        }
      },
      {
        selector: "node.has-children",
        style: {
          "border-style": "double",
          "border-width": 5
        }
      },
      {
        selector: "node.is-retired",
        style: {
          opacity: 0.72,
          "border-style": "dashed"
        }
      },
      {
        selector: "node.is-loading",
        style: {
          "border-style": "dotted",
          "border-width": 4,
          "border-color": tokens.accent
        }
      },
      {
        selector: "node.is-selected",
        style: {
          "border-color": tokens.accent,
          "border-width": 5,
          "z-index": 20
        }
      },
      {
        selector: "edge",
        style: {
          width: 1.8,
          "line-color": tokens.border,
          "target-arrow-color": tokens.textMuted,
          "target-arrow-shape": "triangle",
          "arrow-scale": 0.9,
          "curve-style": "bezier",
          "control-point-step-size": 36,
          label: "data(predicate)",
          color: tokens.textMuted,
          "font-size": 9,
          "font-family": "ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace",
          "text-rotation": "autorotate",
          "text-margin-y": -8,
          "text-background-color": tokens.surface,
          "text-background-opacity": 0.85,
          "text-background-padding": "2px",
          "text-background-shape": "roundrectangle"
        }
      },
      {
        selector: "edge[group = 'hierarchy']",
        style: { "line-color": "#3b82f6", "target-arrow-color": "#3b82f6" }
      },
      {
        selector: "edge[group = 'crosswalks']",
        style: { "line-color": "#8b5cf6", "target-arrow-color": "#8b5cf6", "line-style": "dashed" }
      },
      {
        selector: "edge[group = 'dicom']",
        style: { "line-color": "#d97706", "target-arrow-color": "#d97706" }
      },
      {
        selector: "edge.is-selected",
        style: {
          width: 3.2,
          "line-color": tokens.accent,
          "target-arrow-color": tokens.accent,
          color: tokens.text,
          "font-weight": 700,
          "z-index": 20
        }
      }
    ];
  }

  function createExplorerStore(initialPayload) {
    var store = {
      seedId: initialPayload.seed_id,
      apiUrl: initialPayload.neighborhood_api_url || "/api/v1/explore/neighborhood",
      nodesById: {},
      edgesById: {},
      // Maps nodeId -> { fetched: true, neighborIds: [...], edgeIds: [...] }
      neighborhoodCache: {},
      // Currently visible on canvas
      visibleNodeIds: {},
      // Traversal tree: childId -> parentId (null for seed)
      parentByNodeId: {},
      // parentId -> { childId: true }
      childrenByNodeId: {},

      // UI controls
      expansionWidth: 1,
      collapseChainOnReclick: true,
      layoutName: "cose",
      activeGroups: {
        hierarchy: true,
        crosswalks: true,
        attributes: true,
        dicom: true
      },
      selected: null, // { kind: 'node'|'edge', id: string }
      inspectorFilter: "",
      loadingNodeId: null,
      reanchoringNodeId: null,
      statusMessage: "",
      errorMessage: "",
      cy: null
    };

    function ingestNeighborhood(seedNodeId, nodesList, edgesList) {
      var listNodes = Array.isArray(nodesList) ? nodesList : [];
      var listEdges = Array.isArray(edgesList) ? edgesList : [];

      listNodes.forEach(function (n) {
        var existing = store.nodesById[n.id];
        if (!existing) {
          store.nodesById[n.id] = Object.assign({}, n, {
            is_seed: Boolean(n.id === store.seedId)
          });
        } else {
          // Keep is_seed strictly aligned with the active store.seedId, merging richer properties if available
          store.nodesById[n.id] = Object.assign({}, existing, n, {
            is_seed: Boolean(n.id === store.seedId),
            properties: Object.assign({}, existing.properties || {}, n.properties || {})
          });
        }
      });

      var neighborOrder = [];
      var seenNeighbor = {};
      var cachedEdgeIds = [];

      listEdges.forEach(function (e) {
        var id = edgeKey(e);
        var normalized = Object.assign({}, e, {
          id: id,
          group: getCategoryGroup(e.category)
        });
        store.edgesById[id] = normalized;
        cachedEdgeIds.push(id);

        var otherId = e.source_id === seedNodeId ? e.target_id : e.source_id;
        if (otherId && otherId !== seedNodeId && !seenNeighbor[otherId]) {
          seenNeighbor[otherId] = true;
          neighborOrder.push(otherId);
        }
      });

      store.neighborhoodCache[seedNodeId] = {
        fetched: true,
        neighborIds: neighborOrder,
        edgeIds: cachedEdgeIds
      };
    }

    function getDescendantIds(nodeId) {
      var result = [];
      var visited = {};
      var queue = Object.keys(store.childrenByNodeId[nodeId] || {});
      while (queue.length > 0) {
        var cur = queue.shift();
        if (visited[cur] || cur === store.seedId) continue;
        visited[cur] = true;
        result.push(cur);
        var kids = Object.keys(store.childrenByNodeId[cur] || {});
        for (var i = 0; i < kids.length; i++) {
          if (!visited[kids[i]]) queue.push(kids[i]);
        }
      }
      return result;
    }

    function registerChild(parentId, childId) {
      if (!parentId || !childId || parentId === childId || childId === store.seedId) return;
      if (store.parentByNodeId[childId]) return;
      store.parentByNodeId[childId] = parentId;
      if (!store.childrenByNodeId[parentId]) {
        store.childrenByNodeId[parentId] = {};
      }
      store.childrenByNodeId[parentId][childId] = true;
    }

    function unlinkFromParent(nodeId) {
      var parentId = store.parentByNodeId[nodeId];
      if (parentId && store.childrenByNodeId[parentId]) {
        delete store.childrenByNodeId[parentId][nodeId];
      }
      delete store.parentByNodeId[nodeId];
      delete store.childrenByNodeId[nodeId];
    }

    function buildCyNodeData(node) {
      var spec = getNodeStyleSpec(node);
      return {
        id: node.id,
        label: formatCanvasNodeLabel(node),
        entity_type: node.entity_type,
        vocabulary: node.vocabulary || "",
        bgColor: spec.bg,
        borderColor: spec.border
      };
    }

    function buildCyEdgeData(edge) {
      return {
        id: edge.id,
        source: edge.source_id,
        target: edge.target_id,
        predicate: edge.predicate || edge.category || "",
        group: edge.group || getCategoryGroup(edge.category)
      };
    }

    function computeChildPosition(parentId, index, total) {
      if (!store.cy) return { x: 0, y: 0 };
      var parentEle = store.cy.getElementById(parentId);
      var basePos = parentEle && parentEle.length > 0 ? parentEle.position() : { x: 0, y: 0 };
      var radius = 155 + Math.min(total, 12) * 8;
      var angleOffset = (Object.keys(store.childrenByNodeId[parentId] || {}).length * 0.7) % (Math.PI * 2);
      var angle = angleOffset + (Math.PI * 2 * index) / Math.max(total, 1);
      return {
        x: basePos.x + Math.cos(angle) * radius,
        y: basePos.y + Math.sin(angle) * radius
      };
    }

    function syncVisualClasses() {
      if (!store.cy) return;
      store.cy.batch(function () {
        store.cy.nodes().forEach(function (cyNode) {
          var id = cyNode.id();
          var meta = store.nodesById[id];
          cyNode.toggleClass("is-seed", id === store.seedId);
          cyNode.toggleClass("has-children", getDescendantIds(id).length > 0);
          cyNode.toggleClass("is-retired", Boolean(meta && meta.properties && (meta.properties.retired || meta.properties.deprecated)));
          cyNode.toggleClass("is-loading", store.loadingNodeId === id);
          cyNode.toggleClass("is-selected", Boolean(store.selected && store.selected.kind === "node" && store.selected.id === id));
        });
        store.cy.edges().forEach(function (cyEdge) {
          var id = cyEdge.id();
          var edge = store.edgesById[id];
          var group = edge ? edge.group : cyEdge.data("group");
          var visible = Boolean(store.activeGroups[group]);
          cyEdge.style("display", visible ? "element" : "none");
          cyEdge.toggleClass("is-selected", Boolean(store.selected && store.selected.kind === "edge" && store.selected.id === id));
        });
      });
    }

    function syncVisibleEdgesOnCanvas() {
      if (!store.cy) return;
      var toAdd = [];
      Object.keys(store.edgesById).forEach(function (eid) {
        var edge = store.edgesById[eid];
        if (store.visibleNodeIds[edge.source_id] && store.visibleNodeIds[edge.target_id]) {
          if (store.cy.getElementById(eid).length === 0) {
            toAdd.push({ group: "edges", data: buildCyEdgeData(edge) });
          }
        }
      });
      if (toAdd.length > 0) {
        store.cy.add(toAdd);
      }
      syncVisualClasses();
    }

    function addNodesFromParent(parentId, nodeIdsToAdd) {
      var newlyAdded = [];
      nodeIdsToAdd.forEach(function (nid) {
        if (!nid || store.visibleNodeIds[nid] || !store.nodesById[nid]) return;
        store.visibleNodeIds[nid] = true;
        registerChild(parentId, nid);
        newlyAdded.push(nid);
      });

      if (newlyAdded.length > 0 && store.cy) {
        var elements = [];
        newlyAdded.forEach(function (nid, idx) {
          elements.push({
            group: "nodes",
            data: buildCyNodeData(store.nodesById[nid]),
            position: computeChildPosition(parentId, idx, newlyAdded.length)
          });
        });
        store.cy.add(elements);
        syncVisibleEdgesOnCanvas();
        // Gently fit only if newly added nodes are outside viewport
        if (Object.keys(store.visibleNodeIds).length <= 4) {
          store.cy.fit(undefined, 60);
        }
      } else {
        syncVisibleEdgesOnCanvas();
      }
      return newlyAdded;
    }

    function collapseChain(parentId) {
      var descendants = getDescendantIds(parentId);
      if (descendants.length === 0) return 0;

      descendants.forEach(function (did) {
        delete store.visibleNodeIds[did];
        unlinkFromParent(did);
        if (store.selected && store.selected.kind === "node" && store.selected.id === did) {
          store.selected = { kind: "node", id: parentId };
        }
      });
      // Clear any orphaned edge selection
      if (store.selected && store.selected.kind === "edge") {
        var selEdge = store.edgesById[store.selected.id];
        if (!selEdge || !store.visibleNodeIds[selEdge.source_id] || !store.visibleNodeIds[selEdge.target_id]) {
          store.selected = { kind: "node", id: parentId };
        }
      }

      if (store.cy) {
        store.cy.batch(function () {
          descendants.forEach(function (did) {
            var ele = store.cy.getElementById(did);
            if (ele && ele.length > 0) ele.remove();
          });
        });
        syncVisualClasses();
      }

      var parentNode = store.nodesById[parentId];
      store.statusMessage =
        "Collapsed " +
        descendants.length +
        " descendant node" +
        (descendants.length === 1 ? "" : "s") +
        " under " +
        getNodeIdentifier(parentNode) +
        ".";
      store.errorMessage = "";
      m.redraw();
      return descendants.length;
    }

    function removeNodeAndChain(nodeId) {
      if (!nodeId || nodeId === store.seedId) return;
      var descendants = getDescendantIds(nodeId);
      var allToRemove = [nodeId].concat(descendants);
      var fallbackParent = store.parentByNodeId[nodeId] || store.seedId;

      allToRemove.forEach(function (id) {
        delete store.visibleNodeIds[id];
        unlinkFromParent(id);
      });

      if (store.cy) {
        store.cy.batch(function () {
          allToRemove.forEach(function (id) {
            var ele = store.cy.getElementById(id);
            if (ele && ele.length > 0) ele.remove();
          });
        });
      }

      store.selected = { kind: "node", id: fallbackParent };
      store.statusMessage =
        "Removed " + allToRemove.length + " node" + (allToRemove.length === 1 ? "" : "s") + " from canvas.";
      syncVisualClasses();
      m.redraw();
    }

    function fetchNeighborhoodIfNeeded(nodeId) {
      if (store.neighborhoodCache[nodeId] && store.neighborhoodCache[nodeId].fetched) {
        return Promise.resolve(store.neighborhoodCache[nodeId]);
      }
      var node = store.nodesById[nodeId];
      var params = new URLSearchParams();
      params.set("id", nodeId);
      if (node && node.entity_type) params.set("entity_type", node.entity_type);
      params.set("related_limit", "50");

      store.loadingNodeId = nodeId;
      store.errorMessage = "";
      syncVisualClasses();
      m.redraw();

      return window
        .fetch(store.apiUrl + "?" + params.toString(), {
          method: "GET",
          headers: { Accept: "application/json" },
          credentials: "same-origin"
        })
        .then(function (resp) {
          return resp.json().then(function (data) {
            if (!resp.ok) {
              throw new Error((data && data.detail) || "Failed to load neighbors (HTTP " + resp.status + ")");
            }
            return data;
          });
        })
        .then(function (data) {
          ingestNeighborhood(nodeId, data.nodes || [], data.edges || []);
          return store.neighborhoodCache[nodeId];
        })
        .catch(function (err) {
          store.errorMessage = String(err && err.message ? err.message : err);
          return null;
        })
        .finally(function () {
          store.loadingNodeId = null;
          syncVisualClasses();
          m.redraw();
        });
    }

    function expandNode(nodeId, countOverride) {
      var width = typeof countOverride === "number" ? countOverride : store.expansionWidth;
      return fetchNeighborhoodIfNeeded(nodeId).then(function (cacheEntry) {
        if (!cacheEntry) return;
        var candidates = cacheEntry.neighborIds.filter(function (nid) {
          if (store.visibleNodeIds[nid]) return false;
          // Respect active category filters if at least one edge between nodeId and nid matches activeGroups
          return cacheEntry.edgeIds.some(function (eid) {
            var e = store.edgesById[eid];
            if (!e) return false;
            var connects =
              (e.source_id === nodeId && e.target_id === nid) || (e.source_id === nid && e.target_id === nodeId);
            return connects && Boolean(store.activeGroups[e.group]);
          });
        });

        if (candidates.length === 0) {
          if (store.collapseChainOnReclick && getDescendantIds(nodeId).length > 0) {
            collapseChain(nodeId);
            return;
          }
          store.statusMessage =
            "All matching neighbors for " + getNodeIdentifier(store.nodesById[nodeId]) + " are already on the canvas.";
          m.redraw();
          return;
        }

        var slice = candidates.slice(0, width);
        var added = addNodesFromParent(nodeId, slice);
        var remaining = candidates.length - added.length;
        store.statusMessage =
          "Added " +
          added.length +
          " neighbor" +
          (added.length === 1 ? "" : "s") +
          " for " +
          getNodeIdentifier(store.nodesById[nodeId]) +
          (remaining > 0 ? " (" + remaining + " more available in Inspector)." : ".");
        store.errorMessage = "";
        m.redraw();
      });
    }

    function addSingleNeighbor(parentId, neighborId) {
      if (!neighborId || !store.nodesById[neighborId]) return;
      if (store.visibleNodeIds[neighborId]) {
        selectNode(neighborId, true);
        return;
      }
      addNodesFromParent(parentId, [neighborId]);
      store.statusMessage = "Added " + getNodeIdentifier(store.nodesById[neighborId]) + " to canvas.";
      store.errorMessage = "";
      m.redraw();
    }

    function selectNode(nodeId, centerCanvas) {
      if (!nodeId || !store.nodesById[nodeId]) return;
      store.selected = { kind: "node", id: nodeId };
      store.inspectorFilter = "";
      syncVisualClasses();
      if (centerCanvas && store.cy) {
        var ele = store.cy.getElementById(nodeId);
        if (ele && ele.length > 0) {
          store.cy.animate({ center: { eles: ele } }, { duration: 220 });
        }
      }
      // Lazily fetch neighborhood metadata for Inspector neighbor picker without mutating canvas
      fetchNeighborhoodIfNeeded(nodeId);
      m.redraw();
    }

    function selectEdge(edgeId) {
      if (!edgeId || !store.edgesById[edgeId]) return;
      store.selected = { kind: "edge", id: edgeId };
      syncVisualClasses();
      m.redraw();
    }

    function handleNodeSingleClick(nodeId) {
      var isAlreadySelected = Boolean(store.selected && store.selected.kind === "node" && store.selected.id === nodeId);
      if (isAlreadySelected && store.collapseChainOnReclick && getDescendantIds(nodeId).length > 0) {
        collapseChain(nodeId);
        return;
      }
      selectNode(nodeId, false);
    }

    function runLayout(name) {
      if (!store.cy) return;
      var layoutKey = name || store.layoutName || "cose";
      store.layoutName = layoutKey;
      var opts;
      if (layoutKey === "concentric") {
        opts = {
          name: "concentric",
          animate: true,
          animationDuration: 320,
          padding: 45,
          minNodeSpacing: 65,
          concentric: function (node) {
            return node.id() === store.seedId ? 10 : 1;
          },
          levelWidth: function () {
            return 2;
          }
        };
      } else if (layoutKey === "breadthfirst") {
        opts = {
          name: "breadthfirst",
          directed: true,
          animate: true,
          animationDuration: 320,
          padding: 45,
          spacingFactor: 1.45,
          roots: [store.seedId]
        };
      } else {
        opts = {
          name: "cose",
          animate: true,
          animationDuration: 350,
          padding: 50,
          idealEdgeLength: 135,
          nodeRepulsion: 6500,
          fit: true
        };
      }
      store.cy.layout(opts).run();
      m.redraw();
    }

    function buildGraphModeUrl(node) {
      var baseUrl = (node && node.drilldown_url) || "/explore?id=" + encodeURIComponent(node ? node.id : "");
      if (/[?&]mode=graph(?:&|$)/.test(baseUrl)) return baseUrl;
      var sep = baseUrl.indexOf("?") === -1 ? "?" : "&";
      return baseUrl + sep + "mode=graph";
    }

    function syncGraphPageChrome(node, cacheEntry) {
      if (typeof document === "undefined" || !node) return;
      var identifier = getNodeIdentifier(node);
      var displayName = node.display || identifier;
      var props = node.properties || {};
      var retired = Boolean(props.retired || props.deprecated);
      var nbNodeCount = 1 + (cacheEntry && Array.isArray(cacheEntry.neighborIds) ? cacheEntry.neighborIds.length : 0);
      var nbEdgeCount = cacheEntry && Array.isArray(cacheEntry.edgeIds) ? cacheEntry.edgeIds.length : 0;

      var badgeEl = document.getElementById("graph-seed-badge");
      if (badgeEl) badgeEl.textContent = getNodeBadge(node);

      var idEl = document.getElementById("graph-seed-identifier");
      if (idEl) idEl.textContent = identifier;

      var statusEl = document.getElementById("graph-seed-status");
      if (statusEl) {
        statusEl.textContent = retired ? "Deprecated / Retired" : "Active";
        statusEl.className = retired ? "pill pill-revoked" : "pill pill-active";
      }

      var nbEl = document.getElementById("graph-seed-neighborhood");
      if (nbEl) {
        nbEl.textContent =
          "Seed Neighborhood: " +
          nbNodeCount +
          " node" +
          (nbNodeCount === 1 ? "" : "s") +
          " \u00B7 " +
          nbEdgeCount +
          " edge" +
          (nbEdgeCount === 1 ? "" : "s");
      }

      var titleEl = document.getElementById("graph-seed-title");
      if (titleEl) titleEl.textContent = displayName;

      var tableLink = document.getElementById("graph-table-mode-link");
      if (tableLink && node.drilldown_url) {
        tableLink.setAttribute("href", node.drilldown_url);
      }

      var askLink = document.getElementById("graph-ask-chat-link");
      if (askLink) {
        var askPrompt = "Explain " + identifier + " (" + displayName + ") and its related ontology concepts";
        askLink.setAttribute("href", "/chat?q=" + encodeURIComponent(askPrompt));
      }

      if (typeof document.title === "string") {
        var suffixIdx = document.title.indexOf(" \u2014 Ontology Explorer");
        var suffix = suffixIdx !== -1 ? document.title.slice(suffixIdx) : " \u2014 Ontology Explorer";
        document.title = identifier + suffix;
      }
    }

    function centerSingleSeedOnCanvas() {
      if (!store.cy) return;
      var seedEle = store.cy.getElementById(store.seedId);
      if (seedEle && seedEle.length > 0) {
        seedEle.position({ x: 0, y: 0 });
      }
      store.cy.zoom(1);
      store.cy.center();
    }

    function reanchorNode(nodeId, options) {
      var opts = options || {};
      if (!nodeId || !store.nodesById[nodeId]) return Promise.resolve(false);
      if (nodeId === store.seedId && !opts.force) return Promise.resolve(false);

      store.reanchoringNodeId = nodeId;
      store.errorMessage = "";
      if (m && typeof m.redraw === "function") m.redraw();

      return fetchNeighborhoodIfNeeded(nodeId)
        .then(function (cacheEntry) {
          if (!cacheEntry) return false;

          store.seedId = nodeId;
          Object.keys(store.nodesById).forEach(function (id) {
            store.nodesById[id].is_seed = id === nodeId;
          });

          // Clear prior traversal path and leave the new anchor un-expanded (0 neighbors on canvas)
          store.visibleNodeIds = {};
          store.parentByNodeId = {};
          store.childrenByNodeId = {};
          store.visibleNodeIds[nodeId] = true;
          store.selected = { kind: "node", id: nodeId };
          store.inspectorFilter = "";

          var anchorNode = store.nodesById[nodeId];
          if (store.cy) {
            store.cy.elements().remove();
            store.cy.add([{ group: "nodes", data: buildCyNodeData(anchorNode), position: { x: 0, y: 0 } }]);
            syncVisualClasses();
            centerSingleSeedOnCanvas();
          }

          syncGraphPageChrome(anchorNode, cacheEntry);

          if (!opts.skipHistoryPush && typeof window !== "undefined" && window.history && window.history.pushState) {
            try {
              window.history.pushState({ seedId: nodeId }, "", buildGraphModeUrl(anchorNode));
            } catch (_histErr) {
              // Ignore restricted history API contexts
            }
          }

          var availCount = cacheEntry.neighborIds ? cacheEntry.neighborIds.length : 0;
          store.statusMessage =
            "Re-anchored to " +
            getNodeIdentifier(anchorNode) +
            (availCount > 0
              ? " (" + availCount + " connected neighbor" + (availCount === 1 ? "" : "s") + " ready to expand)."
              : ".");
          store.errorMessage = "";
          return true;
        })
        .finally(function () {
          store.reanchoringNodeId = null;
          syncVisualClasses();
          if (m && typeof m.redraw === "function") m.redraw();
        });
    }

    function resetToSeed() {
      store.visibleNodeIds = {};
      store.parentByNodeId = {};
      store.childrenByNodeId = {};
      store.visibleNodeIds[store.seedId] = true;

      var seedCache = store.neighborhoodCache[store.seedId];
      var matchingNeighbors = seedCache
        ? seedCache.neighborIds.filter(function (nid) {
            return seedCache.edgeIds.some(function (eid) {
              var e = store.edgesById[eid];
              if (!e) return false;
              var connects =
                (e.source_id === store.seedId && e.target_id === nid) ||
                (e.source_id === nid && e.target_id === store.seedId);
              return connects && Boolean(store.activeGroups[e.group]);
            });
          })
        : [];
      var initialNeighbors = matchingNeighbors.slice(0, store.expansionWidth);
      initialNeighbors.forEach(function (nid) {
        store.visibleNodeIds[nid] = true;
        registerChild(store.seedId, nid);
      });

      if (store.cy) {
        store.cy.elements().remove();
        var elements = [];
        Object.keys(store.visibleNodeIds).forEach(function (nid) {
          elements.push({ group: "nodes", data: buildCyNodeData(store.nodesById[nid]) });
        });
        Object.keys(store.edgesById).forEach(function (eid) {
          var edge = store.edgesById[eid];
          if (store.visibleNodeIds[edge.source_id] && store.visibleNodeIds[edge.target_id]) {
            elements.push({ group: "edges", data: buildCyEdgeData(edge) });
          }
        });
        store.cy.add(elements);
        store.selected = { kind: "node", id: store.seedId };
        syncVisualClasses();
        if (Object.keys(store.visibleNodeIds).length <= 1) {
          centerSingleSeedOnCanvas();
        } else {
          runLayout(store.layoutName);
        }
      } else {
        store.selected = { kind: "node", id: store.seedId };
      }
      store.statusMessage =
        "Reset canvas to seed " +
        getNodeIdentifier(store.nodesById[store.seedId]) +
        " (width=" +
        store.expansionWidth +
        ").";
      store.errorMessage = "";
      if (m && typeof m.redraw === "function") m.redraw();
    }

    function getNeighborsForInspector(nodeId) {
      var cache = store.neighborhoodCache[nodeId];
      if (!cache) return [];
      var rows = [];
      var seenPair = {};
      cache.edgeIds.forEach(function (eid) {
        var edge = store.edgesById[eid];
        if (!edge) return;
        var otherId = edge.source_id === nodeId ? edge.target_id : edge.source_id;
        if (!otherId || otherId === nodeId || !store.nodesById[otherId]) return;
        var pairKey = otherId + "|" + edge.predicate;
        if (seenPair[pairKey]) return;
        seenPair[pairKey] = true;
        rows.push({
          node: store.nodesById[otherId],
          edge: edge,
          inGraph: Boolean(store.visibleNodeIds[otherId])
        });
      });
      return rows;
    }

    // Seed initial state
    ingestNeighborhood(initialPayload.seed_id, initialPayload.nodes || [], initialPayload.edges || []);
    store.visibleNodeIds[store.seedId] = true;
    var seedCacheInit = store.neighborhoodCache[store.seedId];
    if (seedCacheInit && seedCacheInit.neighborIds.length > 0) {
      seedCacheInit.neighborIds.slice(0, store.expansionWidth).forEach(function (nid) {
        store.visibleNodeIds[nid] = true;
        registerChild(store.seedId, nid);
      });
    }
    store.selected = { kind: "node", id: store.seedId };

    store.getDescendantIds = getDescendantIds;
    store.syncVisualClasses = syncVisualClasses;
    store.expandNode = expandNode;
    store.collapseChain = collapseChain;
    store.removeNodeAndChain = removeNodeAndChain;
    store.addSingleNeighbor = addSingleNeighbor;
    store.selectNode = selectNode;
    store.selectEdge = selectEdge;
    store.handleNodeSingleClick = handleNodeSingleClick;
    store.runLayout = runLayout;
    store.reanchorNode = reanchorNode;
    store.resetToSeed = resetToSeed;
    store.getNeighborsForInspector = getNeighborsForInspector;
    store.buildCyNodeData = buildCyNodeData;
    store.buildCyEdgeData = buildCyEdgeData;
    store.buildGraphModeUrl = buildGraphModeUrl;

    return store;
  }

  function copyText(text, btnEl) {
    if (!text || !navigator.clipboard) return;
    navigator.clipboard.writeText(text).then(function () {
      if (!btnEl) return;
      var orig = btnEl.textContent;
      btnEl.textContent = "Copied!";
      window.setTimeout(function () {
        btnEl.textContent = orig;
      }, 1400);
    });
  }

  // Cytoscape Canvas Mithril Component
  function createCanvasComponent(store) {
    var themeObserver = null;
    var mediaQuery = null;
    var mediaListener = null;
    var popstateListener = null;

    function refreshTheme() {
      if (!store.cy) return;
      store.cy.style(buildCytoscapeStylesheet(readThemeTokens()));
      store.syncVisualClasses();
    }

    return {
      oncreate: function (vnode) {
        var elements = [];
        Object.keys(store.visibleNodeIds).forEach(function (nid) {
          elements.push({ group: "nodes", data: store.buildCyNodeData(store.nodesById[nid]) });
        });
        Object.keys(store.edgesById).forEach(function (eid) {
          var edge = store.edgesById[eid];
          if (store.visibleNodeIds[edge.source_id] && store.visibleNodeIds[edge.target_id]) {
            elements.push({ group: "edges", data: store.buildCyEdgeData(edge) });
          }
        });

        var cy = cytoscape({
          container: vnode.dom,
          elements: elements,
          style: buildCytoscapeStylesheet(readThemeTokens()),
          minZoom: 0.2,
          maxZoom: 3.0,
          wheelSensitivity: 0.25
        });

        store.cy = cy;
        store.syncVisualClasses();
        store.runLayout(store.layoutName);

        var lastTapNodeId = null;
        var lastTapTs = 0;

        cy.on("tap", "node", function (evt) {
          var nid = evt.target.id();
          var now = Date.now();
          if (lastTapNodeId === nid && now - lastTapTs < 340) {
            lastTapNodeId = null;
            lastTapTs = 0;
            store.expandNode(nid);
          } else {
            lastTapNodeId = nid;
            lastTapTs = now;
            store.handleNodeSingleClick(nid);
          }
        });

        cy.on("tap", "edge", function (evt) {
          lastTapNodeId = null;
          store.selectEdge(evt.target.id());
        });

        cy.on("tap", function (evt) {
          if (evt.target === cy) {
            lastTapNodeId = null;
            store.selected = null;
            store.syncVisualClasses();
            m.redraw();
          }
        });

        if (typeof window.MutationObserver === "function") {
          themeObserver = new window.MutationObserver(refreshTheme);
          themeObserver.observe(document.documentElement, {
            attributes: true,
            attributeFilter: ["data-theme"]
          });
        }
        if (window.matchMedia) {
          mediaQuery = window.matchMedia("(prefers-color-scheme: dark)");
          mediaListener = refreshTheme;
          if (mediaQuery.addEventListener) {
            mediaQuery.addEventListener("change", mediaListener);
          }
        }
        if (window.history && window.history.replaceState) {
          try {
            window.history.replaceState({ seedId: store.seedId }, "", window.location.href);
          } catch (_replaceErr) {
            // Ignore restricted history API contexts
          }
        }
        popstateListener = function (evt) {
          var targetSeedId = evt && evt.state && evt.state.seedId;
          if (!targetSeedId || targetSeedId === store.seedId) return;
          if (store.nodesById[targetSeedId]) {
            store.reanchorNode(targetSeedId, { skipHistoryPush: true });
          } else {
            window.location.reload();
          }
        };
        window.addEventListener("popstate", popstateListener);
      },
      onremove: function () {
        if (themeObserver) {
          themeObserver.disconnect();
          themeObserver = null;
        }
        if (mediaQuery && mediaListener && mediaQuery.removeEventListener) {
          mediaQuery.removeEventListener("change", mediaListener);
        }
        if (popstateListener) {
          window.removeEventListener("popstate", popstateListener);
          popstateListener = null;
        }
        if (store.cy) {
          store.cy.destroy();
          store.cy = null;
        }
      },
      view: function () {
        return m("div.graph-cy-canvas", {
          role: "application",
          "aria-label": "Interactive Ontology Graph Canvas"
        });
      }
    };
  }

  function renderToolbar(store) {
    var visibleNodesCount = Object.keys(store.visibleNodeIds).length;
    var visibleEdgesCount = store.cy ? store.cy.edges(":visible").length : 0;

    return m("div.graph-toolbar", [
      m("div.graph-toolbar-group", [
        m("label.graph-control-label", [
          "Expand width ",
          m(
            "select.graph-select",
            {
              value: store.expansionWidth,
              title: "Number of neighbors added when expanding a node",
              onchange: function (e) {
                var val = parseInt(e.target.value, 10);
                if (Number.isFinite(val) && val >= 1) {
                  store.expansionWidth = val;
                }
              }
            },
            EXPANSION_WIDTH_OPTIONS.map(function (n) {
              return m("option", { value: n }, n === 1 ? "1 (single)" : String(n));
            })
          )
        ]),
        m(
          "label.graph-checkbox-label",
          {
            title:
              "When enabled, clicking an already-selected parent node again collapses its entire descendant chain"
          },
          [
            m("input", {
              type: "checkbox",
              checked: store.collapseChainOnReclick,
              onchange: function (e) {
                store.collapseChainOnReclick = Boolean(e.target.checked);
              }
            }),
            " Collapse chain on re-click"
          ]
        )
      ]),
      m("div.graph-toolbar-group", [
        m("label.graph-control-label", [
          "Layout ",
          m(
            "select.graph-select",
            {
              value: store.layoutName,
              onchange: function (e) {
                store.runLayout(e.target.value);
              }
            },
            [
              m("option", { value: "cose" }, "Force (CoSE)"),
              m("option", { value: "concentric" }, "Concentric"),
              m("option", { value: "breadthfirst" }, "Hierarchy")
            ]
          )
        ]),
        m(
          "button.btn.btn-secondary.btn-xs",
          {
            type: "button",
            title: "Fit graph to canvas",
            onclick: function () {
              if (store.cy) store.cy.fit(undefined, 45);
            }
          },
          "Fit"
        ),
        m(
          "button.btn.btn-secondary.btn-xs",
          {
            type: "button",
            title: "Zoom in",
            onclick: function () {
              if (store.cy) {
                store.cy.zoom({
                  level: store.cy.zoom() * 1.2,
                  renderedPosition: { x: store.cy.width() / 2, y: store.cy.height() / 2 }
                });
              }
            }
          },
          "+"
        ),
        m(
          "button.btn.btn-secondary.btn-xs",
          {
            type: "button",
            title: "Zoom out",
            onclick: function () {
              if (store.cy) {
                store.cy.zoom({
                  level: store.cy.zoom() / 1.2,
                  renderedPosition: { x: store.cy.width() / 2, y: store.cy.height() / 2 }
                });
              }
            }
          },
          "\u2212"
        ),
        m(
          "button.btn.btn-secondary.btn-xs",
          {
            type: "button",
            title: "Reset canvas back to current anchor seed",
            onclick: function () {
              store.resetToSeed();
            }
          },
          "Reset"
        )
      ]),
      m("div.graph-toolbar-group.graph-filter-group", [
        CATEGORY_ORDER.map(function (gKey) {
          var active = Boolean(store.activeGroups[gKey]);
          return m(
            "button.graph-filter-pill",
            {
              type: "button",
              className: active ? "is-active" : "",
              onclick: function () {
                store.activeGroups[gKey] = !store.activeGroups[gKey];
                store.syncVisualClasses();
              }
            },
            CATEGORY_GROUPS[gKey].label
          );
        }),
        m("span.graph-count-pill.mono", visibleNodesCount + "N \u00B7 " + visibleEdgesCount + "E")
      ])
    ]);
  }

  function renderNodeInspector(store, node) {
    var props = node.properties || {};
    var identifier = getNodeIdentifier(node);
    var descendants = store.getDescendantIds(node.id);
    var isLoading = store.loadingNodeId === node.id;
    var neighbors = store.getNeighborsForInspector(node.id);
    var filterLower = (store.inspectorFilter || "").trim().toLowerCase();
    var filteredNeighbors = neighbors.filter(function (item) {
      if (!store.activeGroups[item.edge.group]) return false;
      if (!filterLower) return true;
      var hay = (
        getNodeIdentifier(item.node) +
        " " +
        (item.node.display || "") +
        " " +
        (item.edge.predicate || "") +
        " " +
        getNodeBadge(item.node)
      ).toLowerCase();
      return hay.indexOf(filterLower) !== -1;
    });

    var shownNeighborsCount = neighbors.filter(function (item) {
      return item.inGraph;
    }).length;

    var kvPairs = [
      ["Entity Type", node.entity_type],
      ["Canonical Code", node.code],
      ["CodeSystem URI", node.system || "\u2014"]
    ];
    if (node.vocabulary) kvPairs.push(["Vocabulary", node.vocabulary]);
    if (props.domain) kvPairs.push(["Domain", props.domain]);
    if (props.concept_class) kvPairs.push(["Concept Class", props.concept_class]);
    if (props.standard) kvPairs.push(["Standard", props.standard]);
    if (props.athena_concept_id !== undefined && props.athena_concept_id !== null) {
      kvPairs.push(["Athena ID", String(props.athena_concept_id)]);
    }
    if (props.tag) kvPairs.push(["DICOM Tag", props.tag]);
    if (props.keyword) kvPairs.push(["Keyword", props.keyword]);
    if (props.vr) kvPairs.push(["VR", props.vr]);
    if (props.vm) kvPairs.push(["VM", props.vm]);
    if (props.ciod_name) kvPairs.push(["CIOD", props.ciod_name]);
    if (props.modality) kvPairs.push(["Modality", props.modality]);
    if (props.basic_profile) kvPairs.push(["PS3.15 Profile", props.basic_profile]);

    var codingJson = JSON.stringify(
      {
        system: node.system || undefined,
        code: node.code,
        display: node.display
      },
      null,
      2
    );

    var askPrompt = "Explain " + identifier + " (" + (node.display || "") + ") and its related ontology concepts";
    var askChatUrl = "/chat?q=" + encodeURIComponent(askPrompt);

    return m("div.inspector-body", [
      m("div.inspector-header-badges", [
        m("span.pill.pill-schema", getNodeBadge(node)),
        m("span.mono.inspector-id", identifier),
        node.id === store.seedId ? m("span.pill.pill-info", "Seed") : null,
        props.retired || props.deprecated ? m("span.pill.pill-revoked", "Retired") : m("span.pill.pill-active", "Active")
      ]),
      m("h3.inspector-title", node.display || identifier),
      m("div.muted.mono.inspector-uuid", "UUIDv5: " + node.id),

      m("div.inspector-actions", [
        m(
          "button.btn.btn-primary.btn-xs",
          {
            type: "button",
            disabled: isLoading || store.reanchoringNodeId !== null,
            onclick: function () {
              store.expandNode(node.id);
            }
          },
          isLoading ? "Loading\u2026" : "Expand (+" + store.expansionWidth + ")"
        ),
        node.id !== store.seedId
          ? m(
              "button.btn.btn-secondary.btn-xs",
              {
                type: "button",
                disabled: store.loadingNodeId !== null || store.reanchoringNodeId !== null,
                title: "Make this node the new starting seed and clear the previous path",
                onclick: function () {
                  store.reanchorNode(node.id);
                }
              },
              store.reanchoringNodeId === node.id ? "Re-anchoring\u2026" : "Re-anchor"
            )
          : null,
        descendants.length > 0
          ? m(
              "button.btn.btn-secondary.btn-xs",
              {
                type: "button",
                title: "Hide all descendant nodes traversed from this node",
                onclick: function () {
                  store.collapseChain(node.id);
                }
              },
              "Collapse Chain (" + descendants.length + ")"
            )
          : null,
        node.id !== store.seedId
          ? m(
              "button.btn.btn-secondary.btn-xs",
              {
                type: "button",
                title: "Remove this node and its descendants from the canvas",
                onclick: function () {
                  store.removeNodeAndChain(node.id);
                }
              },
              "Remove"
            )
          : null,
        m("a.btn.btn-secondary.btn-xs", { href: node.drilldown_url }, "Table View"),
        m("a.btn.btn-secondary.btn-xs", { href: askChatUrl }, "Ask AI Chat")
      ]),

      // Connected Neighbors selective picker
      m("div.inspector-section", [
        m("div.inspector-section-head", [
          m("strong", "Connected Neighbors"),
          m(
            "span.muted.mono",
            isLoading
              ? "fetching\u2026"
              : shownNeighborsCount + " / " + neighbors.length + " on canvas"
          )
        ]),
        neighbors.length > 3
          ? m("input.inspector-filter-input", {
              type: "search",
              placeholder: "Filter neighbors by predicate, code, or name\u2026",
              value: store.inspectorFilter,
              oninput: function (e) {
                store.inspectorFilter = e.target.value;
              }
            })
          : null,
        filteredNeighbors.length === 0
          ? m(
              "p.muted.inspector-empty-note",
              isLoading
                ? "Loading 1-hop & 2-hop neighborhood from Neo4j\u2026"
                : "No matching neighbors for active category filters."
            )
          : m(
              "div.inspector-neighbor-list",
              filteredNeighbors.map(function (item) {
                var n = item.node;
                var e = item.edge;
                var dirArrow = e.source_id === node.id ? "\u2192" : "\u2190";
                return m("div.inspector-neighbor-row", { key: n.id + "|" + e.predicate }, [
                  m("div.inspector-neighbor-info", [
                    m("div.inspector-neighbor-rel", [
                      m("span.mono.inspector-rel-pred", dirArrow + " " + (e.predicate || e.category)),
                      m("span.pill.pill-schema.inspector-mini-pill", getNodeBadge(n))
                    ]),
                    m("div.inspector-neighbor-name", [
                      m("strong", n.display || getNodeIdentifier(n)),
                      m("span.muted.mono", " " + getNodeIdentifier(n))
                    ])
                  ]),
                  m("div.inspector-neighbor-btn", [
                    item.inGraph
                      ? m(
                          "button.btn.btn-secondary.btn-xs",
                          {
                            type: "button",
                            title: "Focus this node on canvas",
                            onclick: function () {
                              store.selectNode(n.id, true);
                            }
                          },
                          "Focus"
                        )
                      : m(
                          "button.btn.btn-primary.btn-xs",
                          {
                            type: "button",
                            title: "Add this single neighbor to the canvas",
                            onclick: function () {
                              store.addSingleNeighbor(node.id, n.id);
                            }
                          },
                          "+ Add"
                        )
                  ])
                ]);
              })
            )
      ]),

      // Properties table
      m("div.inspector-section", [
        m("div.inspector-section-head", [m("strong", "Properties")]),
        m(
          "dl.inspector-kv-list",
          kvPairs.map(function (pair) {
            return m("div.inspector-kv-row", [
              m("dt", pair[0]),
              m("dd.mono", pair[1])
            ]);
          })
        )
      ]),

      props.definition || props.description
        ? m("div.inspector-section", [
            m("div.inspector-section-head", [m("strong", "Description / Definition")]),
            m("p.inspector-prose", props.definition || props.description)
          ])
        : null,

      Array.isArray(props.synonyms) && props.synonyms.length > 0
        ? m("div.inspector-section", [
            m("div.inspector-section-head", [m("strong", "Synonyms")]),
            m("p.muted.inspector-prose", props.synonyms.join(" \u00B7 "))
          ])
        : null,

      node.macro
        ? m("div.inspector-section", [
            m("div.inspector-section-head", [
              m("strong", "Coding Macro"),
              m(
                "button.btn.btn-secondary.btn-xs",
                {
                  type: "button",
                  onclick: function (e) {
                    copyText(node.macro, e.currentTarget);
                  }
                },
                "Copy"
              )
            ]),
            m("code.inspector-macro-code", node.macro)
          ])
        : null,

      m("details.inspector-fhir-details", [
        m("summary.muted", "FHIR Coding JSON"),
        m("pre.code-block.inspector-json-pre", codingJson)
      ])
    ]);
  }

  function renderEdgeInspector(store, edge) {
    var srcNode = store.nodesById[edge.source_id];
    var dstNode = store.nodesById[edge.target_id];
    var props = edge.properties || {};
    var propKeys = Object.keys(props);

    return m("div.inspector-body", [
      m("div.inspector-header-badges", [
        m("span.pill.pill-info", "Relationship"),
        m("span.pill.pill-schema", CATEGORY_GROUPS[edge.group] ? CATEGORY_GROUPS[edge.group].label : edge.group)
      ]),
      m("h3.inspector-title.mono", edge.predicate || edge.category),

      m("div.inspector-section", [
        m("div.inspector-section-head", [m("strong", "Connected Nodes")]),
        m("div.inspector-edge-endpoint", [
          m("span.muted", "Source: "),
          srcNode
            ? m(
                "button.inspector-link-btn",
                {
                  type: "button",
                  onclick: function () {
                    store.selectNode(srcNode.id, true);
                  }
                },
                (srcNode.display || getNodeIdentifier(srcNode)) + " (" + getNodeIdentifier(srcNode) + ")"
              )
            : m("span.mono", edge.source_id)
        ]),
        m("div.inspector-edge-endpoint", [
          m("span.muted", "Target: "),
          dstNode
            ? m(
                "button.inspector-link-btn",
                {
                  type: "button",
                  onclick: function () {
                    store.selectNode(dstNode.id, true);
                  }
                },
                (dstNode.display || getNodeIdentifier(dstNode)) + " (" + getNodeIdentifier(dstNode) + ")"
              )
            : m("span.mono", edge.target_id)
        ])
      ]),

      m("div.inspector-section", [
        m("div.inspector-section-head", [m("strong", "Relationship Metadata")]),
        m("dl.inspector-kv-list", [
          m("div.inspector-kv-row", [m("dt", "Predicate"), m("dd.mono", edge.predicate || "\u2014")]),
          m("div.inspector-kv-row", [m("dt", "Category"), m("dd.mono", edge.category || "\u2014")]),
          m("div.inspector-kv-row", [m("dt", "Direction"), m("dd.mono", edge.direction || "\u2014")])
        ].concat(
          propKeys.map(function (k) {
            var v = props[k];
            var formatted = Array.isArray(v) ? v.join(", ") : String(v);
            return m("div.inspector-kv-row", [m("dt", k), m("dd.mono", formatted)]);
          })
        ))
      ])
    ]);
  }

  function renderLegendInspector() {
    var legendKeys = [
      "SNOMED",
      "LOINC",
      "ICD10CM",
      "RxNorm",
      "DicomCIOD",
      "DicomSOPClass",
      "DicomModule",
      "DicomMacro",
      "DicomElement",
      "DicomConfidentialityProfile"
    ];
    return m("div.inspector-body", [
      m("h3.inspector-title", "Graph Inspector"),
      m("p.muted.inspector-prose", "Click any node or relationship edge on the canvas to inspect its properties and traverse neighbors."),
      m("div.inspector-section", [
        m("div.inspector-section-head", [m("strong", "Interactions")]),
        m("ul.inspector-hints", [
          m("li", [m("strong", "Single-click node: "), "Inspect metadata & pick individual neighbors to add."]),
          m("li", [m("strong", "Double-click node: "), "Expand next N neighbor(s) based on Expand Width."]),
          m("li", [m("strong", "Re-anchor button: "), "Make the selected node the new starting seed and clear the previous path."]),
          m("li", [m("strong", "Re-click parent node: "), "Collapses its descendant chain when 'Collapse chain on re-click' is checked."]),
          m("li", [m("strong", "Single-click edge: "), "Inspect relationship predicate & DICOM/clinical attributes."]),
          m("li", [m("strong", "Drag / Scroll: "), "Pan canvas, reposition nodes, or zoom in/out."])
        ])
      ]),
      m("div.inspector-section", [
        m("div.inspector-section-head", [m("strong", "Node Legend")]),
        m(
          "div.inspector-legend-grid",
          legendKeys.map(function (k) {
            var spec = NODE_PALETTE[k];
            return m("div.inspector-legend-item", [
              m("span.inspector-legend-dot", { style: { background: spec.bg, borderColor: spec.border } }),
              m("span", spec.label)
            ]);
          })
        )
      ])
    ]);
  }

  function createGraphExplorerApp(initialPayload) {
    var store = createExplorerStore(initialPayload);
    var CanvasComponent = createCanvasComponent(store);

    return {
      view: function () {
        var inspectorContent;
        if (store.selected && store.selected.kind === "node" && store.nodesById[store.selected.id]) {
          inspectorContent = renderNodeInspector(store, store.nodesById[store.selected.id]);
        } else if (store.selected && store.selected.kind === "edge" && store.edgesById[store.selected.id]) {
          inspectorContent = renderEdgeInspector(store, store.edgesById[store.selected.id]);
        } else {
          inspectorContent = renderLegendInspector();
        }

        return m("div.graph-explorer-shell", [
          renderToolbar(store),
          store.errorMessage
            ? m("div.alert.alert-error.graph-status-banner", { role: "alert" }, store.errorMessage)
            : store.statusMessage
              ? m("div.graph-status-toast", { role: "status" }, store.statusMessage)
              : null,
          m("div.graph-workspace", [
            m("div.graph-canvas-pane", [m(CanvasComponent)]),
            m("aside.graph-inspector-pane", { "aria-label": "Entity & Relationship Inspector" }, inspectorContent)
          ])
        ]);
      }
    };
  }

  function boot() {
    var mountEl = document.getElementById("graph-explorer-root");
    var dataEl = document.getElementById("entity-graph-data");
    if (!mountEl || !dataEl) return;

    if (!m || !cytoscape) {
      mountEl.innerHTML =
        '<div class="alert alert-error">Graph visualization assets (Cytoscape.js / Mithril.js) failed to load. Please reload the page or switch to Table View.</div>';
      return;
    }

    var rawPayload = dataEl.getAttribute("data-graph-payload");
    if (!rawPayload) return;

    var payload;
    try {
      payload = JSON.parse(rawPayload);
    } catch (err) {
      mountEl.innerHTML =
        '<div class="alert alert-error">Unable to parse graph neighborhood payload: ' + String(err) + "</div>";
      return;
    }

    m.mount(mountEl, createGraphExplorerApp(payload));
  }

  if (typeof module !== "undefined" && module.exports) {
    module.exports = { createExplorerStore: createExplorerStore };
  }

  if (typeof document !== "undefined") {
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", boot);
    } else {
      boot();
    }
  }
})();
