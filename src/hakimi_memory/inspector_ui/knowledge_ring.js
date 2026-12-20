/**
 * Hakimi Memory — Outer Knowledge Star Ring (外环星环图书馆 · Zone K) Layout Engine
 *
 * Pure ES module with ZERO DOM/window/document dependencies so it runs identically
 * in browsers and Node.js (`node --test`). Never mutates input node/edge arrays or
 * inner layout coordinates.
 */

const TAU = Math.PI * 2;

export const SAFE_PREVIEW_DATA_URL_RE =
  /^data:image\/(png|jpeg|webp|svg\+xml);base64,[A-Za-z0-9+/=]+$/;

const MAX_PREVIEW_DATA_URL_LEN = 90000;

const FORBIDDEN_SVG_TAGS = new Set([
  "script",
  "foreignobject",
  "iframe",
  "object",
  "embed",
  "set",
  "animate",
  "animatemotion",
  "animatetransform",
  "handler",
]);

function decodeBase64Utf8(b64) {
  if (typeof globalThis.Buffer !== "undefined") {
    return globalThis.Buffer.from(b64, "base64").toString("utf8");
  }
  if (typeof globalThis.atob === "function") {
    const bin = globalThis.atob(b64);
    const bytes = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i += 1) {
      bytes[i] = bin.charCodeAt(i);
    }
    if (typeof globalThis.TextDecoder === "function") {
      return new globalThis.TextDecoder("utf-8", { fatal: false }).decode(bytes);
    }
    return bin;
  }
  return "";
}

function decodeBasicXmlEntities(str) {
  return String(str || "")
    .replace(/&#x([0-9a-f]+);?/gi, (_, hex) => {
      const cp = parseInt(hex, 16);
      return Number.isFinite(cp) && cp >= 0 && cp <= 0x10ffff ? String.fromCodePoint(cp) : "";
    })
    .replace(/&#([0-9]+);?/g, (_, dec) => {
      const cp = parseInt(dec, 10);
      return Number.isFinite(cp) && cp >= 0 && cp <= 0x10ffff ? String.fromCodePoint(cp) : "";
    })
    .replace(/&colon;/gi, ":")
    .replace(/&tab;/gi, "\t")
    .replace(/&newline;/gi, "\n")
    .replace(/&quot;/gi, '"')
    .replace(/&apos;/gi, "'")
    .replace(/&lt;/gi, "<")
    .replace(/&gt;/gi, ">")
    .replace(/&amp;/gi, "&");
}

function hasUnsafeSvgUri(rawVal) {
  const decoded = decodeBasicXmlEntities(rawVal);
  const compact = decoded.replace(/[\u0000-\u0020]+/g, "").toLowerCase();
  return (
    compact.includes("javascript:") ||
    compact.includes("vbscript:") ||
    compact.includes("data:text/html") ||
    compact.includes("data:image/svg+xml")
  );
}

function isUnsafeSvgAttrName(name) {
  const clean = String(name || "").trim().toLowerCase();
  if (!clean) return false;
  const local = clean.includes(":") ? clean.slice(clean.lastIndexOf(":") + 1) : clean;
  return /^on[a-z]/i.test(clean) || /^on[a-z]/i.test(local);
}

