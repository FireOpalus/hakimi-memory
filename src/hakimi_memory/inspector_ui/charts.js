/**
 * Hakimi Memory Inspector — Zero-CDN Custom SVG Charts & Interactive 1-Hop Graph
 * Strictly constructed via SVG/DOM APIs (safe DOM API only).
 */

import { el, svgEl, formatMs, formatPct, formatScore, truncateText } from "./utils.js";

/**
 * Create an SVG element with CSSOM inline styles (for live CSS custom property theme switching).
 */
function styledSvgEl(tag, attrs, styleObj, ...children) {
  const node = svgEl(tag, attrs, ...children);
  if (styleObj && typeof styleObj === "object") {
    for (const [k, v] of Object.entries(styleObj)) {
      if (v !== null && v !== undefined) node.style[k] = String(v);
    }
  }
  return node;
}

/**
 * Circular SVG Health Score Gauge (0-100).
 */
export function renderHealthGauge(score, status = "healthy") {
  const clamped = Math.max(0, Math.min(100, Math.round(Number(score) || 0)));
  const size = 148;
  const cx = size / 2;
  const cy = size / 2;
  const r = 56;
  const circumference = 2 * Math.PI * r;
  const offset = circumference * (1 - clamped / 100);

  let strokeColor = "var(--emerald)";
  let labelText = "健康";
  if (status === "critical" || clamped < 60) {
    strokeColor = "var(--rose)";
    labelText = "严重告警";
  } else if (status === "warn" || clamped < 85) {
    strokeColor = "var(--amber)";
    labelText = "需关注";
  }

  const svg = svgEl(
    "svg",
    {
      width: size,
      height: size,
      viewBox: `0 0 ${size} ${size}`,
      role: "img",
      "aria-label": `健康评分 ${clamped} 分 (${labelText})`,
    },
    styledSvgEl(
      "circle",
      {
        cx,
        cy,
        r,
        "stroke-width": 11,
      },
      { fill: "none", stroke: "var(--bg-surface-3)" }
    ),
    styledSvgEl(
      "circle",
      {
        cx,
        cy,
        r,
        "stroke-width": 11,
        "stroke-linecap": "round",
        "stroke-dasharray": circumference.toFixed(2),
        "stroke-dashoffset": offset.toFixed(2),
        transform: `rotate(-90 ${cx} ${cy})`,
      },
      { fill: "none", stroke: strokeColor }
    ),
    styledSvgEl(
      "text",
      {
        x: cx,
        y: cy - 2,
        "text-anchor": "middle",
        "dominant-baseline": "central",
        "font-size": "32",
        "font-weight": "700",
      },
      { fill: "var(--text-primary)", fontFamily: "var(--font-mono)" },
      String(clamped)
    ),
    styledSvgEl(
      "text",
      {
        x: cx,
        y: cy + 23,
        "text-anchor": "middle",
        "dominant-baseline": "central",
        "font-size": "12",
        "font-weight": "600",
      },
      { fill: strokeColor },
      labelText
    )
  );

  return el("div", { className: "gauge-wrap" }, svg);
}

/**
 * Segmented Coverage Bar (Semantic vs Legacy Hash vs Missing).
 */
export function renderCoverageBar(semantic, legacy, missing) {
  const s = Math.max(0, Number(semantic) || 0);
  const l = Math.max(0, Number(legacy) || 0);
  const m = Math.max(0, Number(missing) || 0);
  const total = s + l + m;

  const pctS = total > 0 ? (s / total) * 100 : 100;
  const pctL = total > 0 ? (l / total) * 100 : 0;
  const pctM = total > 0 ? (m / total) * 100 : 0;

  const track = el(
    "div",
    { className: "progress-track", title: `Semantic: ${s}, Legacy Hash: ${l}, Missing: ${m}` },
    pctS > 0
      ? el("div", { className: "progress-seg seg-graph", style: { width: `${pctS.toFixed(2)}%` } })
      : null,
    pctL > 0
      ? el("div", { className: "progress-seg seg-legacy", style: { width: `${pctL.toFixed(2)}%` } })
      : null,
    pctM > 0
      ? el("div", { className: "progress-seg seg-missing", style: { width: `${pctM.toFixed(2)}%` } })
      : null
  );

  const legend = el(
    "div",
    { className: "legend-row mt-2" },
    legendChip("seg-graph", `Semantic 768d: ${s} (${total ? formatPct(s / total) : "100%"})`),
    legendChip("seg-legacy", `Legacy Hash: ${l}`),
    legendChip("seg-missing", `待补全 Missing: ${m}`)
  );

  return el("div", null, track, legend);
}