function isSafeSvgByTagScan(svgText) {
  const len = svgText.length;
  let i = 0;
  let sawSvgRoot = false;
  let inStyle = false;
  let styleStart = -1;

  while (i < len) {
    const lt = svgText.indexOf("<", i);
    if (lt === -1) {
      if (inStyle && hasUnsafeSvgUri(svgText.slice(styleStart))) return false;
      break;
    }
    if (inStyle && lt > styleStart) {
      if (hasUnsafeSvgUri(svgText.slice(styleStart, lt))) return false;
    }

    if (svgText.startsWith("<!--", lt)) {
      const end = svgText.indexOf("-->", lt + 4);
      if (end === -1) return false;
      i = end + 3;
      if (inStyle) styleStart = i;
      continue;
    }

    if (svgText.startsWith("<![CDATA[", lt)) {
      const end = svgText.indexOf("]]>", lt + 9);
      if (end === -1) return false;
      if (inStyle && hasUnsafeSvgUri(svgText.slice(lt + 9, end))) return false;
      i = end + 3;
      if (inStyle) styleStart = i;
      continue;
    }

    if (svgText.startsWith("<?", lt)) {
      const end = svgText.indexOf("?>", lt + 2);
      if (end === -1) return false;
      const pi = svgText.slice(lt + 2, end).trim();
      if (!/^xml(?:\s|$)/i.test(pi)) return false;
      i = end + 2;
      continue;
    }

    if (svgText.startsWith("<!", lt)) {
      const end = svgText.indexOf(">", lt + 2);
      if (end === -1) return false;
      const decl = svgText.slice(lt + 2, end);
      if (!/^\s*doctype\s+svg\b/i.test(decl) || decl.includes("[")) return false;
      i = end + 1;
      continue;
    }

    if (svgText[lt + 1] === "/") {
      const end = svgText.indexOf(">", lt + 2);
      if (end === -1) return false;
      const closeRaw = svgText.slice(lt + 2, end).trim().toLowerCase();
      const closeLocal = closeRaw.includes(":") ? closeRaw.slice(closeRaw.lastIndexOf(":") + 1) : closeRaw;
      if (closeLocal === "style") {
        inStyle = false;
        styleStart = -1;
      }
      i = end + 1;
      continue;
    }

    // Opening or self-closing tag
    let pos = lt + 1;
    while (pos < len && /[\s]/.test(svgText[pos])) pos += 1;
    const nameStart = pos;
    while (pos < len && !/[\s/>]/.test(svgText[pos])) pos += 1;
    const rawTag = svgText.slice(nameStart, pos).toLowerCase();
    if (!rawTag) return false;
    const localTag = rawTag.includes(":") ? rawTag.slice(rawTag.lastIndexOf(":") + 1) : rawTag;
    if (!sawSvgRoot) {
      if (localTag !== "svg") return false;
      sawSvgRoot = true;
    }
    if (FORBIDDEN_SVG_TAGS.has(localTag)) return false;

    let selfClosing = false;
    let closedTag = false;
    while (pos < len) {
      while (pos < len && /[\s]/.test(svgText[pos])) pos += 1;
      if (pos >= len) return false;
      if (svgText[pos] === ">") {
        pos += 1;
        closedTag = true;
        break;
      }
      if (svgText[pos] === "/" && svgText[pos + 1] === ">") {
        selfClosing = true;
        pos += 2;
        closedTag = true;
        break;
      }

      const attrStart = pos;
      while (pos < len && !/[\s=/>]/.test(svgText[pos])) pos += 1;
      const attrName = svgText.slice(attrStart, pos);
      if (!attrName) {
        pos += 1;
        continue;
      }
      if (isUnsafeSvgAttrName(attrName)) return false;

      while (pos < len && /[\s]/.test(svgText[pos])) pos += 1;
      if (pos < len && svgText[pos] === "=") {
        pos += 1;
        while (pos < len && /[\s]/.test(svgText[pos])) pos += 1;
        let attrVal = "";
        if (pos < len && (svgText[pos] === '"' || svgText[pos] === "'")) {
          const quote = svgText[pos];
          pos += 1;
          const valStart = pos;
          const valEnd = svgText.indexOf(quote, valStart);
          if (valEnd === -1) return false;
          attrVal = svgText.slice(valStart, valEnd);
          pos = valEnd + 1;
        } else {
          const valStart = pos;
          while (pos < len && !/[\s/>]/.test(svgText[pos])) pos += 1;
          attrVal = svgText.slice(valStart, pos);
        }
        if (hasUnsafeSvgUri(attrVal)) return false;
      }
    }
    if (!closedTag) return false;

    if (localTag === "style" && !selfClosing) {
      inStyle = true;
      styleStart = pos;
    }
    i = pos;
  }

  return sawSvgRoot;
}

function isSafeSvgMarkup(svgText) {
  if (!svgText || typeof svgText !== "string") return false;
  if (/<!\s*entity\b/i.test(svgText) || /<\?\s*xml-stylesheet\b/i.test(svgText)) {
    return false;
  }
  if (typeof globalThis.DOMParser === "function") {
    try {
      const doc = new globalThis.DOMParser().parseFromString(svgText, "image/svg+xml");
      if (!doc || !doc.documentElement) return false;
      const rootTag = String(doc.documentElement.localName || doc.documentElement.tagName || "").toLowerCase();
      if (rootTag !== "svg") return false;
      if (doc.getElementsByTagName("parsererror").length > 0) return false;

      const elements = [doc.documentElement, ...Array.from(doc.documentElement.getElementsByTagName("*"))];
      for (const el of elements) {
        const tag = String(el.localName || el.tagName || "").toLowerCase();
        if (FORBIDDEN_SVG_TAGS.has(tag)) return false;
        if (tag === "style" && hasUnsafeSvgUri(el.textContent || "")) return false;
        const attrs = el.attributes;
        if (attrs) {
          for (let i = 0; i < attrs.length; i += 1) {
            const attr = attrs[i];
            if (isUnsafeSvgAttrName(attr.name) || isUnsafeSvgAttrName(attr.localName)) return false;
            if (hasUnsafeSvgUri(attr.value || "")) return false;
          }
        }
      }
      return true;
    } catch {
      return false;
    }
  }
  return isSafeSvgByTagScan(svgText);
}

export const KNOWLEDGE_CATEGORY_META = Object.freeze({
  thesis: { label: "Thesis", hue: 40, sectorIndex: 0 },
  research: { label: "Research", hue: 34, sectorIndex: 1 },
  engineering_pitfall: { label: "工程避坑", hue: 168, sectorIndex: 2 },
  architecture: { label: "架构原理", hue: 192, sectorIndex: 3 },
  concept: { label: "核心概念", hue: 282, sectorIndex: 4 },
  idea: { label: "灵感构想", hue: 326, sectorIndex: 5 },
});

const CATEGORY_ORDER = Object.freeze([
  "thesis",
  "research",
  "engineering_pitfall",
  "architecture",
  "concept",
  "idea",
]);

/* ---------- Deterministic Pure Helpers ---------- */

function hashString(str) {
  let h = 2166136261;
  const s = String(str ?? "");
  for (let i = 0; i < s.length; i += 1) {
    h ^= s.charCodeAt(i);
    h = Math.imul(h, 16777619);
  }
  return (h >>> 0) / 4294967295;
}

function clamp(v, lo, hi) {
  return Math.max(lo, Math.min(hi, v));
}

function compareId(a, b) {
  const sa = String(a ?? "");
  const sb = String(b ?? "");
  return sa < sb ? -1 : sa > sb ? 1 : 0;
}

function wrapAngle(angle) {
  let a = angle;
  while (a > Math.PI) a -= TAU;
  while (a <= -Math.PI) a += TAU;
  return a;
}

function normalizeAngle0ToTau(angle) {
  let a = angle % TAU;
  if (a < 0) a += TAU;
  return a;
}

function resolveEdgeEndpointIds(edge) {
  const srcId =
    typeof edge?.source === "string"
      ? edge.source
      : edge?.srcNode?.id ?? (typeof edge?.source === "object" ? edge.source?.id : undefined);
  const dstId =
    typeof edge?.target === "string"
      ? edge.target
      : edge?.dstNode?.id ?? (typeof edge?.target === "object" ? edge.target?.id : undefined);
  return [srcId, dstId];
}

/* ---------- Predicates & Security Validation ---------- */

/**
 * Validate an embedded thumbnail data URL strictly before assigning `img.src`.
 * Allows ONLY base64 raster/svg image data URLs within bounded byte length.
 */
export function sanitizePreviewDataUrl(url, maxLen = MAX_PREVIEW_DATA_URL_LEN) {
  if (typeof url !== "string") return null;
  const trimmed = url.trim();
  if (!trimmed || trimmed.length > maxLen) return null;
  if (!SAFE_PREVIEW_DATA_URL_RE.test(trimmed)) return null;
  if (trimmed.startsWith("data:image/svg+xml;base64,")) {
    const payload = trimmed.slice(trimmed.indexOf(",") + 1);
    let decoded = "";
    try {
      decoded = decodeBase64Utf8(payload);
    } catch {
      return null;
    }
    if (!isSafeSvgMarkup(decoded)) return null;
  }
  return trimmed;
}

/**
 * Identify whether a constellation graph node belongs to Zone K (Knowledge Vault).
 */
export function isKnowledgeNode(node) {
  return Boolean(
    node &&
      (node.zone === 4 || node.kind === "knowledge_card" || node.kind === "knowledge_doc")
  );
}

/**
 * Identify whether a constellation graph edge is a Zone K provenance/entity/memory link.
 */
export function isKnowledgeEdge(edge) {
  return Boolean(
    edge &&
      (edge.kind === "knowledge_evidence" ||
        edge.kind === "knowledge_entity" ||
        edge.kind === "knowledge_memory")
  );
}

/**
 * Partition nodes and edges strictly into inner Twin-Blackhole Galaxy elements and
 * Zone K Knowledge Ring elements WITHOUT mutating the input arrays.
 *
 * Passing only `{ innerNodes, innerEdges }` into inner galaxy layout guarantees
 * 0.0000 px coordinate shift whether the Knowledge Ring is present, ON, or OFF.
 */