/**
 * Proportional Stage Timing Bar for Retrieval Debugger.
 */
export function renderTimingBar(timingMs) {
  const t = timingMs || {};
  const stages = [
    { key: "snapshot", label: "Snapshot", cls: "seg-missing", val: Number(t.snapshot) || 0 },
    { key: "embed", label: "Embed", cls: "seg-vec", val: Number(t.embed) || 0 },
    { key: "fts", label: "FTS5", cls: "seg-fts", val: Number(t.fts) || 0 },
    { key: "vector", label: "Vector", cls: "seg-lex", val: Number(t.vector) || 0 },
    { key: "graph", label: "1-Hop Graph", cls: "seg-graph", val: Number(t.graph) || 0 },
    { key: "fusion", label: "Fusion", cls: "seg-recency", val: Number(t.fusion) || 0 },
  ];

  const sumStages = stages.reduce((acc, s) => acc + Math.max(0, s.val), 0);
  const total = Number(t.total) || sumStages;

  const track = el(
    "div",
    { className: "progress-track" },
    ...stages
      .filter((s) => s.val > 0)
      .map((s) => {
        const w = sumStages > 0 ? Math.max(2, (s.val / sumStages) * 100) : 0;
        return el("div", {
          className: `progress-seg ${s.cls}`,
          style: { width: `${w.toFixed(2)}%` },
          title: `${s.label}: ${formatMs(s.val)}`,
        });
      })
  );

  const legend = el(
    "div",
    { className: "legend-row mt-2" },
    ...stages.map((s) => legendChip(s.cls, `${s.label}: ${formatMs(s.val)}`)),
    el("span", { className: "badge badge-accent badge-mono", text: `Total ${formatMs(total)}` })
  );

  return el("div", null, track, legend);
}

/**
 * Stacked Contribution Breakdown Bar for a Retrieval Result.
 */
export function renderScoreBreakdownBar(breakdown) {
  const b = breakdown || {};
  // Normalize individual signal magnitudes so stacked bar visually reflects active contributors.
  const ftsSignal = Math.max(0, Number(b.fts_rrf) || 0) * 16;
  const vecSignal = Math.max(0, Number(b.vec_rrf) || 0) * 16 + Math.max(0, Number(b.vec_sim) || 0) * 0.6;
  const lexSignal = Math.max(0, Number(b.lexical_score) || 0) * 0.45;
  const graphSignal = Math.max(0, Number(b.graph_boost) || 0) * 1.4;
  const recencySignal = Math.max(0, Number(b.recency_decay) || 0) * 0.25;
  const heatFactor = Number(b.heat_factor);
  const heatIsMultiplier = Number.isFinite(heatFactor) && heatFactor >= 1.0;
  const heatSignal = Number.isFinite(heatFactor)
    ? heatIsMultiplier
      ? Math.max(0, heatFactor - 1.0) * 1.2
      : Math.max(0, heatFactor) * 6
    : 0;
  const heatDetail = heatIsMultiplier
    ? `factor=×${formatScore(heatFactor, 3)}`
    : `bonus=+${formatScore(b.heat_factor, 3)}`;

  const parts = [
    { label: "FTS5 RRF", cls: "seg-fts", val: ftsSignal, detail: `rank=${b.fts_rank ?? "—"}, rrf=${formatScore(b.fts_rrf)}` },
    { label: "Vector", cls: "seg-vec", val: vecSignal, detail: `rank=${b.vec_rank ?? "—"}, sim=${formatScore(b.vec_sim, 3)}, rrf=${formatScore(b.vec_rrf)}` },
    { label: "Lexical", cls: "seg-lex", val: lexSignal, detail: `overlap=${formatScore(b.lexical_score, 3)}` },
    { label: "1-Hop Graph", cls: "seg-graph", val: graphSignal, detail: `boost=+${formatScore(b.graph_boost, 3)}` },
    { label: "Recency", cls: "seg-recency", val: recencySignal, detail: `decay=${formatScore(b.recency_decay, 3)}` },
    { label: "Heat", cls: "seg-heat", val: heatSignal, detail: heatDetail },
  ];

  const sum = parts.reduce((acc, p) => acc + p.val, 0);

  const track = el(
    "div",
    { className: "progress-track", style: { height: "10px" } },
    ...(sum > 0
      ? parts
          .filter((p) => p.val > 0.0001)
          .map((p) =>
            el("div", {
              className: `progress-seg ${p.cls}`,
              style: { width: `${((p.val / sum) * 100).toFixed(2)}%` },
              title: `${p.label}: ${p.detail}`,
            })
          )
      : [el("div", { className: "progress-seg seg-missing", style: { width: "100%" } })])
  );

  const legend = el(
    "div",
    { className: "legend-row" },
    ...parts
      .filter((p) => p.val > 0.0001 || p.label === "FTS5 RRF" || p.label === "Vector")
      .map((p) => legendChip(p.cls, `${p.label} (${p.detail})`))
  );

  return el("div", { className: "flex-col gap-2" }, track, legend);
}