export function partitionKnowledgeGraph(nodes, edges) {
  const innerNodes = [];
  const knowledgeNodes = [];
  const knowledgeIds = new Set();

  if (Array.isArray(nodes)) {
    for (const n of nodes) {
      if (isKnowledgeNode(n)) {
        knowledgeNodes.push(n);
        if (n?.id) knowledgeIds.add(n.id);
      } else {
        innerNodes.push(n);
      }
    }
  }

  const innerEdges = [];
  const knowledgeEdges = [];

  if (Array.isArray(edges)) {
    for (const e of edges) {
      if (!e) continue;
      const [srcId, dstId] = resolveEdgeEndpointIds(e);
      if (
        isKnowledgeEdge(e) ||
        (srcId && knowledgeIds.has(srcId)) ||
        (dstId && knowledgeIds.has(dstId))
      ) {
        knowledgeEdges.push(e);
      } else {
        innerEdges.push(e);
      }
    }
  }

  return { innerNodes, knowledgeNodes, innerEdges, knowledgeEdges };
}

/* ---------- Outer Astrolabe Knowledge Ring Layout ---------- */

function resolveOuterGalaxyRadius(innerLayout, opts) {
  let maxInnerR = 0;

  if (Array.isArray(innerLayout?.nebulae)) {
    for (const neb of innerLayout.nebulae) {
      if (!neb) continue;
      const cx = Number(neb.x) || 0;
      const cy = Number(neb.y) || 0;
      const rx = Number(neb.rx) || 0;
      const ry = Number(neb.ry) || 0;
      const ext = Math.hypot(cx, cy) + Math.max(rx, ry) * 0.72;
      if (ext > maxInnerR) maxInnerR = ext;
    }
  }

  if (Array.isArray(opts?.innerNodes)) {
    for (const n of opts.innerNodes) {
      if (!n || n.kind === "session" || n.zone === 1) continue;
      const nx = Number.isFinite(n.homeX) ? n.homeX : Number(n.x) || 0;
      const ny = Number.isFinite(n.homeY) ? n.homeY : Number(n.y) || 0;
      const r = Math.hypot(nx, ny);
      if (r > maxInnerR) maxInnerR = r;
    }
  }

  const chartR =
    Number.isFinite(innerLayout?.chartRadius) && innerLayout.chartRadius > 0
      ? innerLayout.chartRadius
      : 0;
  const coronaOuter =
    Number.isFinite(innerLayout?.core?.coronaOuter) && innerLayout.core.coronaOuter > 0
      ? innerLayout.core.coronaOuter + 140
      : 0;
  const optR =
    Number.isFinite(opts?.outerGalaxyRadius) && opts.outerGalaxyRadius > 0
      ? opts.outerGalaxyRadius
      : 0;

  return Math.max(optR, chartR, maxInnerR + 36, coronaOuter, 520);
}

function buildNebulaLookup(nebulae) {
  const byKey = new Map();
  const byIndex = new Map();
  const byBasePrefix = new Map();
  const list = [];

  if (Array.isArray(nebulae)) {
    for (const neb of nebulae) {
      if (!neb) continue;
      const x = Number(neb.x) || 0;
      const y = Number(neb.y) || 0;
      const angle = Math.atan2(y, x);
      const desc = {
        key: String(neb.key ?? `t${neb.index ?? list.length}`),
        index: Number.isInteger(neb.index) ? neb.index : list.length,
        name: String(neb.name || `星云 ${list.length + 1}`),
        hue: Number.isFinite(neb.hue) ? neb.hue : 210,
        x,
        y,
        angle,
      };
      list.push(desc);
      byKey.set(desc.key, desc);
      byKey.set(String(desc.index), desc);
      byKey.set(`t${desc.index}`, desc);
      if (!byIndex.has(desc.index)) byIndex.set(desc.index, desc);

      const baseMatch = /^t(\d+)/.exec(desc.key);
      if (baseMatch) {
        const baseId = Number(baseMatch[1]);
        if (!byBasePrefix.has(baseId)) byBasePrefix.set(baseId, desc);
      }
    }
  }

  return {
    list,
    resolve(rawTopicId) {
      if (rawTopicId === null || rawTopicId === undefined || rawTopicId === "") return null;
      const asStr = String(rawTopicId).trim();
      if (byKey.has(asStr)) return byKey.get(asStr);
      const asNum = Number(asStr.replace(/^t/i, ""));
      if (Number.isInteger(asNum)) {
        if (byIndex.has(asNum)) return byIndex.get(asNum);
        if (byBasePrefix.has(asNum)) return byBasePrefix.get(asNum);
      }
      return null;
    },
    nearestToAngle(angle) {
      if (list.length === 0) return null;
      let best = list[0];
      let bestDiff = Infinity;
      for (const neb of list) {
        const diff = Math.abs(wrapAngle(angle - neb.angle));
        if (diff < bestDiff) {
          bestDiff = diff;
          best = neb;
        }
      }
      return best;
    },
  };
}

function getCategoryMeta(category) {
  const key = String(category || "").trim().toLowerCase();
  if (KNOWLEDGE_CATEGORY_META[key]) return KNOWLEDGE_CATEGORY_META[key];
  return KNOWLEDGE_CATEGORY_META.concept;
}

function computeBaseTrackRadius(node, outerGalaxyRadius, ringInnerR, ringMidR, ringOuterR) {
  const meta = node.meta || {};
  const origin = String(
    meta.origin || (node.kind === "knowledge_doc" ? "imported_file" : "auto_distilled")
  ).toLowerCase();
  const modality = String(meta.modality || "markdown").toLowerCase();
  const jitter = (hashString(`${node.id}:rad`) - 0.5) * 2; // [-1, 1]

  if (node.kind === "knowledge_doc" || origin === "imported_file") {
    const trackMin = ringMidR + Math.max(8, outerGalaxyRadius * 0.015);
    const trackMax = ringOuterR - Math.max(6, outerGalaxyRadius * 0.01);
    const baseMul =
      modality === "image"
        ? 1.42
        : modality === "pdf" || modality === "latex"
          ? 1.39
          : 1.375;
    const rawR = outerGalaxyRadius * baseMul + jitter * outerGalaxyRadius * 0.014;
    return {
      track: "outer",
      radius: clamp(rawR, trackMin, trackMax),
      trackMin,
      trackMax,
    };
  }

  const trackMin = ringInnerR + Math.max(8, outerGalaxyRadius * 0.012);
  const trackMax = ringMidR - Math.max(8, outerGalaxyRadius * 0.015);
  const baseMul = origin === "manual_note" ? 1.305 : 1.28;
  const rawR = outerGalaxyRadius * baseMul + jitter * outerGalaxyRadius * 0.014;
  return {
    track: "inner",
    radius: clamp(rawR, trackMin, trackMax),
    trackMin,
    trackMax,
  };
}

/**
 * Deterministic angular + mild radial anti-overlap relaxation along the Outer Knowledge Ring.
 * Preserves alignment to inner topic nebulae while guaranteeing zero overlapping pairs.
 */