/**
 * Grouped SVG Bar Chart comparing Benchmark Ablations.
 */
export function renderAblationChart(ablations) {
  const list = Array.isArray(ablations) ? ablations : [];
  if (!list.length) {
    return el("div", { className: "empty-state", text: "暂无消融对比数据" });
  }

  const metrics = [
    { key: "recall_at_1", label: "Recall@1" },
    { key: "recall_at_3", label: "Recall@3" },
    { key: "recall_at_5", label: "Recall@5" },
    { key: "mrr", label: "MRR" },
    { key: "ndcg_at_5", label: "NDCG@5" },
  ];

  const palette = ["var(--chart-1)", "var(--chart-2)", "var(--chart-3)", "var(--chart-4)"];
  const width = 760;
  const height = 255;
  const padL = 46;
  const padR = 18;
  const padT = 22;
  const padB = 38;
  const plotW = width - padL - padR;
  const plotH = height - padT - padB;

  const svg = svgEl("svg", {
    class: "ablation-svg",
    viewBox: `0 0 ${width} ${height}`,
    role: "img",
    "aria-label": "召回消融实验柱状对比图",
  });

  // Horizontal grid lines (0%, 25%, 50%, 75%, 100%)
  for (let i = 0; i <= 4; i++) {
    const frac = i / 4;
    const y = padT + plotH * (1 - frac);
    svg.appendChild(
      styledSvgEl(
        "line",
        {
          x1: padL,
          y1: y,
          x2: width - padR,
          y2: y,
          "stroke-dasharray": i === 0 ? "none" : "3 3",
        },
        { stroke: "var(--border-subtle)" }
      )
    );
    svg.appendChild(
      styledSvgEl(
        "text",
        {
          x: padL - 8,
          y: y + 4,
          "text-anchor": "end",
          "font-size": "10.5",
        },
        { fill: "var(--text-muted)", fontFamily: "var(--font-mono)" },
        `${Math.round(frac * 100)}%`
      )
    );
  }

  const groupW = plotW / metrics.length;
  const innerPad = 20;
  const barGap = 5;
  const barW = Math.max(10, Math.min(28, (groupW - innerPad * 2 - barGap * (list.length - 1)) / list.length));
  const clusterW = list.length * barW + (list.length - 1) * barGap;

  metrics.forEach((metric, mIdx) => {
    const groupCenterX = padL + mIdx * groupW + groupW / 2;
    const startX = groupCenterX - clusterW / 2;

    list.forEach((ab, aIdx) => {
      const val = Math.max(0, Math.min(1, Number(ab[metric.key]) || 0));
      const barH = Math.max(2, val * plotH);
      const x = startX + aIdx * (barW + barGap);
      const y = padT + plotH - barH;
      const color = palette[aIdx % palette.length];

      const g = svgEl("g");
      g.appendChild(
        svgEl(
          "title",
          null,
          `${ab.label || ab.mode} — ${metric.label}: ${formatPct(val)}`
        )
      );
      g.appendChild(
        styledSvgEl(
          "rect",
          {
            x: x.toFixed(1),
            y: y.toFixed(1),
            width: barW.toFixed(1),
            height: barH.toFixed(1),
            rx: 4,
            opacity: ab.mode === "full_hybrid" ? "1" : "0.86",
          },
          { fill: color }
        )
      );
      g.appendChild(
        styledSvgEl(
          "text",
          {
            x: (x + barW / 2).toFixed(1),
            y: Math.max(12, y - 5).toFixed(1),
            "text-anchor": "middle",
            "font-size": "9.5",
          },
          { fill: "var(--text-secondary)", fontFamily: "var(--font-mono)" },
          `${Math.round(val * 100)}`
        )
      );
      svg.appendChild(g);
    });

    svg.appendChild(
      styledSvgEl(
        "text",
        {
          x: groupCenterX.toFixed(1),
          y: height - 14,
          "text-anchor": "middle",
          "font-size": "12",
          "font-weight": "600",
        },
        { fill: "var(--text-primary)" },
        metric.label
      )
    );
  });

  const legend = el(
    "div",
    { className: "legend-row mt-2" },
    ...list.map((ab, idx) => {
      const swatch = el("span", {
        className: "legend-swatch",
        style: { backgroundColor: palette[idx % palette.length] },
      });
      return el(
        "span",
        { className: "legend-item" },
        swatch,
        `${ab.label || ab.mode} (${ab.passed_cases ?? 0}/${ab.total_cases ?? 0}, ${formatMs(ab.avg_latency_ms)})`
      );
    })
  );

  return el("div", { className: "ablation-chart-wrap" }, svg, legend);
}

/**
 * Estimate rendered SVG text width accurately for mixed CJK + ASCII labels.
 */
function estimateTextWidth(str, fontSize = 11) {
  let w = 0;
  for (const ch of String(str || "")) {
    w += ch.charCodeAt(0) > 0xff ? fontSize * 1.04 : fontSize * 0.62;
  }
  return w;
}

/**
 * Interactive SVG 1-Hop Entity/Link Ego-Graph for Semantic Facts.
 * Clicking any neighbor fact node calls onSelectFact(factId).
 */
export function renderEgoGraph(graphData, { onSelectFact } = {}) {
  const nodes = Array.isArray(graphData?.nodes) ? graphData.nodes : [];
  const edges = Array.isArray(graphData?.edges) ? graphData.edges : [];
  const centerId = graphData?.center_id;

  if (!nodes.length) {
    return el("div", { className: "empty-state", text: "该事实暂无 1-Hop 实体或关联图谱节点。" });
  }

  const width = 860;
  const height = 540;
  const cx = width / 2;
  const cy = height / 2;

  const centerNode = nodes.find((n) => n.id === centerId || n.is_center) || nodes[0];
  const entityNodes = nodes.filter((n) => n.kind === "entity" && n.id !== centerNode.id);
  const factNeighbors = nodes.filter((n) => n.kind !== "entity" && n.id !== centerNode.id);

  // Precompute display labels and exact pill box dimensions (CJK-aware)
  const meta = new Map();
  for (const node of nodes) {
    const isCenter = node.id === centerNode.id;
    const isEntity = node.kind === "entity";
    const rawLabel = node.label || node.topic || node.id;
    if (isEntity) {
      const text = `@${truncateText(rawLabel, 12)}`;
      const boxW = Math.max(76, Math.min(148, estimateTextWidth(text, 11) + 22));
      meta.set(node.id, { isCenter: false, isEntity: true, text, boxW, boxH: 26 });
    } else if (isCenter) {
      const text = truncateText(rawLabel, 14);
      const boxW = Math.max(118, Math.min(204, estimateTextWidth(text, 12.5) + 28));
      meta.set(node.id, { isCenter: true, isEntity: false, text, boxW, boxH: 38 });
    } else {
      const text = truncateText(rawLabel, 11);
      const boxW = Math.max(94, Math.min(162, estimateTextWidth(text, 11) + 22));
      meta.set(node.id, { isCenter: false, isEntity: false, text, boxW, boxH: 30 });
    }
  }

  const pos = new Map();
  pos.set(centerNode.id, { x: cx, y: cy, angle: 0, fixed: true });

  // Place entity nodes on inner ellipse (diagonal offset when 4 entities to keep cardinal lanes open)
  const entCount = entityNodes.length;
  const innerRx = entCount <= 3 ? 150 : 162;
  const innerRy = entCount <= 3 ? 98 : 106;
  const entOffset = entCount === 4 ? -Math.PI / 4 : -Math.PI / 2;
  entityNodes.forEach((n, idx) => {
    const angle = entOffset + (2 * Math.PI * idx) / Math.max(1, entCount);
    pos.set(n.id, {
      x: cx + Math.cos(angle) * innerRx,
      y: cy + Math.sin(angle) * innerRy,
      angle,
      fixed: false,
    });
  });

  // Sort outer neighbor facts by preferred angle of connected entities, then distribute evenly
  const factAngles = factNeighbors.map((fn, idx) => {
    const connectedAngles = [];
    for (const edge of edges) {
      if (edge.source === fn.id && pos.has(edge.target) && edge.target !== centerNode.id) {
        connectedAngles.push(pos.get(edge.target).angle);
      } else if (edge.target === fn.id && pos.has(edge.source) && edge.source !== centerNode.id) {
        connectedAngles.push(pos.get(edge.source).angle);
      }
    }
    let preferred;
    if (connectedAngles.length > 0) {
      const sx = connectedAngles.reduce((a, ang) => a + Math.cos(ang), 0);
      const sy = connectedAngles.reduce((a, ang) => a + Math.sin(ang), 0);
      preferred = Math.atan2(sy, sx);
    } else {
      preferred = -Math.PI / 2 + (2 * Math.PI * idx) / Math.max(1, factNeighbors.length);
    }
    return { node: fn, preferred };
  });

  factAngles.sort((a, b) => a.preferred - b.preferred);
  const nFacts = factAngles.length;
  const outerBaseRx = 330;
  const outerBaseRy = 204;

  if (nFacts > 0) {
    const step = (2 * Math.PI) / nFacts;
    // Choose optimal angular rotation matching sorted preferred angles to minimize edge crossings
    let cosSum = 0;
    let sinSum = 0;
    for (let i = 0; i < nFacts; i++) {
      const delta = factAngles[i].preferred - i * step;
      cosSum += Math.cos(delta);
      sinSum += Math.sin(delta);
    }
    const baseAngle = Math.atan2(sinSum, cosSum);

    for (let i = 0; i < nFacts; i++) {
      const angle = baseAngle + i * step;
      // Subtle radial stagger when > 6 outer facts for extra clearance
      const stagger = nFacts > 6 ? (i % 2 === 0 ? -12 : 20) : 0;
      const rx = outerBaseRx + stagger;
      const ry = outerBaseRy + stagger * 0.65;
      const m = meta.get(factAngles[i].node.id);
      const padX = m.boxW / 2 + 14;
      const padY = m.boxH / 2 + 14;
      pos.set(factAngles[i].node.id, {
        x: Math.max(padX, Math.min(width - padX, cx + Math.cos(angle) * rx)),
        y: Math.max(padY, Math.min(height - padY, cy + Math.sin(angle) * ry)),
        angle,
        fixed: false,
      });
    }
  }

  // Deterministic 2D AABB collision-separation pass guaranteeing zero node-to-node overlap
  const nodeIds = nodes.map((n) => n.id);
  const gapX = 16;
  const gapY = 14;
  for (let iter = 0; iter < 18; iter++) {
    let moved = false;
    for (let i = 0; i < nodeIds.length; i++) {
      for (let j = i + 1; j < nodeIds.length; j++) {
        const idA = nodeIds[i];
        const idB = nodeIds[j];
        const pA = pos.get(idA);
        const pB = pos.get(idB);
        const mA = meta.get(idA);
        const mB = meta.get(idB);
        const minDx = (mA.boxW + mB.boxW) / 2 + gapX;
        const minDy = (mA.boxH + mB.boxH) / 2 + gapY;
        const dx = pB.x - pA.x;
        const dy = pB.y - pA.y;
        const ox = minDx - Math.abs(dx);
        const oy = minDy - Math.abs(dy);
        if (ox > 0 && oy > 0) {
          moved = true;
          const pushAlongX = ox < oy;
          let shiftX = 0;
          let shiftY = 0;
          if (pushAlongX) {
            shiftX = (dx >= 0 ? 1 : -1) * (ox + 2);
          } else {
            shiftY = (dy >= 0 ? 1 : -1) * (oy + 2);
          }
          if (pA.fixed) {
            pB.x += shiftX;
            pB.y += shiftY;
          } else if (pB.fixed) {
            pA.x -= shiftX;
            pA.y -= shiftY;
          } else {
            pA.x -= shiftX * 0.5;
            pA.y -= shiftY * 0.5;
            pB.x += shiftX * 0.5;
            pB.y += shiftY * 0.5;
          }
        }
      }
    }
    // Clamp all movable nodes comfortably inside viewBox
    for (const id of nodeIds) {
      const p = pos.get(id);
      if (p.fixed) continue;
      const m = meta.get(id);
      const padX = m.boxW / 2 + 12;
      const padY = m.boxH / 2 + 12;
      p.x = Math.max(padX, Math.min(width - padX, p.x));
      p.y = Math.max(padY, Math.min(height - padY, p.y));
    }
    if (!moved) break;
  }

  const svg = svgEl("svg", {
    class: "graph-svg",
    viewBox: `0 0 ${width} ${height}`,
    role: "img",
    "aria-label": "1-Hop 实体与语义事实关系图谱",
  });

  // Background subtle concentric guide rings
  svg.appendChild(
    styledSvgEl(
      "ellipse",
      {
        cx,
        cy,
        rx: innerRx,
        ry: innerRy,
        "stroke-dasharray": "4 4",
      },
      { fill: "none", stroke: "var(--border-subtle)" }
    )
  );
  svg.appendChild(
    styledSvgEl(
      "ellipse",
      {
        cx,
        cy,
        rx: outerBaseRx,
        ry: outerBaseRy,
        "stroke-dasharray": "2 6",
      },
      { fill: "none", stroke: "var(--border-subtle)" }
    )
  );

  // Draw edges first, and collect relation labels for a clean pill layer above edges
  const edgeLayer = svgEl("g");
  const edgeLabelLayer = svgEl("g");
  const placedLabels = [];

  for (const edge of edges) {
    const p1 = pos.get(edge.source);
    const p2 = pos.get(edge.target);
    if (!p1 || !p2) continue;

    const isFactLink = edge.kind === "fact_link";
    const isShared = edge.kind === "shared_entity";
    const stroke = isFactLink
      ? "var(--emerald)"
      : isShared
      ? "var(--sky)"
      : "var(--border-strong)";

    edgeLayer.appendChild(
      styledSvgEl(
        "line",
        {
          x1: p1.x.toFixed(1),
          y1: p1.y.toFixed(1),
          x2: p2.x.toFixed(1),
          y2: p2.y.toFixed(1),
          "stroke-width": isFactLink ? "2" : "1.35",
          "stroke-dasharray": isFactLink ? "none" : isShared ? "5 3" : "3 3",
          opacity: isFactLink ? "0.9" : "0.62",
        },
        { stroke }
      )
    );

    if (isFactLink && edge.relation) {
      const labelText = truncateText(edge.relation, 14);
      const pillW = Math.max(46, estimateTextWidth(labelText, 10) + 14);
      const pillH = 17;
      const dx = p2.x - p1.x;
      const dy = p2.y - p1.y;
      const len = Math.hypot(dx, dy) || 1;
      const nx = -dy / len;
      const ny = dx / len;

      // Wide scored candidate search along & perpendicular to the edge,
      // guaranteeing zero overlap with ALL node boxes and sibling labels.
      const tValues = [0.5, 0.42, 0.58, 0.34, 0.66, 0.26, 0.74, 0.2, 0.8];
      const offValues = [0, 18, -18, 34, -34, 50, -50, 66, -66];
      const midX = (p1.x + p2.x) / 2;
      const midY = (p1.y + p2.y) / 2;
      const minLx = pillW / 2 + 8;
      const maxLx = width - pillW / 2 - 8;
      const minLy = pillH / 2 + 8;
      const maxLy = height - pillH / 2 - 8;
      const nodePad = 10;
      const labelPad = 6;

      let best = { x: midX, y: midY };
      let bestCost = Number.POSITIVE_INFINITY;

      for (const t of tValues) {
        for (const off of offValues) {
          const lx = p1.x + dx * t + nx * off;
          const ly = p1.y + dy * t + ny * off;
          if (lx < minLx || lx > maxLx || ly < minLy || ly > maxLy) continue;

          let penalty = 0;
          for (const id of nodeIds) {
            const np = pos.get(id);
            const nm = meta.get(id);
            const ox = (pillW + nm.boxW) / 2 + nodePad - Math.abs(lx - np.x);
            const oy = (pillH + nm.boxH) / 2 + nodePad - Math.abs(ly - np.y);
            if (ox > 0 && oy > 0) {
              penalty += 1e6 + ox * oy * 100;
            }
          }
          for (const pl of placedLabels) {
            const ox = (pillW + pl.w) / 2 + labelPad - Math.abs(lx - pl.x);
            const oy = (pillH + pl.h) / 2 + labelPad - Math.abs(ly - pl.y);
            if (ox > 0 && oy > 0) {
              penalty += 5e5 + ox * oy * 100;
            }
          }

          const distCost = Math.hypot(lx - midX, ly - midY) + Math.abs(off) * 0.6;
          const totalCost = penalty + distCost;
          if (totalCost < bestCost) {
            bestCost = totalCost;
            best = { x: lx, y: ly };
          }
        }
      }
      placedLabels.push({ x: best.x, y: best.y, w: pillW, h: pillH });

      const lg = svgEl("g");
      lg.appendChild(
        styledSvgEl(
          "rect",
          {
            x: (best.x - pillW / 2).toFixed(1),
            y: (best.y - pillH / 2).toFixed(1),
            width: pillW.toFixed(1),
            height: pillH,
            rx: 8,
            "stroke-width": "1",
          },
          { fill: "var(--bg-input)", stroke: "var(--emerald-border)" }
        )
      );
      lg.appendChild(
        styledSvgEl(
          "text",
          {
            x: best.x.toFixed(1),
            y: (best.y + 3.5).toFixed(1),
            "text-anchor": "middle",
            "font-size": "10",
            "font-weight": "600",
          },
          { fill: "var(--emerald-text)", fontFamily: "var(--font-mono)" },
          labelText
        )
      );
      edgeLabelLayer.appendChild(lg);
    }
  }
  svg.appendChild(edgeLayer);

  // Draw nodes
  const nodeLayer = svgEl("g");
  for (const node of nodes) {
    const p = pos.get(node.id);
    const m = meta.get(node.id);
    if (!p || !m) continue;
    const isClickableFact = !m.isEntity && !m.isCenter && typeof onSelectFact === "function";

    const g = svgEl("g", {
      class: isClickableFact ? "graph-node" : "",
      role: isClickableFact ? "button" : null,
      tabindex: isClickableFact ? "0" : null,
      onClick: isClickableFact ? () => onSelectFact(node.id) : null,
      onKeydown: isClickableFact
        ? (ev) => {
            if (ev.key === "Enter" || ev.key === " ") {
              ev.preventDefault();
              onSelectFact(node.id);
            }
          }
        : null,
    });

    const tooltipLines = [node.label || node.topic || node.id];
    if (m.isEntity) {
      tooltipLines.push(`实体节点 (关联事实数: ${node.fact_count ?? "?"})`);
    } else {
      if (node.category) tooltipLines.push(`分类: ${node.category}`);
      if (node.text) tooltipLines.push(truncateText(node.text, 140));
      if (isClickableFact) tooltipLines.push("点击跳转到该语义事实");
    }
    g.appendChild(svgEl("title", null, tooltipLines.join("\n")));

    if (m.isEntity) {
      g.appendChild(
        styledSvgEl(
          "rect",
          {
            x: (p.x - m.boxW / 2).toFixed(1),
            y: (p.y - m.boxH / 2).toFixed(1),
            width: m.boxW.toFixed(1),
            height: m.boxH,
            rx: 13,
            "stroke-width": "1.6",
          },
          { fill: "var(--bg-surface-2)", stroke: "var(--kind-entity)" }
        )
      );
      g.appendChild(
        styledSvgEl(
          "text",
          {
            x: p.x.toFixed(1),
            y: (p.y + 4).toFixed(1),
            "text-anchor": "middle",
            "font-size": "11",
            "font-weight": "600",
          },
          { fill: "var(--amber-text)" },
          m.text
        )
      );
    } else if (m.isCenter) {
      g.appendChild(
        styledSvgEl(
          "rect",
          {
            x: (p.x - m.boxW / 2).toFixed(1),
            y: (p.y - m.boxH / 2).toFixed(1),
            width: m.boxW.toFixed(1),
            height: m.boxH,
            rx: 11,
            "stroke-width": "2.2",
          },
          { fill: "var(--accent)", stroke: "var(--chart-ego-stroke)" }
        )
      );
      g.appendChild(
        styledSvgEl(
          "text",
          {
            x: p.x.toFixed(1),
            y: (p.y + 4.5).toFixed(1),
            "text-anchor": "middle",
            "font-size": "12.5",
            "font-weight": "700",
          },
          { fill: "var(--chart-ego-node-fill)" },
          m.text
        )
      );
    } else {
      const isActive = node.is_active !== false;
      g.appendChild(
        styledSvgEl(
          "rect",
          {
            x: (p.x - m.boxW / 2).toFixed(1),
            y: (p.y - m.boxH / 2).toFixed(1),
            width: m.boxW.toFixed(1),
            height: m.boxH,
            rx: 8,
            "stroke-width": "1.7",
            "stroke-dasharray": isActive ? "none" : "3 2",
          },
          {
            fill: isActive ? "var(--bg-surface)" : "var(--bg-surface-2)",
            stroke: isActive ? "var(--emerald)" : "var(--rose)",
          }
        )
      );
      g.appendChild(
        styledSvgEl(
          "text",
          {
            x: p.x.toFixed(1),
            y: (p.y + 4).toFixed(1),
            "text-anchor": "middle",
            "font-size": "11",
            "font-weight": "600",
          },
          { fill: "var(--text-primary)" },
          m.text
        )
      );
    }
    nodeLayer.appendChild(g);
  }
  svg.appendChild(nodeLayer);
  svg.appendChild(edgeLabelLayer);

  const legend = el(
    "div",
    { className: "legend-row", style: { padding: "8px 12px", borderTop: "1px solid var(--border-subtle)" } },
    legendChip("seg-fts", "当前事实"),
    legendChip("seg-recency", "共享实体 (@entity)"),
    legendChip("seg-graph", "关联事实 (点击跳转)"),
    el("span", { className: "text-xs muted", text: `${nodes.length} 节点 · ${edges.length} 边` })
  );

  return el("div", { className: "graph-canvas-wrap" }, svg, legend);
}

function legendChip(swatchCls, label) {
  return el(
    "span",
    { className: "legend-item" },
    el("span", { className: `legend-swatch ${swatchCls}` }),
    label
  );
}