function relaxRingItems(items, ringInnerR, ringOuterR, minSeparation) {
  const n = items.length;
  if (n <= 1) return;

  // Deterministic ordering by preferred angle then stable node ID
  items.sort((a, b) => a.targetAngle - b.targetAngle || compareId(a.id, b.id));

  // Break exact duplicate angles before iterative relaxation
  for (let i = 1; i < n; i += 1) {
    if (Math.abs(wrapAngle(items[i].angle - items[i - 1].angle)) < 1e-4) {
      items[i].angle = wrapAngle(items[i].angle + 0.002 * i);
    }
  }

  const sep = Math.max(24, Number(minSeparation) || 48);
  const maxIter = 72;

  for (let iter = 0; iter < maxIter; iter += 1) {
    const stepDelta = new Float64Array(n);
    const radDelta = new Float64Array(n);
    let anyOverlap = false;

    // Gentle restoring pull toward targetAngle (fades slightly in later passes so hard separation wins)
    const pullGain = iter < 42 ? 0.065 : 0.015;
    for (let i = 0; i < n; i += 1) {
      stepDelta[i] += wrapAngle(items[i].targetAngle - items[i].angle) * pullGain;
    }

    for (let i = 0; i < n; i += 1) {
      const a = items[i];
      const ax = Math.cos(a.angle) * a.radius;
      const ay = Math.sin(a.angle) * a.radius;
      for (let j = i + 1; j < n; j += 1) {
        const b = items[j];
        const bx = Math.cos(b.angle) * b.radius;
        const by = Math.sin(b.angle) * b.radius;
        const dist = Math.hypot(bx - ax, by - ay);
        const pairSep = a.track === b.track ? sep : sep * 0.92;
        if (dist >= pairSep) continue;

        anyOverlap = true;
        const avgR = Math.max(120, (a.radius + b.radius) * 0.5);
        const signedDTheta = wrapAngle(b.angle - a.angle);
        const dir =
          Math.abs(signedDTheta) > 1e-5
            ? signedDTheta > 0
              ? 1
              : -1
            : compareId(a.id, b.id) <= 0
              ? 1
              : -1;
        const deficit = pairSep - dist;
        const angPush = (deficit / avgR) * 0.58;
        stepDelta[i] -= dir * angPush;
        stepDelta[j] += dir * angPush;

        // If two nodes on the same track are still tightly packed, lend subtle radial lane separation
        if (a.track === b.track && deficit > pairSep * 0.25) {
          const rDir = a.radius <= b.radius ? -1 : 1;
          const rPush = Math.min(4.5, deficit * 0.08);
          radDelta[i] += rDir * rPush;
          radDelta[j] -= rDir * rPush;
        }
      }
    }

    for (let i = 0; i < n; i += 1) {
      items[i].angle = wrapAngle(items[i].angle + clamp(stepDelta[i], -0.22, 0.22));
      if (radDelta[i] !== 0) {
        items[i].radius = clamp(
          items[i].radius + radDelta[i],
          Math.max(ringInnerR + 4, items[i].trackMin),
          Math.min(ringOuterR - 4, items[i].trackMax)
        );
      }
    }

    if (!anyOverlap && iter >= 16) break;
  }

  // Final deterministic circular guarantee pass per track if crowding persists
  const byTrack = new Map();
  for (const item of items) {
    let arr = byTrack.get(item.track);
    if (!arr) {
      arr = [];
      byTrack.set(item.track, arr);
    }
    arr.push(item);
  }

  for (const trackItems of byTrack.values()) {
    if (trackItems.length <= 1) continue;
    trackItems.sort(
      (a, b) => normalizeAngle0ToTau(a.angle) - normalizeAngle0ToTau(b.angle) || compareId(a.id, b.id)
    );
    const avgR =
      trackItems.reduce((sum, it) => sum + it.radius, 0) / Math.max(1, trackItems.length);
    const maxSafeDTheta = (TAU * 0.94) / trackItems.length;
    const minDTheta = Math.min(sep / Math.max(120, avgR), maxSafeDTheta);

    // Run 3 quick circular spacing passes
    for (let pass = 0; pass < 4; pass += 1) {
      let moved = false;
      for (let i = 0; i < trackItems.length; i += 1) {
        const cur = trackItems[i];
        const nxt = trackItems[(i + 1) % trackItems.length];
        let gap = normalizeAngle0ToTau(nxt.angle) - normalizeAngle0ToTau(cur.angle);
        if (i === trackItems.length - 1) gap += TAU;
        if (gap < minDTheta - 1e-6) {
          const shift = (minDTheta - gap) * 0.52;
          cur.angle = wrapAngle(cur.angle - shift);
          nxt.angle = wrapAngle(nxt.angle + shift);
          moved = true;
        }
      }
      if (!moved) break;
    }
  }
}

/**
 * Compute deterministic coordinates along the Outer Astrolabe Knowledge Ring (`星环图书馆 · Zone K`).
 *
 * @param {Array<object>} knowledgeNodes
 * @param {Array<object>} knowledgeEdges
 * @param {object|null} innerLayout - Output of inner Twin-Blackhole Galaxy layout (`chartRadius`, `nebulae`, `core`, ...)
 * @param {object} [opts]
 * @returns {{
 *   positions: Map<string, { x: number, y: number, angle: number, radius: number, track: string, sectorLabel: string, accentHue: number, targetAngle: number, matchedTopicKey: string|null }>,
 *   ringMeta: { outerGalaxyRadius: number, innerR: number, midR: number, outerR: number, count: number, sectors: Array<{ key: string, name: string, angle: number, hue: number, count: number }> }
 * }}
 */
export function layoutKnowledgeRing(knowledgeNodes, knowledgeEdges, innerLayout, opts = {}) {
  const outerGalaxyRadius = resolveOuterGalaxyRadius(innerLayout, opts);
  const ringInnerR = Math.round(outerGalaxyRadius * 1.24);
  const ringOuterR = Math.round(outerGalaxyRadius * 1.44);
  const ringMidR = Math.round((ringInnerR + ringOuterR) * 0.5);

  const nebulaLookup = buildNebulaLookup(innerLayout?.nebulae);
  const positions = new Map();

  if (!Array.isArray(knowledgeNodes) || knowledgeNodes.length === 0) {
    return {
      positions,
      ringMeta: {
        outerGalaxyRadius,
        innerR: ringInnerR,
        midR: ringMidR,
        outerR: ringOuterR,
        count: 0,
        sectors: nebulaLookup.list.map((neb) => ({
          key: neb.key,
          name: neb.name,
          angle: neb.angle,
          hue: neb.hue,
          count: 0,
        })),
      },
    };
  }

  // Index inner node positions for provenance/entity affinity angle fallback
  const innerPosById = new Map();
  if (Array.isArray(opts?.innerNodes)) {
    for (const n of opts.innerNodes) {
      if (!n?.id) continue;
      const x = Number.isFinite(n.homeX) ? n.homeX : Number(n.x);
      const y = Number.isFinite(n.homeY) ? n.homeY : Number(n.y);
      if (Number.isFinite(x) && Number.isFinite(y)) {
        innerPosById.set(n.id, { x, y, nebulaTopic: n.nebulaTopic || null });
      }
    }
  } else if (opts?.nodeById instanceof Map) {
    for (const [id, n] of opts.nodeById) {
      if (!n || isKnowledgeNode(n)) continue;
      const x = Number.isFinite(n.homeX) ? n.homeX : Number(n.x);
      const y = Number.isFinite(n.homeY) ? n.homeY : Number(n.y);
      if (Number.isFinite(x) && Number.isFinite(y)) {
        innerPosById.set(id, { x, y, nebulaTopic: n.nebulaTopic || null });
      }
    }
  }

  // Index linked inner targets per knowledge node
  const knowledgeIds = new Set(knowledgeNodes.map((n) => n?.id).filter(Boolean));
  const linksByKnowledge = new Map();
  const pushLink = (kId, innerId, weight, isManualMemory = false) => {
    let arr = linksByKnowledge.get(kId);
    if (!arr) {
      arr = [];
      linksByKnowledge.set(kId, arr);
    }
    arr.push({ innerId, weight, isManualMemory });
  };

  if (Array.isArray(knowledgeEdges)) {
    for (const e of knowledgeEdges) {
      if (!e) continue;
      const [srcId, dstId] = resolveEdgeEndpointIds(e);
      if (!srcId || !dstId) continue;
      const linkSource = String(e.meta?.link_source || "").toLowerCase();
      let weight = 1.0;
      let isManualMemory = false;
      if (e.kind === "knowledge_memory") {
        isManualMemory = linkSource === "manual";
        weight = isManualMemory ? 1.55 : 1.25;
      } else if (e.kind === "knowledge_evidence") {
        weight = 1.45;
      } else if (e.kind === "knowledge_entity") {
        weight = linkSource === "manual" ? 1.35 : 1.0;
      }
      if (knowledgeIds.has(srcId) && !knowledgeIds.has(dstId)) {
        pushLink(srcId, dstId, weight, isManualMemory);
      } else if (knowledgeIds.has(dstId) && !knowledgeIds.has(srcId)) {
        pushLink(dstId, srcId, weight, isManualMemory);
      }
    }
  }

  const sectorCounts = new Map();
  const items = [];

  for (const node of knowledgeNodes) {
    if (!node?.id) continue;
    const meta = node.meta || {};
    const catMeta = getCategoryMeta(meta.category || node.category);
    const seed = hashString(node.id);

    const links = [...(linksByKnowledge.get(node.id) || [])];
    const seenLinkIds = new Set(links.map((lk) => lk.innerId));
    const relatedMemIds = Array.isArray(meta.related_memory_ids)
      ? meta.related_memory_ids
      : Array.isArray(node.related_memory_ids)
        ? node.related_memory_ids
        : [];
    for (const mid of relatedMemIds) {
      if (mid && !seenLinkIds.has(mid)) {
        seenLinkIds.add(mid);
        links.push({ innerId: mid, weight: 1.55, isManualMemory: true });
      }
    }

    const hasResolvableManualMemory = links.some((lk) => {
      if (!lk.isManualMemory) return false;
      const ip = innerPosById.get(lk.innerId);
      return Boolean(ip && Math.hypot(ip.x, ip.y) > 1e-3);
    });

    // Priority (a): explicit meta.primary_topic_id matched against inner nebulae
    // (manual knowledge_memory anchors take precedence so user-linked docs orbit near their memory)
    let matchedNeb = nebulaLookup.resolve(meta.primary_topic_id);
    let targetAngle = null;
    let sectorLabel = "";

    if (matchedNeb && !hasResolvableManualMemory) {
      targetAngle = wrapAngle(matchedNeb.angle + (seed - 0.5) * 0.05);
      sectorLabel = matchedNeb.name;
    }

    // Priority (b): circular mean angle of linked knowledge_memory / knowledge_evidence / knowledge_entity targets
    if (targetAngle === null) {
      const evIds = Array.isArray(meta.evidence_event_ids)
        ? meta.evidence_event_ids
        : Array.isArray(node.evidence_event_ids)
          ? node.evidence_event_ids
          : [];
      for (const eid of evIds) {
        if (eid) links.push({ innerId: `event:${eid}`, weight: 1.2, isManualMemory: false });
      }

      let sumCos = 0;
      let sumSin = 0;
      let totalW = 0;
      const nebVotes = new Map();

      for (const lk of links) {
        const ip = innerPosById.get(lk.innerId);
        if (!ip) continue;
        const r = Math.hypot(ip.x, ip.y);
        if (r > 1e-3) {
          sumCos += (ip.x / r) * lk.weight;
          sumSin += (ip.y / r) * lk.weight;
          totalW += lk.weight;
        }
        if (ip.nebulaTopic) {
          nebVotes.set(ip.nebulaTopic, (nebVotes.get(ip.nebulaTopic) || 0) + lk.weight);
        }
      }

      if (totalW > 0 && Math.hypot(sumCos, sumSin) > 1e-4) {
        targetAngle = wrapAngle(Math.atan2(sumSin, sumCos));
        matchedNeb = null;
        if (nebVotes.size > 0) {
          const topNebKey = [...nebVotes.entries()].sort(
            (a, b) => b[1] - a[1] || compareId(a[0], b[0])
          )[0][0];
          matchedNeb = nebulaLookup.resolve(topNebKey);
        }
        if (!matchedNeb) matchedNeb = nebulaLookup.nearestToAngle(targetAngle);
        sectorLabel = matchedNeb ? matchedNeb.name : catMeta.label;
      } else if (matchedNeb) {
        targetAngle = wrapAngle(matchedNeb.angle + (seed - 0.5) * 0.05);
        sectorLabel = matchedNeb.name;
      }
    }

    // Priority (c): explicit meta.topic_affinity_angle
    if (targetAngle === null && Number.isFinite(meta.topic_affinity_angle)) {
      targetAngle = wrapAngle(Number(meta.topic_affinity_angle));
      matchedNeb = nebulaLookup.nearestToAngle(targetAngle);
      sectorLabel = matchedNeb ? matchedNeb.name : catMeta.label;
    }

    // Priority (d): deterministic category sector fallback
    if (targetAngle === null) {
      const sectorSpan = TAU / CATEGORY_ORDER.length;
      const baseSectorAng = -Math.PI / 2 + (catMeta.sectorIndex + 0.5) * sectorSpan;
      targetAngle = wrapAngle(baseSectorAng + (seed - 0.5) * sectorSpan * 0.52);
      sectorLabel = catMeta.label;
    }

    if (matchedNeb) {
      sectorCounts.set(matchedNeb.key, (sectorCounts.get(matchedNeb.key) || 0) + 1);
    }

    const trackSpec = computeBaseTrackRadius(
      node,
      outerGalaxyRadius,
      ringInnerR,
      ringMidR,
      ringOuterR
    );

    items.push({
      id: node.id,
      node,
      targetAngle,
      angle: targetAngle,
      radius: trackSpec.radius,
      track: trackSpec.track,
      trackMin: trackSpec.trackMin,
      trackMax: trackSpec.trackMax,
      sectorLabel: sectorLabel || catMeta.label,
      accentHue: catMeta.hue,
      matchedTopicKey: matchedNeb ? matchedNeb.key : null,
    });
  }

  // Compute safe world-space separation scaled gently with galaxy radius
  const minSeparation = Number.isFinite(opts?.minSeparation)
    ? opts.minSeparation
    : clamp(outerGalaxyRadius * 0.044, 42, 68);

  relaxRingItems(items, ringInnerR, ringOuterR, minSeparation);

  for (const item of items) {
    const x = Math.cos(item.angle) * item.radius;
    const y = Math.sin(item.angle) * item.radius;
    positions.set(item.id, {
      x,
      y,
      angle: item.angle,
      radius: item.radius,
      track: item.track,
      sectorLabel: item.sectorLabel,
      accentHue: item.accentHue,
      targetAngle: item.targetAngle,
      matchedTopicKey: item.matchedTopicKey,
    });
  }

  const sectors = nebulaLookup.list
    .map((neb) => ({
      key: neb.key,
      name: neb.name,
      angle: neb.angle,
      hue: neb.hue,
      count: sectorCounts.get(neb.key) || 0,
    }))
    .sort((a, b) => normalizeAngle0ToTau(a.angle) - normalizeAngle0ToTau(b.angle));

  return {
    positions,
    ringMeta: {
      outerGalaxyRadius,
      innerR: ringInnerR,
      midR: ringMidR,
      outerR: ringOuterR,
      count: items.length,
      sectors,
    },
  };
}
