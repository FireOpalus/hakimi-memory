/**
 * Hakimi Memory Inspector — Zone K Knowledge Vault (「知识舱」) Studio View
 *
 * Strict CSP & XSS invariants:
 * - Zero raw HTML string parsing or inline event-handler attributes.
 * - All DOM nodes are constructed via document.createElement / textContent.
 * - Image thumbnails are strictly validated against an explicit base64 data-URL allowlist.
 */

import {
  badge,
  clear,
  createLatestRequest,
  el,
  evidenceChip,
  formatBytes,
  formatInt,
  formatMs,
  formatPct,
  formatRelativeTime,
  formatScore,
  formatTimestamp,
  isAbortError,
  makeIconSvg,
  renderSafeMarkdown,
  showToast,
  truncateText,
} from "./utils.js";

/* ==========================================================================
   Pure Constants & Testable Helpers (Zero DOM dependencies)
   ========================================================================== */

export const MAX_PREVIEW_DATA_URL_LENGTH = 90000;
export const MAX_CLIENT_THUMBNAIL_LENGTH = 84000;
const MAX_UPLOAD_PREVIEW_LENGTH = 88000;
const THUMBNAIL_MAX_EDGE = 720;
export const MAX_UPLOAD_CLIENT_BYTES = 15 * 1024 * 1024;
export const PREVIEW_DATA_URL_RE =
  /^data:image\/(png|jpeg|webp|svg\+xml);base64,[A-Za-z0-9+/=]+$/;
const RASTER_DATA_URL_RE =
  /^data:image\/(png|jpeg|webp);base64,[A-Za-z0-9+/=]+$/;

const BLOCKED_SVG_TAGS = new Set([
  "script",
  "foreignobject",
  "iframe",
  "object",
  "embed",
  "set",
  "animate",
  "animatemotion",
  "animatetransform",
]);

const UNSAFE_SVG_URI_RE =
  /(?:javascript|vbscript)\s*:|data\s*:\s*(?:text\/html|image\/svg\+xml)/i;

function decodeBase64Utf8Safe(b64) {
  if (typeof atob === "function") {
    const bin = atob(b64);
    const bytes = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i += 1) {
      bytes[i] = bin.charCodeAt(i);
    }
    if (typeof TextDecoder !== "undefined") {
      return new TextDecoder("utf-8", { fatal: false }).decode(bytes);
    }
    return bin;
  }
  if (typeof Buffer !== "undefined") {
    return Buffer.from(b64, "base64").toString("utf8");
  }
  return "";
}

function stripXmlPrefix(name) {
  const s = String(name || "").trim().toLowerCase();
  const idx = s.indexOf(":");
  return idx >= 0 ? s.slice(idx + 1) : s;
}

function decodeXmlEntitiesBasic(str) {
  return String(str || "")
    .replace(/&#x([0-9a-f]+);/gi, (_, hex) => {
      const cp = Number.parseInt(hex, 16);
      return Number.isFinite(cp) && cp >= 0 && cp <= 0x10ffff ? String.fromCodePoint(cp) : "";
    })
    .replace(/&#(\d+);/g, (_, dec) => {
      const cp = Number.parseInt(dec, 10);
      return Number.isFinite(cp) && cp >= 0 && cp <= 0x10ffff ? String.fromCodePoint(cp) : "";
    })
    .replace(/&colon;/gi, ":")
    .replace(/&tab;/gi, "\t")
    .replace(/&newline;/gi, "\n");
}

function hasUnsafeSvgUri(value) {
  const raw = decodeXmlEntitiesBasic(value);
  if (UNSAFE_SVG_URI_RE.test(raw)) return true;
  const compact = raw.replace(/[\u0000-\u0020]+/g, "");
  return UNSAFE_SVG_URI_RE.test(compact);
}

function isUnsafeSvgAttrName(rawName, localName = "") {
  const raw = String(rawName || "").trim().toLowerCase();
  const local = String(localName || stripXmlPrefix(raw)).trim().toLowerCase();
  return /^on[a-z]/i.test(raw) || /^on[a-z]/i.test(local);
}

function isSafeSvgMarkupFallback(decoded) {
  const src = String(decoded || "");
  const len = src.length;
  let i = 0;
  let sawSvgRoot = false;

  while (i < len) {
    const lt = src.indexOf("<", i);
    if (lt === -1) break;

    if (src.startsWith("<!--", lt)) {
      const end = src.indexOf("-->", lt + 4);
      if (end === -1) return false;
      i = end + 3;
      continue;
    }

    if (src.startsWith("<![CDATA[", lt)) {
      const end = src.indexOf("]]>", lt + 9);
      if (end === -1) return false;
      i = end + 3;
      continue;
    }

    if (src.startsWith("<?", lt)) {
      const end = src.indexOf("?>", lt + 2);
      if (end === -1) return false;
      const pi = src.slice(lt + 2, end).trim();
      if (/^xml-stylesheet\b/i.test(pi)) return false;
      i = end + 2;
      continue;
    }

    if (src.startsWith("<!", lt)) {
      const end = src.indexOf(">", lt + 2);
      if (end === -1) return false;
      const decl = src.slice(lt + 2, end);
      if (/\bentity\b/i.test(decl)) return false;
      i = end + 1;
      continue;
    }

    if (src.startsWith("</", lt)) {
      const end = src.indexOf(">", lt + 2);
      if (end === -1) return false;
      i = end + 1;
      continue;
    }

    // Opening or self-closing tag
    let pos = lt + 1;
    while (pos < len && /\s/.test(src[pos])) pos += 1;
    const nameStart = pos;
    while (pos < len && !/[\s/>]/.test(src[pos])) pos += 1;
    const rawTag = src.slice(nameStart, pos);
    const localTag = stripXmlPrefix(rawTag);
    if (!localTag || BLOCKED_SVG_TAGS.has(localTag)) return false;
    if (localTag === "svg") sawSvgRoot = true;

    let closed = false;
    let selfClosing = false;
    while (pos < len) {
      while (pos < len && /\s/.test(src[pos])) pos += 1;
      if (pos >= len) return false;
      if (src[pos] === ">") {
        pos += 1;
        closed = true;
        break;
      }
      if (src[pos] === "/" && src[pos + 1] === ">") {
        pos += 2;
        closed = true;
        selfClosing = true;
        break;
      }

      const attrStart = pos;
      while (pos < len && !/[\s=/>]/.test(src[pos])) pos += 1;
      const attrName = src.slice(attrStart, pos);
      if (!attrName) return false;
      if (isUnsafeSvgAttrName(attrName)) return false;

      while (pos < len && /\s/.test(src[pos])) pos += 1;
      let attrVal = "";
      if (pos < len && src[pos] === "=") {
        pos += 1;
        while (pos < len && /\s/.test(src[pos])) pos += 1;
        if (pos >= len) return false;
        const quote = src[pos];
        if (quote === '"' || quote === "'") {
          pos += 1;
          const valStart = pos;
          const valEnd = src.indexOf(quote, pos);
          if (valEnd === -1) return false;
          attrVal = src.slice(valStart, valEnd);
          pos = valEnd + 1;
        } else {
          const valStart = pos;
          while (pos < len && !/[\s/>]/.test(src[pos])) pos += 1;
          attrVal = src.slice(valStart, pos);
        }
      }
      if (attrVal && hasUnsafeSvgUri(attrVal)) return false;
    }

    if (!closed) return false;

    if (localTag === "style" && !selfClosing) {
      const rest = src.slice(pos);
      const closeMatch = rest.match(/<\/\s*(?:[a-z0-9_-]+:)?style\s*>/i);
      const styleEnd = closeMatch ? pos + closeMatch.index : len;
      if (hasUnsafeSvgUri(src.slice(pos, styleEnd))) return false;
      i = closeMatch ? styleEnd + closeMatch[0].length : len;
      continue;
    }

    i = pos;
  }

  return sawSvgRoot;
}

function isSafeSvgMarkup(decoded) {
  if (!decoded || typeof decoded !== "string") return false;
  if (/<!\s*entity\b/i.test(decoded) || /<\?\s*xml-stylesheet\b/i.test(decoded)) {
    return false;
  }

  if (typeof DOMParser === "function") {
    try {
      const parser = new DOMParser();
      const xmlDoc = parser.parseFromString(decoded, "image/svg+xml");
      if (!xmlDoc || xmlDoc.getElementsByTagName("parsererror").length > 0) {
        return false;
      }
      const root = xmlDoc.documentElement;
      if (!root || stripXmlPrefix(root.localName || root.tagName) !== "svg") {
        return false;
      }
      const elements = xmlDoc.getElementsByTagName("*");
      for (let idx = 0; idx < elements.length; idx += 1) {
        const node = elements[idx];
        const tag = stripXmlPrefix(node.localName || node.tagName);
        if (!tag || BLOCKED_SVG_TAGS.has(tag)) return false;
        if (tag === "style" && hasUnsafeSvgUri(node.textContent || "")) {
          return false;
        }
        const attrs = node.attributes;
        if (attrs) {
          for (let a = 0; a < attrs.length; a += 1) {
            const attr = attrs[a];
            if (isUnsafeSvgAttrName(attr.name, attr.localName)) return false;
            if (hasUnsafeSvgUri(attr.value || "")) return false;
          }
        }
      }
      return true;
    } catch {
      return false;
    }
  }

  return isSafeSvgMarkupFallback(decoded);
}

/**
 * Validate a thumbnail/preview data URL before assigning img.src.
 * Returns the clean data URL string, or null if rejected.
 */
export function sanitizePreviewDataUrl(url) {
  if (typeof url !== "string") return null;
  const trimmed = url.trim();
  if (!trimmed || trimmed.length > MAX_PREVIEW_DATA_URL_LENGTH) return null;
  if (!PREVIEW_DATA_URL_RE.test(trimmed)) return null;

  if (trimmed.startsWith("data:image/svg+xml;base64,")) {
    const commaIdx = trimmed.indexOf(",");
    const payload = trimmed.slice(commaIdx + 1);
    let decoded = "";
    try {
      decoded = decodeBase64Utf8Safe(payload);
    } catch {
      return null;
    }
    if (!isSafeSvgMarkup(decoded)) return null;
  }

  return trimmed;
}

const MODALITY_META_MAP = {
  pdf: {
    key: "pdf",
    label: "PDF 文献",
    shortLabel: "PDF",
    icon: "📄",
    badgeClass: "kv-badge-mod-pdf",
    accentClass: "kv-accent-pdf",
  },
  latex: {
    key: "latex",
    label: "LaTeX / Bib",
    shortLabel: "LaTeX",
    icon: "∑",
    badgeClass: "kv-badge-mod-latex",
    accentClass: "kv-accent-latex",
  },
  markdown: {
    key: "markdown",
    label: "Markdown",
    shortLabel: "MD",
    icon: "📝",
    badgeClass: "kv-badge-mod-markdown",
    accentClass: "kv-accent-markdown",
  },
  image: {
    key: "image",
    label: "视觉图表",
    shortLabel: "Image",
    icon: "🖼️",
    badgeClass: "kv-badge-mod-image",
    accentClass: "kv-accent-image",
  },
  code: {
    key: "code",
    label: "代码原理",
    shortLabel: "Code",
    icon: "</>",
    badgeClass: "kv-badge-mod-code",
    accentClass: "kv-accent-code",
  },
  pdf_page: {
    key: "pdf_page",
    label: "PDF 页面",
    shortLabel: "Page",
    icon: "📃",
    badgeClass: "kv-badge-mod-pdf",
    accentClass: "kv-accent-pdf",
  },
  formula: {
    key: "formula",
    label: "数学公式",
    shortLabel: "Formula",
    icon: "∑",
    badgeClass: "kv-badge-mod-latex",
    accentClass: "kv-accent-latex",
  },
  text: {
    key: "text",
    label: "文本切片",
    shortLabel: "Text",
    icon: "¶",
    badgeClass: "kv-badge-mod-markdown",
    accentClass: "kv-accent-markdown",
  },
};

export function formatModalityMeta(modality) {
  const key = String(modality || "").trim().toLowerCase();
  if (MODALITY_META_MAP[key]) return { ...MODALITY_META_MAP[key] };
  return {
    key: key || "markdown",
    label: key ? key.toUpperCase() : "Markdown",
    shortLabel: key ? key.toUpperCase() : "MD",
    icon: "📄",
    badgeClass: "kv-badge-mod-markdown",
    accentClass: "kv-accent-markdown",
  };
}

const CATEGORY_META_MAP = {
  thesis: {
    key: "thesis",
    label: "🎓 Thesis 论文",
    shortLabel: "Thesis",
    icon: "🎓",
    badgeClass: "kv-badge-cat-thesis",
    barClass: "kv-bar-thesis",
  },
  research: {
    key: "research",
    label: "🔬 Research 科研",
    shortLabel: "Research",
    icon: "🔬",
    badgeClass: "kv-badge-cat-research",
    barClass: "kv-bar-research",
  },
  engineering_pitfall: {
    key: "engineering_pitfall",
    label: "🛡️ 工程避坑",
    shortLabel: "工程避坑",
    icon: "🛡️",
    badgeClass: "kv-badge-cat-pitfall",
    barClass: "kv-bar-pitfall",
  },
  architecture: {
    key: "architecture",
    label: "🏗️ 架构原理",
    shortLabel: "架构原理",
    icon: "🏗️",
    badgeClass: "kv-badge-cat-architecture",
    barClass: "kv-bar-architecture",
  },
  concept: {
    key: "concept",
    label: "💡 概念原理",
    shortLabel: "概念",
    icon: "💡",
    badgeClass: "kv-badge-cat-concept",
    barClass: "kv-bar-concept",
  },
  idea: {
    key: "idea",
    label: "✨ 灵感构想",
    shortLabel: "构想",
    icon: "✨",
    badgeClass: "kv-badge-cat-idea",
    barClass: "kv-bar-idea",
  },
};

export function formatCategoryMeta(category) {
  const key = String(category || "").trim().toLowerCase();
  if (CATEGORY_META_MAP[key]) return { ...CATEGORY_META_MAP[key] };
  return {
    key: key || "research",
    label: key || "未分类",
    shortLabel: key || "未分类",
    icon: "📚",
    badgeClass: "kv-badge-cat-default",
    barClass: "kv-bar-default",
  };
}

const ORIGIN_META_MAP = {
  auto_distilled: {
    key: "auto_distilled",
    label: "⚡ 自动严格蒸馏",
    shortLabel: "严格蒸馏",
    icon: "⚡",
    badgeClass: "kv-badge-origin-distilled",
  },
  imported_file: {
    key: "imported_file",
    label: "📄 导入文献/图表",
    shortLabel: "导入文献",
    icon: "📄",
    badgeClass: "kv-badge-origin-imported",
  },
  manual_note: {
    key: "manual_note",
    label: "✍️ 手动卡片",
    shortLabel: "手动卡片",
    icon: "✍️",
    badgeClass: "kv-badge-origin-manual",
  },
};

export function formatOriginMeta(origin) {
  const key = String(origin || "").trim().toLowerCase();
  if (ORIGIN_META_MAP[key]) return { ...ORIGIN_META_MAP[key] };
  return {
    key: key || "manual_note",
    label: key || "知识条目",
    shortLabel: key || "知识",
    icon: "•",
    badgeClass: "kv-badge-origin-manual",
  };
}

const FENCE_OPEN_RE = /^(\s{0,3})(`{3,}|~{3,})([^\r\n]*)$/;
const FENCE_CLOSE_CANDIDATE_RE = /^\s{0,3}(`{3,}|~{3,})\s*$/;
const FORMULA_ENV_OPEN_RE =
  /^\s*\\begin\{(equation\*?|align\*?|gather\*?|multline\*?|eqnarray\*?)\}/;

/**
 * Split mixed Markdown/LaTeX/code body text into ordered structured blocks:
 *   { type: "text" | "formula" | "code", content: string, language?: string, env?: string }
 */
export function extractFormulaAndCodeBlocks(text) {
  if (text === null || text === undefined) return [];
  const source = String(text).replace(/\r\n?/g, "\n");
  if (!source.trim()) return [];

  const lines = source.split("\n");
  const blocks = [];
  let textBuf = [];

  const flushText = () => {
    const joined = textBuf.join("\n").trim();
    textBuf = [];
    if (joined) {
      blocks.push({ type: "text", content: joined });
    }
  };

  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    const trimmed = line.trim();

    // 1. Fenced code block ```lang ... ``` or ~~~lang ... ~~~
    const fenceMatch = line.match(FENCE_OPEN_RE);
    if (fenceMatch) {
      const fenceSeq = fenceMatch[2];
      const fenceChar = fenceSeq[0];
      const fenceLen = fenceSeq.length;
      const rawInfo = (fenceMatch[3] || "").trim();
      if (fenceChar !== "`" || !rawInfo.includes("`")) {
        flushText();
        const firstToken = rawInfo ? rawInfo.split(/[\s{]+/, 1)[0] : "";
        const language = firstToken.replace(/^\{?\.?/, "").toLowerCase();
        i += 1;
        const codeLines = [];
        while (i < lines.length) {
          const closeMatch = lines[i].match(FENCE_CLOSE_CANDIDATE_RE);
          if (
            closeMatch &&
            closeMatch[1][0] === fenceChar &&
            closeMatch[1].length >= fenceLen
          ) {
            i += 1;
            break;
          }
          codeLines.push(lines[i]);
          i += 1;
        }
        blocks.push({
          type: "code",
          language,
          content: codeLines.join("\n"),
        });
        continue;
      }
    }

    // 2. Single-line display formula: $$ ... $$ or \[ ... \]
    if (trimmed.startsWith("$$") && trimmed.endsWith("$$") && trimmed.length > 4) {
      flushText();
      const body = trimmed.slice(2, -2).trim();
      if (body) {
        blocks.push({ type: "formula", content: body });
      }
      i += 1;
      continue;
    }
    if (trimmed.startsWith("\\[") && trimmed.endsWith("\\]") && trimmed.length > 4) {
      flushText();
      const body = trimmed.slice(2, -2).trim();
      if (body) {
        blocks.push({ type: "formula", content: body });
      }
      i += 1;
      continue;
    }

    // 3. Multi-line display formula starting with $$
    if (trimmed.startsWith("$$")) {
      flushText();
      const firstRest = trimmed.slice(2).trim();
      const formulaLines = firstRest ? [firstRest] : [];
      i += 1;
      while (i < lines.length) {
        const cur = lines[i];
        const closeIdx = cur.indexOf("$$");
        if (closeIdx !== -1) {
          const before = cur.slice(0, closeIdx).trim();
          if (before) formulaLines.push(before);
          i += 1;
          break;
        }
        formulaLines.push(cur);
        i += 1;
      }
      const body = formulaLines.join("\n").trim();
      if (body) {
        blocks.push({ type: "formula", content: body });
      }
      continue;
    }

    // 4. Multi-line display formula starting with \[
    if (trimmed.startsWith("\\[")) {
      flushText();
      const firstRest = trimmed.slice(2).trim();
      const formulaLines = firstRest ? [firstRest] : [];
      i += 1;
      while (i < lines.length) {
        const cur = lines[i];
        const closeIdx = cur.indexOf("\\]");
        if (closeIdx !== -1) {
          const before = cur.slice(0, closeIdx).trim();
          if (before) formulaLines.push(before);
          i += 1;
          break;
        }
        formulaLines.push(cur);
        i += 1;
      }
      const body = formulaLines.join("\n").trim();
      if (body) {
        blocks.push({ type: "formula", content: body });
      }
      continue;
    }

    // 5. LaTeX equation/align environment
    const envMatch = line.match(FORMULA_ENV_OPEN_RE);
    if (envMatch) {
      flushText();
      const envName = envMatch[1];
      const endToken = `\\end{${envName}}`;
      const formulaLines = [line];
      let hasEnd = line.includes(endToken);
      i += 1;
      while (!hasEnd && i < lines.length) {
        formulaLines.push(lines[i]);
        hasEnd = lines[i].includes(endToken);
        i += 1;
      }
      blocks.push({
        type: "formula",
        env: envName,
        content: formulaLines.join("\n").trim(),
      });
      continue;
    }

    textBuf.push(line);
    i += 1;
  }

  flushText();
  return blocks;
}

/* ==========================================================================
   Internal Helpers
   ========================================================================== */

const ORIGIN_FILTERS = [
  { value: "", label: "全部" },
  { value: "auto_distilled", label: "⚡ 自动严格蒸馏" },
  { value: "imported_file", label: "📄 导入文献/图表" },
  { value: "manual_note", label: "✍️ 手动卡片" },
];

const CATEGORY_FILTERS = [
  { value: "", label: "全部" },
  { value: "thesis", label: "🎓 Thesis" },
  { value: "research", label: "🔬 Research" },
  { value: "engineering_pitfall", label: "🛡️ 工程避坑" },
  { value: "architecture", label: "🏗️ 架构原理" },
  { value: "concept_idea", label: "💡 概念与构想" },
];

const MODALITY_FILTERS = [
  { value: "", label: "全部" },
  { value: "pdf", label: "PDF" },
  { value: "latex", label: "LaTeX" },
  { value: "markdown", label: "Markdown" },
  { value: "image", label: "Image" },
  { value: "code", label: "Code" },
];

const CATEGORY_FORM_OPTIONS = [
  { value: "research", label: "🔬 Research 科研" },
  { value: "thesis", label: "🎓 Thesis 论文" },
  { value: "engineering_pitfall", label: "🛡️ 工程避坑" },
  { value: "architecture", label: "🏗️ 架构原理" },
  { value: "concept", label: "💡 概念原理" },
  { value: "idea", label: "✨ 灵感构想" },
];

const TEXT_MODALITY_OPTIONS = [
  { value: "markdown", label: "📝 Markdown 笔记" },
  { value: "latex", label: "∑ LaTeX 公式 / 文献" },
  { value: "code", label: "</> Code 源码剖析" },
];

function parseCsvList(raw, maxLen = 32) {
  return String(raw || "")
    .split(/[,，\n]+/)
    .map((s) => s.trim())
    .filter(Boolean)
    .filter((v, idx, arr) => arr.indexOf(v) === idx)
    .slice(0, maxLen);
}

export const RELATED_MEMORY_PREFIXES = Object.freeze([
  "notebook:",
  "note:",
  "fact:",
  "self:",
  "entity:",
]);

export function parseRelatedMemoryIds(raw, maxLen = 32) {
  const items = Array.isArray(raw)
    ? raw
    : String(raw || "").split(/[,，\n\s]+/);
  const out = [];
  const seen = new Set();
  for (const entry of items) {
    const cleaned = String(entry || "").trim().slice(0, 160);
    const colonIdx = cleaned.indexOf(":");
    if (colonIdx <= 0) continue;
    const prefix = `${cleaned.slice(0, colonIdx).trim().toLowerCase()}:`;
    const suffix = cleaned.slice(colonIdx + 1).trim();
    if (!RELATED_MEMORY_PREFIXES.includes(prefix) || !suffix) continue;
    const normalized = `${prefix}${suffix}`;
    if (!seen.has(normalized)) {
      seen.add(normalized);
      out.push(normalized);
      if (out.length >= maxLen) break;
    }
  }
  return out;
}

export function splitQuickLinkTokens(raw) {
  const tokens = parseCsvList(raw, 32);
  const entities = [];
  const memoryIds = [];
  for (const tok of tokens) {
    const parsedMem = parseRelatedMemoryIds([tok], 1);
    if (parsedMem.length > 0) {
      memoryIds.push(parsedMem[0]);
    } else {
      entities.push(tok);
    }
  }
  return { entities, memoryIds };
}

export function mergeUniqueValues(
  existing,
  additions,
  { maxLen = 32, caseInsensitive = false } = {}
) {
  const out = [];
  const seen = new Set();
  const pushOne = (rawVal) => {
    const val = String(rawVal || "").trim();
    if (!val) return;
    const key = caseInsensitive ? val.toLowerCase() : val;
    if (seen.has(key) || out.length >= maxLen) return;
    seen.add(key);
    out.push(val);
  };
  if (Array.isArray(existing)) existing.forEach(pushOne);
  if (Array.isArray(additions)) additions.forEach(pushOne);
  return out;
}

export function pickPrimaryNotebookTarget(linkTargets) {
  const memories = Array.isArray(linkTargets?.memories) ? linkTargets.memories : [];
  const found = memories.find(
    (m) =>
      m &&
      typeof m.id === "string" &&
      (m.kind === "notebook" || m.id.toLowerCase().startsWith("notebook:"))
  );
  return found ? found.id : "notebook:main";
}

export function formatRelatedMemoryMeta(memoryId, targetMap = null) {
  const raw = String(memoryId || "").trim();
  const colonIdx = raw.indexOf(":");
  const prefix = colonIdx > 0 ? raw.slice(0, colonIdx).toLowerCase() : "";
  const suffix = colonIdx > 0 ? raw.slice(colonIdx + 1) : raw;
  const known = targetMap instanceof Map ? targetMap.get(raw) : null;
  const knownLabel = String(known?.label || "").trim();

  if (prefix === "notebook") {
    const labelText = knownLabel
      ? (knownLabel.startsWith("小本本") ? knownLabel : `小本本 · ${knownLabel}`)
      : (suffix === "main" ? "小本本" : `小本本 (${truncateText(suffix, 16)})`);
    return {
      id: raw,
      kind: "notebook",
      icon: "📓",
      prefixLabel: "小本本",
      displayLabel: `📓 ${labelText}`,
      badgeClass: "kv-badge-origin-distilled",
    };
  }
  if (prefix === "fact") {
    const labelText = knownLabel
      ? `事实 · ${truncateText(knownLabel, 24)}`
      : `事实 (${truncateText(suffix, 16)})`;
    return {
      id: raw,
      kind: "fact",
      icon: "✨",
      prefixLabel: "事实",
      displayLabel: `✨ ${labelText}`,
      badgeClass: "kv-badge-cat-research",
    };
  }
  if (prefix === "self") {
    const labelText = knownLabel
      ? `自身记忆 · ${truncateText(knownLabel, 24)}`
      : `自身记忆 (${truncateText(suffix, 16)})`;
    return {
      id: raw,
      kind: "self_fact",
      icon: "🟣",
      prefixLabel: "自身记忆",
      displayLabel: `🟣 ${labelText}`,
      badgeClass: "kv-badge-origin-manual",
    };
  }
  if (prefix === "note") {
    const labelText = knownLabel
      ? `笔记 · ${truncateText(knownLabel, 24)}`
      : `笔记 (${truncateText(suffix, 18)})`;
    return {
      id: raw,
      kind: "note",
      icon: "📝",
      prefixLabel: "笔记",
      displayLabel: `📝 ${labelText}`,
      badgeClass: "kv-badge-mod-markdown",
    };
  }
  if (prefix === "entity") {
    const labelText = knownLabel
      ? `实体 · ${truncateText(knownLabel, 24)}`
      : `实体 (${truncateText(suffix, 16)})`;
    return {
      id: raw,
      kind: "entity",
      icon: "✦",
      prefixLabel: "实体",
      displayLabel: `✦ ${labelText}`,
      badgeClass: "kv-badge-cat-architecture",
    };
  }
  return {
    id: raw,
    kind: "memory",
    icon: "🔗",
    prefixLabel: "记忆",
    displayLabel: `🔗 ${truncateText(knownLabel || raw, 26)}`,
    badgeClass: "",
  };
}

const CODE_UPLOAD_EXTENSIONS = [
  ".py",
  ".js",
  ".mjs",
  ".cjs",
  ".ts",
  ".tsx",
  ".jsx",
  ".rs",
  ".go",
  ".c",
  ".cpp",
  ".cc",
  ".h",
  ".hpp",
  ".java",
  ".sql",
  ".sh",
  ".bash",
  ".zsh",
  ".yaml",
  ".yml",
  ".json",
  ".toml",
  ".css",
];

const UPLOAD_ACCEPT_ATTR = [
  ".pdf",
  ".tex",
  ".bib",
  ".md",
  ".markdown",
  ".txt",
  ".png",
  ".jpg",
  ".jpeg",
  ".webp",
  ".svg",
  ...CODE_UPLOAD_EXTENSIONS,
].join(",");

function getDocId(item) {
  return String(item?.id || item?.doc_id || "").trim();
}

export function resolveKnowledgeSearchHit(hits, docId = null, chunkId = null) {
  const matches = docId ? hits.filter((hit) => getDocId(hit) === docId) : [];
  return matches.find((hit) => hit.chunk_id === chunkId) ?? matches[0] ?? hits[0] ?? null;
}

function docHasAsset(doc) {
  return Boolean(doc?.has_asset || doc?.meta?.has_asset);
}

function buildKnowledgeAssetUrl(docId) {
  const cleanId = String(docId || "").trim();
  if (!cleanId) return null;
  return `/api/knowledge/docs/${encodeURIComponent(cleanId)}/asset`;
}

function isRasterImageFile(name, mimeType = "") {
  const lower = String(name || "").toLowerCase();
  const mime = String(mimeType || "").toLowerCase();
  return (
    lower.endsWith(".png") ||
    lower.endsWith(".jpg") ||
    lower.endsWith(".jpeg") ||
    lower.endsWith(".webp") ||
    mime === "image/png" ||
    mime === "image/jpeg" ||
    mime === "image/webp"
  );
}

function inferModalityFromFilename(name, mimeType = "") {
  const lower = String(name || "").toLowerCase();
  const mime = String(mimeType || "").toLowerCase();
  if (lower.endsWith(".pdf") || mime === "application/pdf") return "pdf";
  if (lower.endsWith(".tex") || lower.endsWith(".bib")) return "latex";
  if (
    lower.endsWith(".png") ||
    lower.endsWith(".jpg") ||
    lower.endsWith(".jpeg") ||
    lower.endsWith(".webp") ||
    lower.endsWith(".svg") ||
    mime.startsWith("image/")
  ) {
    return "image";
  }
  if (CODE_UPLOAD_EXTENSIONS.some((ext) => lower.endsWith(ext))) {
    return "code";
  }
  return "markdown";
}

async function generateRasterThumbnailDataUrl(rawDataUrl) {
  if (typeof rawDataUrl !== "string" || !RASTER_DATA_URL_RE.test(rawDataUrl)) {
    return null;
  }
  if (typeof Image === "undefined" || typeof document === "undefined") {
    return null;
  }

  const img = new Image();
  const loaded = await new Promise((resolve) => {
    img.addEventListener("load", () => resolve(true), { once: true });
    img.addEventListener("error", () => resolve(false), { once: true });
    img.src = rawDataUrl;
  });
  if (!loaded) return null;

  const natW = img.naturalWidth || img.width || 0;
  const natH = img.naturalHeight || img.height || 0;
  if (natW <= 0 || natH <= 0) return null;

  const tryEncodeAtMaxEdge = (maxEdge, attempts) => {
    const scale = Math.min(1, maxEdge / Math.max(natW, natH));
    const targetW = Math.max(1, Math.round(natW * scale));
    const targetH = Math.max(1, Math.round(natH * scale));
    const canvas = document.createElement("canvas");
    canvas.width = targetW;
    canvas.height = targetH;
    const ctx = canvas.getContext("2d");
    if (!ctx) return null;
    ctx.drawImage(img, 0, 0, targetW, targetH);

    for (const [mime, quality] of attempts) {
      try {
        const candidate = canvas.toDataURL(mime, quality);
        if (
          candidate &&
          candidate.length <= MAX_CLIENT_THUMBNAIL_LENGTH &&
          sanitizePreviewDataUrl(candidate)
        ) {
          return candidate;
        }
      } catch {
        // Ignore unsupported encoder formats
      }
    }
    return null;
  };

  const primary = tryEncodeAtMaxEdge(THUMBNAIL_MAX_EDGE, [
    ["image/webp", 0.82],
    ["image/jpeg", 0.8],
    ["image/jpeg", 0.62],
  ]);
  if (primary) return primary;

  return tryEncodeAtMaxEdge(480, [
    ["image/webp", 0.72],
    ["image/jpeg", 0.62],
  ]);
}

function formatCoveragePct(rawCoverage) {
  const n = Number(rawCoverage);
  if (!Number.isFinite(n)) return "--";
  const ratio = n > 1 && n <= 100 ? n / 100 : n;
  return formatPct(Math.max(0, Math.min(1, ratio)), 1);
}

function normalizedCoverageRatio(rawCoverage) {
  const n = Number(rawCoverage);
  if (!Number.isFinite(n)) return 0;
  const ratio = n > 1 && n <= 100 ? n / 100 : n;
  return Math.max(0, Math.min(1, ratio));
}

function matchesCategoryFilter(itemCategory, filterValue) {
  if (!filterValue) return true;
  const cat = String(itemCategory || "").toLowerCase();
  if (filterValue === "concept_idea") {
    return cat === "concept" || cat === "idea";
  }
  return cat === filterValue;
}

function readFileAsBase64(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.addEventListener("load", () => {
      const result = String(reader.result || "");
      const commaIdx = result.indexOf(",");
      if (commaIdx === -1) {
        reject(new Error("无法读取文件内容"));
        return;
      }
      resolve({
        dataUrl: result,
        base64: result.slice(commaIdx + 1),
      });
    });
    reader.addEventListener("error", () => reject(new Error("读取本地文件失败")));
    reader.readAsDataURL(file);
  });
}

async function copyTextSafe(text, label = "内容") {
  const str = String(text || "");
  if (!str) return;
  try {
    if (navigator?.clipboard?.writeText) {
      await navigator.clipboard.writeText(str);
      showToast(`已复制${label}到剪贴板`, "ok", 2200);
      return;
    }
  } catch {
    // Fallback below
  }
  try {
    const ta = document.createElement("textarea");
    ta.value = str;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    document.execCommand("copy");
    document.body.removeChild(ta);
    showToast(`已复制${label}到剪贴板`, "ok", 2200);
  } catch {
    showToast(`复制${label}失败，请手动选中复制`, "warn", 2800);
  }
}

function apiPatch(api, path, body) {
  if (typeof api.patch === "function") return api.patch(path, body);
  return api.request(path, { method: "PATCH", body });
}

function apiDelete(api, path) {
  if (typeof api.delete === "function") return api.delete(path);
  return api.request(path, { method: "DELETE" });
}

/* ==========================================================================
   Zone K Knowledge Vault Studio Controller
   ========================================================================== */

export function createKnowledgeController({
  container = null,
  api,
  onOpenEvidence = null,
  onLocateInGalaxy = null,
  onDataMutated = null,
  onDocSelect = null,
} = {}) {
  const listReq = createLatestRequest();
  const detailReq = createLatestRequest();
  const searchReq = createLatestRequest();
  const distillReq = createLatestRequest();
  const linkTargetsReq = createLatestRequest();

  let resetSeq = 0;
  let uploadReadPromise = null;
  let linkSearchTimer = null;

  const state = {
    mounted: false,
    stats: null,
    docs: [],
    searchMode: false,
    searchQuery: "",
    searchElapsedMs: null,
    searchHits: [],
    filters: {
      origin: "",
      category: "",
      modality: "",
      tag: "",
      include_archived: false,
    },
    selectedDocId: null,
    selectedChunkId: null,
    activeChunkView: "auto", // "all" | chunk id | "auto"
    selectedDetail: null,
    ingestOpen: false,
    ingestTab: "upload",
    selectedUploadFile: null,
    selectedUploadB64: null,
    selectedUploadPreview: null,
    distillOpen: false,
    distillLoading: false,
    distillCommitting: false,
    distillLimit: 40,
    distillResult: null,
    deleteConfirmDocId: null,
    figureZoomed: false,
    linkTargets: null,
    linkTargetsLoaded: false,
    linkTargetMap: new Map(),
    linkSaving: false,
  };

  let rootEl = null;
  const refs = {};

  function resolveContainer() {
    if (container) return container;
    if (typeof document !== "undefined") {
      return document.getElementById("knowledge-content");
    }
    return null;
  }

  function notifyMutated() {
    if (typeof onDataMutated === "function") {
      onDataMutated();
    }
  }

  function notifyDocSelect(docId) {
    if (typeof onDocSelect === "function") {
      onDocSelect(docId || null);
    }
  }

  async function fetchLinkTargets(query = "", { updateDefaultCache = false } = {}) {
    if (!api || typeof api.get !== "function") return null;
    const req = linkTargetsReq.begin();
    const myResetSeq = resetSeq;
    try {
      const params = { limit: 30 };
      const cleanQ = String(query || "").trim();
      if (cleanQ) params.q = cleanQ;
      const data = await api.get("/api/knowledge/link-targets", params, {
        signal: req.signal,
      });
      if (req.isStale() || myResetSeq !== resetSeq) return null;
      if (!data || typeof data !== "object") return null;
      const normalized = {
        entities: Array.isArray(data.entities) ? data.entities : [],
        memories: Array.isArray(data.memories) ? data.memories : [],
      };
      if (updateDefaultCache || (!cleanQ && !state.linkTargetsLoaded)) {
        state.linkTargets = normalized;
        state.linkTargetsLoaded = true;
      }
      for (const mem of normalized.memories) {
        if (mem?.id) state.linkTargetMap.set(mem.id, mem);
      }
      for (const ent of normalized.entities) {
        if (ent?.id) {
          state.linkTargetMap.set(ent.id, {
            id: ent.id,
            kind: "entity",
            label: ent.name || ent.id,
          });
        }
      }
      return normalized;
    } catch {
      return null;
    }
  }

  async function saveDocLinks(docId, patchBody) {
    if (state.linkSaving || !docId) return false;
    const myResetSeq = resetSeq;
    state.linkSaving = true;
    try {
      const res = await apiPatch(api, `/api/knowledge/docs/${encodeURIComponent(docId)}`, patchBody);
      if (myResetSeq !== resetSeq) return false;
      const updatedDoc = res?.doc;
      if (state.selectedDetail?.doc && getDocId(state.selectedDetail.doc) === docId) {
        state.selectedDetail = {
          ...state.selectedDetail,
          doc: updatedDoc
            ? { ...state.selectedDetail.doc, ...updatedDoc }
            : { ...state.selectedDetail.doc, ...patchBody },
        };
      }
      if (updatedDoc) {
        state.docs = state.docs.map((item) =>
          getDocId(item) === docId ? { ...item, ...updatedDoc } : item
        );
        state.searchHits = state.searchHits.map((item) =>
          getDocId(item) === docId
            ? {
                ...item,
                entities: updatedDoc.entities ?? item.entities,
                related_memory_ids: updatedDoc.related_memory_ids ?? item.related_memory_ids,
              }
            : item
        );
      }
      showToast("已更新记忆关联", "ok", 2200);
      notifyMutated();
      renderReader();
      return true;
    } catch (err) {
      if (myResetSeq !== resetSeq) return false;
      showToast(`更新记忆关联失败：${err?.message || err}`, "error");
      return false;
    } finally {
      if (myResetSeq === resetSeq) {
        state.linkSaving = false;
      }
    }
  }

  /* ---------- Shell Construction (Pure DOM) ---------- */

  function ensureMounted() {
    const target = resolveContainer();
    if (!target) return false;
    if (state.mounted && rootEl && target.contains(rootEl)) {
      return true;
    }

    clear(target);
    rootEl = el("div", { className: "kv-shell" });

    // 1. Header Bar + Actions
    const distillBtn = el(
      "button",
      {
        type: "button",
        id: "kv-distill-btn",
        className: "btn btn-sm kv-btn-distill",
        title: "以宁缺毋滥门控扫描近期高价值对话并预览可沉淀知识卡片",
        onClick: () => runDistillPreview(),
      },
      makeIconSvg(
        [
          "M12 3l1.9 5.3L19 10l-5.1 1.7L12 17l-1.9-5.3L5 10l5.1-1.7L12 3z",
          "M19 15l.9 2.1L22 18l-2.1.9L19 21l-.9-2.1L16 18l2.1-.9L19 15z",
        ],
        14
      ),
      el("span", { text: "严格蒸馏近轮对话" })
    );

    const ingestToggleBtn = el(
      "button",
      {
        type: "button",
        id: "kv-ingest-toggle-btn",
        className: "btn btn-primary btn-sm",
        "aria-expanded": "false",
        onClick: () => toggleIngestDrawer(),
      },
      makeIconSvg(["M12 5v14", "M5 12h14"], 14),
      el("span", { text: "导入文献 / 图表 / 卡片" })
    );

    const refreshBtn = el(
      "button",
      {
        type: "button",
        id: "kv-refresh-btn",
        className: "btn btn-icon btn-sm",
        title: "刷新知识舱",
        "aria-label": "刷新知识舱",
        onClick: () => refresh(),
      },
      makeIconSvg(
        [
          "M21 12a9 9 0 1 1-9-9c2.52 0 4.93 1 6.74 2.74L21 8",
          "M21 3v5h-5",
        ],
        14
      )
    );

    const headerBar = el(
      "div",
      { className: "kv-header-bar" },
      el(
        "div",
        { className: "kv-header-title-wrap" },
        el(
          "div",
          { className: "flex items-center gap-2 flex-wrap" },
          el("span", { className: "badge kv-badge-zone", text: "ZONE K · 知识星环" }),
          el("h3", { className: "kv-title", text: "知识舱 · Knowledge Vault" })
        ),
        el("p", {
          className: "kv-subtitle",
          text: "独立加密外环档案库 · 严格自动蒸馏 + PDF / LaTeX / 图表多模态 768d 语义索引",
        })
      ),
      el("div", { className: "kv-header-actions" }, distillBtn, ingestToggleBtn, refreshBtn)
    );

    // 2. Telemetry KPI Ribbon
    const kpiGrid = el("div", { className: "kv-kpi-grid", id: "kv-kpi-grid" });

    // 3. Inline Strict Distill Preview Drawer
    const distillDrawer = el("div", {
      className: "kv-distill-drawer card",
      id: "kv-distill-drawer",
      hidden: true,
    });

    // 4. Collapsible Multimodal Ingestion Workbench
    const ingestDrawer = buildIngestDrawer();

    // 5. Hybrid Search & Faceted Filter Bar
    const controlsPanel = buildControlsPanel();

    // 6. Master-Detail Split Workspace
    const listHeaderTitle = el("span", { className: "kv-list-title", text: "知识条目" });
    const listHeaderMeta = el("span", { className: "text-xs muted mono", text: "--" });
    const listBody = el("div", {
      className: "kv-list-scroll",
      id: "kv-doc-list",
      role: "listbox",
      "aria-label": "知识舱条目列表",
    });
    const listPane = el(
      "div",
      { className: "kv-list-pane" },
      el("div", { className: "kv-list-head" }, listHeaderTitle, listHeaderMeta),
      listBody
    );

    const readerPane = el("div", {
      className: "kv-reader-pane",
      id: "kv-reader-pane",
      "aria-live": "polite",
    });

    const workspace = el("div", { className: "kv-workspace" }, listPane, readerPane);

    rootEl.appendChild(headerBar);
    rootEl.appendChild(kpiGrid);
    rootEl.appendChild(distillDrawer);
    rootEl.appendChild(ingestDrawer);
    rootEl.appendChild(controlsPanel);
    rootEl.appendChild(workspace);
    target.appendChild(rootEl);

    refs.distillBtn = distillBtn;
    refs.ingestToggleBtn = ingestToggleBtn;
    refs.refreshBtn = refreshBtn;
    refs.kpiGrid = kpiGrid;
    refs.distillDrawer = distillDrawer;
    refs.ingestDrawer = ingestDrawer;
    refs.listHeaderTitle = listHeaderTitle;
    refs.listHeaderMeta = listHeaderMeta;
    refs.listBody = listBody;
    refs.readerPane = readerPane;

    state.mounted = true;
    renderKpis();
    renderReaderEmpty();
    return true;
  }

  /* ---------- Ingestion Workbench Builder ---------- */

  function buildIngestDrawer() {
    const tabUploadBtn = el("button", {
      type: "button",
      className: "kv-ingest-tab active",
      role: "tab",
      "aria-selected": "true",
      text: "📄 文件拖拽导入",
      onClick: () => setIngestTab("upload"),
    });
    const tabTextBtn = el("button", {
      type: "button",
      className: "kv-ingest-tab",
      role: "tab",
      "aria-selected": "false",
      text: "✍️ 新建知识卡片",
      onClick: () => setIngestTab("text"),
    });
    const closeIngestBtn = el("button", {
      type: "button",
      className: "btn btn-icon btn-xs btn-ghost",
      "aria-label": "收起导入面板",
      text: "×",
      onClick: () => setIngestOpen(false),
    });

    // --- Tab 1: File Drag-and-Drop Upload ---
    const fileInput = el("input", {
      type: "file",
      id: "kv-file-input",
      className: "kv-hidden-file-input",
      accept: UPLOAD_ACCEPT_ATTR,
    });
    const fileStatusBox = el("div", { className: "kv-file-selected", hidden: true });

    const dropzone = el(
      "div",
      {
        className: "kv-dropzone",
        tabindex: "0",
        role: "button",
        "aria-label": "拖拽文件到此处或点击选择文件",
      },
      el(
        "div",
        { className: "kv-dropzone-icon", "aria-hidden": "true" },
        makeIconSvg(
          [
            "M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4",
            "M17 8l-5-5-5 5",
            "M12 3v12",
          ],
          24
        )
      ),
      el("div", {
        className: "kv-dropzone-title",
        text: "拖拽 PDF / LaTeX / BibTeX / Markdown / 图表 / 代码到此处，或点击选择文件",
      }),
      el("div", {
        className: "kv-dropzone-hint",
        text: "支持 .pdf .tex .bib .md .txt .png .jpg .jpeg .webp .svg 及常见源码文件（单文件 ≤ 15 MB · 自动切片与 768d 多模态向量化）",
      }),
      fileInput
    );

    const handleFileChosen = async (file) => {
      if (!file) return;
      if (file.size > MAX_UPLOAD_CLIENT_BYTES) {
        showToast(
          `文件体积 ${formatBytes(file.size)} 超过上限 (${formatBytes(MAX_UPLOAD_CLIENT_BYTES)})`,
          "error"
        );
        return;
      }
      state.selectedUploadFile = file;
      state.selectedUploadB64 = null;
      state.selectedUploadPreview = null;
      renderSelectedFilePreview();

      const myResetSeq = resetSeq;
      const readTask = (async () => {
        let readResult;
        try {
          readResult = await readFileAsBase64(file);
        } catch (err) {
          if (myResetSeq !== resetSeq || state.selectedUploadFile !== file) return;
          showToast(`读取本地文件失败：${err?.message || err}`, "error");
          return;
        }
        if (myResetSeq !== resetSeq || state.selectedUploadFile !== file) return;

        state.selectedUploadB64 = readResult.base64;

        const inferred = inferModalityFromFilename(file.name, file.type);
        if (inferred === "image") {
          const isRaster = isRasterImageFile(file.name, file.type);
          if (isRaster && readResult.dataUrl.length > MAX_CLIENT_THUMBNAIL_LENGTH) {
            try {
              const downscaled = await generateRasterThumbnailDataUrl(readResult.dataUrl);
              if (myResetSeq !== resetSeq || state.selectedUploadFile !== file) return;
              state.selectedUploadPreview = sanitizePreviewDataUrl(downscaled);
            } catch {
              if (myResetSeq !== resetSeq || state.selectedUploadFile !== file) return;
              state.selectedUploadPreview = null;
            }
          } else {
            state.selectedUploadPreview = sanitizePreviewDataUrl(readResult.dataUrl);
          }
        }
        if (myResetSeq !== resetSeq || state.selectedUploadFile !== file) return;
        renderSelectedFilePreview();
      })();

      uploadReadPromise = readTask;
      await readTask;
    };

    dropzone.addEventListener("click", (ev) => {
      if (ev.target === fileInput) return;
      fileInput.click();
    });
    dropzone.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter" || ev.key === " ") {
        ev.preventDefault();
        fileInput.click();
      }
    });
    dropzone.addEventListener("dragenter", (ev) => {
      ev.preventDefault();
      dropzone.classList.add("is-dragover");
    });
    dropzone.addEventListener("dragover", (ev) => {
      ev.preventDefault();
      dropzone.classList.add("is-dragover");
    });
    dropzone.addEventListener("dragleave", (ev) => {
      if (!dropzone.contains(ev.relatedTarget)) {
        dropzone.classList.remove("is-dragover");
      }
    });
    dropzone.addEventListener("drop", (ev) => {
      ev.preventDefault();
      dropzone.classList.remove("is-dragover");
      const file = ev.dataTransfer?.files?.[0];
      if (file) handleFileChosen(file);
    });
    fileInput.addEventListener("change", () => {
      const file = fileInput.files?.[0];
      if (file) handleFileChosen(file);
    });

    const uploadCategory = el(
      "select",
      { id: "kv-upload-category", className: "select" },
      ...CATEGORY_FORM_OPTIONS.map((opt) =>
        el("option", { value: opt.value, text: opt.label })
      )
    );
    const uploadTitle = el("input", {
      id: "kv-upload-title",
      type: "text",
      className: "input",
      placeholder: "留空自动提取文件名或文档标题",
    });
    const uploadTags = el("input", {
      id: "kv-upload-tags",
      type: "text",
      className: "input",
      placeholder: "逗号分隔，如: thesis, embedding, ablation",
    });
    const uploadEntities = el("input", {
      id: "kv-upload-entities",
      type: "text",
      className: "input",
      placeholder: "逗号分隔，如: 哈基米, BOISER, DX4600",
    });
    const uploadLinkNotebook = el("input", {
      id: "kv-upload-link-notebook",
      type: "checkbox",
    });
    const uploadRelatedMemories = el("input", {
      id: "kv-upload-related-memories",
      type: "text",
      className: "input mono",
      placeholder: "可选：节点 ID，如 notebook:main, fact:...",
    });
    const uploadCaption = el("textarea", {
      id: "kv-upload-caption",
      className: "input kv-textarea",
      rows: "2",
      placeholder: "可选：为图表/PDF 补充说明或核心结论，增强 768d 多模态语义召回...",
    });
    const uploadSubmitBtn = el("button", {
      type: "submit",
      id: "kv-upload-submit",
      className: "btn btn-primary btn-sm",
      text: "上传并构建 768d 索引",
    });

    const uploadForm = el(
      "form",
      { className: "kv-ingest-form", id: "kv-upload-form" },
      dropzone,
      fileStatusBox,
      el(
        "div",
        { className: "kv-form-grid-3" },
        el("div", { className: "field-group" }, el("label", { className: "field-label", for: "kv-upload-category", text: "知识分类" }), uploadCategory),
        el("div", { className: "field-group" }, el("label", { className: "field-label", for: "kv-upload-title", text: "自定义标题（可选）" }), uploadTitle),
        el("div", { className: "field-group" }, el("label", { className: "field-label", for: "kv-upload-tags", text: "标签（逗号分隔）" }), uploadTags)
      ),
      el(
        "div",
        { className: "kv-form-grid-2" },
        el(
          "div",
          { className: "field-group" },
          el("label", { className: "field-label", for: "kv-upload-entities", text: "关联实体（可选，逗号分隔）" }),
          uploadEntities
        ),
        el(
          "div",
          { className: "field-group" },
          el(
            "div",
            { className: "flex items-center justify-between gap-2 flex-wrap" },
            el("label", { className: "field-label", for: "kv-upload-related-memories", text: "关联记忆（可选，如快捷勾选小本本）" }),
            el(
              "label",
              { className: "check-toggle text-xs", for: "kv-upload-link-notebook" },
              uploadLinkNotebook,
              el("span", { text: "📓 关联小本本" })
            )
          ),
          uploadRelatedMemories
        )
      ),
      el(
        "div",
        { className: "field-group" },
        el("label", { className: "field-label", for: "kv-upload-caption", text: "图表说明 / 摘要附注（可选）" }),
        uploadCaption
      ),
      el(
        "div",
        { className: "kv-form-footer" },
        el("span", { className: "text-xs muted", text: "文件仅写入独立加密知识舱 (knowledge.sqlite3)，不污染内环个人记忆。" }),
        uploadSubmitBtn
      )
    );

    uploadForm.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const file = state.selectedUploadFile;
      if (!file) {
        showToast("请先选择或拖拽要导入的文件", "warn");
        return;
      }
      const myResetSeq = resetSeq;
      uploadSubmitBtn.disabled = true;
      uploadSubmitBtn.textContent = "正在解析并索引...";
      try {
        if (uploadReadPromise) {
          await uploadReadPromise;
        }
        if (myResetSeq !== resetSeq) return;
        if (state.selectedUploadFile !== file || !state.selectedUploadB64) {
          throw new Error("文件内容尚未读取完成，请重新选择文件");
        }
        let relatedIds = parseRelatedMemoryIds(uploadRelatedMemories.value);
        if (uploadLinkNotebook.checked) {
          if (!state.linkTargetsLoaded) {
            await fetchLinkTargets("", { updateDefaultCache: true });
            if (myResetSeq !== resetSeq) return;
          }
          relatedIds = mergeUniqueValues(
            [pickPrimaryNotebookTarget(state.linkTargets)],
            relatedIds,
            { maxLen: 32 }
          );
        }
        const payload = {
          filename: file.name,
          content_b64: state.selectedUploadB64,
          category: uploadCategory.value || "research",
          tags: parseCsvList(uploadTags.value),
          entities: parseCsvList(uploadEntities.value),
          related_memory_ids: relatedIds,
        };
        if (file.type) payload.mime_type = file.type;
        if (uploadTitle.value.trim()) payload.title = uploadTitle.value.trim();
        if (uploadCaption.value.trim()) payload.caption = uploadCaption.value.trim();
        const previewDataUrl = sanitizePreviewDataUrl(state.selectedUploadPreview);
        if (previewDataUrl && previewDataUrl.length <= MAX_UPLOAD_PREVIEW_LENGTH) {
          payload.preview_data_url = previewDataUrl;
        }

        const res = await api.post("/api/knowledge/upload", payload);
        if (myResetSeq !== resetSeq) return;
        const createdDoc = res?.doc;
        const chunksCreated = res?.chunks_created ?? createdDoc?.chunk_count ?? 1;
        showToast(
          `已导入《${createdDoc?.title || file.name}》（生成 ${chunksCreated} 个切片）`,
          "ok"
        );
        // Reset form
        state.selectedUploadFile = null;
        state.selectedUploadB64 = null;
        state.selectedUploadPreview = null;
        uploadReadPromise = null;
        fileInput.value = "";
        uploadTitle.value = "";
        uploadTags.value = "";
        uploadEntities.value = "";
        uploadRelatedMemories.value = "";
        uploadLinkNotebook.checked = false;
        uploadCaption.value = "";
        renderSelectedFilePreview();
        setIngestOpen(false);
        notifyMutated();
        const newDocId = getDocId(createdDoc);
        await load(newDocId || null);
      } catch (err) {
        if (myResetSeq !== resetSeq) return;
        showToast(`文件导入失败：${err?.message || err}`, "error");
      } finally {
        if (myResetSeq === resetSeq && uploadSubmitBtn.isConnected) {
          uploadSubmitBtn.disabled = false;
          uploadSubmitBtn.textContent = "上传并构建 768d 索引";
        }
      }
    });

    // --- Tab 2: New Knowledge Card ---
    const textTitle = el("input", {
      id: "kv-card-title",
      type: "text",
      className: "input",
      required: true,
      placeholder: "例如：gemini-embedding-2 非对称前缀实测结论",
    });
    const textCategory = el(
      "select",
      { id: "kv-card-category", className: "select" },
      ...CATEGORY_FORM_OPTIONS.map((opt) =>
        el("option", { value: opt.value, text: opt.label })
      )
    );
    const textModality = el(
      "select",
      { id: "kv-card-modality", className: "select" },
      ...TEXT_MODALITY_OPTIONS.map((opt) =>
        el("option", { value: opt.value, text: opt.label })
      )
    );
    const textTags = el("input", {
      id: "kv-card-tags",
      type: "text",
      className: "input",
      placeholder: "如: architecture, sqlite, rrf",
    });
    const textSourceUri = el("input", {
      id: "kv-card-source-uri",
      type: "text",
      className: "input mono",
      placeholder: "可选：docs/spec.md 或 arxiv:2401.00001",
    });
    const textEntities = el("input", {
      id: "kv-card-entities",
      type: "text",
      className: "input",
      placeholder: "可选：关联实体名（逗号分隔，自动连线星图实体）",
    });
    const textLinkNotebook = el("input", {
      id: "kv-card-link-notebook",
      type: "checkbox",
    });
    const textBody = el("textarea", {
      id: "kv-card-body",
      className: "input kv-textarea kv-textarea-lg",
      rows: "6",
      required: true,
      placeholder: "输入高密度原理、避坑复盘或论文笔记（支持 Markdown、```code``` 代码块与 $$ LaTeX $$ 数学公式）...",
    });
    const textSubmitBtn = el("button", {
      type: "submit",
      id: "kv-card-submit",
      className: "btn btn-primary btn-sm",
      text: "存入知识舱并向量化",
    });

    const textForm = el(
      "form",
      { className: "kv-ingest-form", id: "kv-card-form", hidden: true },
      el(
        "div",
        { className: "field-group" },
        el("label", { className: "field-label", for: "kv-card-title", text: "知识卡片标题 *" }),
        textTitle
      ),
      el(
        "div",
        { className: "kv-form-grid-3" },
        el("div", { className: "field-group" }, el("label", { className: "field-label", for: "kv-card-category", text: "知识分类" }), textCategory),
        el("div", { className: "field-group" }, el("label", { className: "field-label", for: "kv-card-modality", text: "模态格式" }), textModality),
        el("div", { className: "field-group" }, el("label", { className: "field-label", for: "kv-card-tags", text: "标签（逗号分隔）" }), textTags)
      ),
      el(
        "div",
        { className: "kv-form-grid-2" },
        el("div", { className: "field-group" }, el("label", { className: "field-label", for: "kv-card-source-uri", text: "来源路径 / URI（可选）" }), textSourceUri),
        el(
          "div",
          { className: "field-group" },
          el(
            "div",
            { className: "flex items-center justify-between gap-2 flex-wrap" },
            el("label", { className: "field-label", for: "kv-card-entities", text: "关联实体（可选）" }),
            el(
              "label",
              { className: "check-toggle text-xs", for: "kv-card-link-notebook" },
              textLinkNotebook,
              el("span", { text: "📓 关联小本本" })
            )
          ),
          textEntities
        )
      ),
      el(
        "div",
        { className: "field-group" },
        el("label", { className: "field-label", for: "kv-card-body", text: "正文内容 *" }),
        textBody
      ),
      el(
        "div",
        { className: "kv-form-footer" },
        el("span", { className: "text-xs muted", text: "支持标题自动切片、公式提取与 768d 语义索引。" }),
        textSubmitBtn
      )
    );

    textForm.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const title = textTitle.value.trim();
      const content = textBody.value.trim();
      if (!title || !content) {
        showToast("请填写标题与正文内容", "warn");
        return;
      }
      const myResetSeq = resetSeq;
      textSubmitBtn.disabled = true;
      textSubmitBtn.textContent = "正在写入知识舱...";
      try {
        let relatedIds = [];
        if (textLinkNotebook.checked) {
          if (!state.linkTargetsLoaded) {
            await fetchLinkTargets("", { updateDefaultCache: true });
            if (myResetSeq !== resetSeq) return;
          }
          relatedIds = [pickPrimaryNotebookTarget(state.linkTargets)];
        }
        const payload = {
          title,
          content,
          category: textCategory.value || "research",
          modality: textModality.value || "markdown",
          tags: parseCsvList(textTags.value),
          entities: parseCsvList(textEntities.value),
          related_memory_ids: relatedIds,
        };
        if (textSourceUri.value.trim()) {
          payload.source_uri = textSourceUri.value.trim();
        }
        const res = await api.post("/api/knowledge/ingest-text", payload);
        if (myResetSeq !== resetSeq) return;
        const createdDoc = res?.doc;
        const chunksCreated = res?.chunks_created ?? createdDoc?.chunk_count ?? 1;
        showToast(`已创建知识卡片《${createdDoc?.title || title}》（${chunksCreated} 切片）`, "ok");
        textTitle.value = "";
        textBody.value = "";
        textTags.value = "";
        textEntities.value = "";
        textLinkNotebook.checked = false;
        textSourceUri.value = "";
        setIngestOpen(false);
        notifyMutated();
        const newDocId = getDocId(createdDoc);
        await load(newDocId || null);
      } catch (err) {
        if (myResetSeq !== resetSeq) return;
        showToast(`创建卡片失败：${err?.message || err}`, "error");
      } finally {
        if (myResetSeq === resetSeq && textSubmitBtn.isConnected) {
          textSubmitBtn.disabled = false;
          textSubmitBtn.textContent = "存入知识舱并向量化";
        }
      }
    });

    refs.tabUploadBtn = tabUploadBtn;
    refs.tabTextBtn = tabTextBtn;
    refs.uploadForm = uploadForm;
    refs.textForm = textForm;
    refs.fileStatusBox = fileStatusBox;
    refs.fileInput = fileInput;
    refs.textTitle = textTitle;

    return el(
      "div",
      { className: "kv-ingest-drawer card", id: "kv-ingest-drawer", hidden: true },
      el(
        "div",
        { className: "kv-ingest-head" },
        el("div", { className: "kv-ingest-tabs", role: "tablist" }, tabUploadBtn, tabTextBtn),
        closeIngestBtn
      ),
      uploadForm,
      textForm
    );
  }

  function renderSelectedFilePreview() {
    const box = refs.fileStatusBox;
    if (!box) return;
    clear(box);
    const file = state.selectedUploadFile;
    if (!file) {
      box.hidden = true;
      return;
    }
    box.hidden = false;
    const mod = formatModalityMeta(inferModalityFromFilename(file.name, file.type));
    const thumbUrl = sanitizePreviewDataUrl(state.selectedUploadPreview);

    if (thumbUrl) {
      const img = el("img", {
        className: "kv-upload-thumb",
        alt: file.name,
      });
      img.src = thumbUrl;
      box.appendChild(img);
    }

    box.appendChild(
      el(
        "div",
        { className: "kv-file-selected-meta" },
        el(
          "div",
          { className: "flex items-center gap-2 flex-wrap" },
          badge(`${mod.icon} ${mod.shortLabel}`, mod.badgeClass),
          el("strong", { className: "text-sm truncate", text: file.name })
        ),
        el("div", {
          className: "text-xs muted mono",
          text: `${formatBytes(file.size)}${file.type ? ` · ${file.type}` : ""}`,
        })
      )
    );

    box.appendChild(
      el("button", {
        type: "button",
        className: "btn btn-ghost btn-xs",
        text: "移除",
        onClick: () => {
          state.selectedUploadFile = null;
          state.selectedUploadB64 = null;
          state.selectedUploadPreview = null;
          uploadReadPromise = null;
          if (refs.fileInput) refs.fileInput.value = "";
          renderSelectedFilePreview();
        },
      })
    );
  }

  /* ---------- Search & Faceted Filter Bar ---------- */

  function buildControlsPanel() {
    const searchInput = el("input", {
      id: "kv-search-input",
      type: "text",
      className: "input kv-search-input",
      placeholder: "语义 + 词法混合检索知识舱（输入概念、公式关键词、报错码或论文作者）...",
      "aria-label": "混合检索知识舱",
    });

    const clearSearchBtn = el("button", {
      type: "button",
      id: "kv-search-clear",
      className: "btn btn-ghost btn-sm",
      hidden: true,
      text: "清除",
      onClick: () => clearSearch(),
    });

    const searchBtn = el(
      "button",
      { type: "submit", id: "kv-search-submit", className: "btn btn-primary btn-sm" },
      makeIconSvg(["M11 3a8 8 0 1 0 0 16 8 8 0 1 0 0-16z", "M21 21l-4.35-4.35"], 14),
      el("span", { text: "混合检索" })
    );

    const searchForm = el(
      "form",
      { className: "kv-search-row", id: "kv-search-form" },
      searchInput,
      clearSearchBtn,
      searchBtn
    );

    searchInput.addEventListener("input", () => {
      clearSearchBtn.hidden = !searchInput.value.trim() && !state.searchMode;
    });

    searchForm.addEventListener("submit", (ev) => {
      ev.preventDefault();
      const q = searchInput.value.trim();
      if (!q) {
        clearSearch();
        return;
      }
      runHybridSearch(q);
    });

    const searchBanner = el("div", {
      className: "kv-search-banner",
      id: "kv-search-banner",
      hidden: true,
    });

    const originGroup = el("div", { className: "kv-facet-pills", role: "group", "aria-label": "按来源筛选" });
    const categoryGroup = el("div", { className: "kv-facet-pills", role: "group", "aria-label": "按分类筛选" });
    const modalityGroup = el("div", { className: "kv-facet-pills", role: "group", "aria-label": "按模态筛选" });
    const activeTagWrap = el("div", { className: "kv-active-tag-wrap", hidden: true });

    const archiveCheck = el("input", {
      type: "checkbox",
      id: "kv-include-archived",
    });
    archiveCheck.addEventListener("change", () => {
      state.filters.include_archived = Boolean(archiveCheck.checked);
      if (state.searchMode && state.searchQuery) {
        runHybridSearch(state.searchQuery);
      } else {
        fetchDocsList();
      }
    });

    refs.searchInput = searchInput;
    refs.clearSearchBtn = clearSearchBtn;
    refs.searchBtn = searchBtn;
    refs.searchBanner = searchBanner;
    refs.originGroup = originGroup;
    refs.categoryGroup = categoryGroup;
    refs.modalityGroup = modalityGroup;
    refs.activeTagWrap = activeTagWrap;
    refs.archiveCheck = archiveCheck;

    renderFacetPills();

    return el(
      "div",
      { className: "kv-controls-panel card card-compact" },
      searchForm,
      searchBanner,
      el(
        "div",
        { className: "kv-facets" },
        el(
          "div",
          { className: "kv-facet-row kv-facet-row-top" },
          el("span", { className: "kv-facet-label", text: "来源" }),
          originGroup,
          el(
            "label",
            { className: "check-toggle kv-archive-toggle", for: "kv-include-archived" },
            archiveCheck,
            el("span", { text: "含已归档" })
          )
        ),
        el(
          "div",
          { className: "kv-facet-row" },
          el("span", { className: "kv-facet-label", text: "分类" }),
          categoryGroup
        ),
        el(
          "div",
          { className: "kv-facet-row" },
          el("span", { className: "kv-facet-label", text: "模态" }),
          modalityGroup,
          activeTagWrap
        )
      )
    );
  }

  function renderFacetPills() {
    const buildRow = (containerNode, options, activeVal, onSelect) => {
      if (!containerNode) return;
      clear(containerNode);
      for (const opt of options) {
        const isActive = activeVal === opt.value;
        containerNode.appendChild(
          el("button", {
            type: "button",
            className: `kv-facet-pill${isActive ? " active" : ""}`,
            "aria-pressed": String(isActive),
            text: opt.label,
            onClick: () => onSelect(opt.value),
          })
        );
      }
    };

    buildRow(refs.originGroup, ORIGIN_FILTERS, state.filters.origin, (val) => {
      state.filters.origin = val;
      renderFacetPills();
      reloadAfterFilterChange();
    });
    buildRow(refs.categoryGroup, CATEGORY_FILTERS, state.filters.category, (val) => {
      state.filters.category = val;
      renderFacetPills();
      reloadAfterFilterChange();
    });
    buildRow(refs.modalityGroup, MODALITY_FILTERS, state.filters.modality, (val) => {
      state.filters.modality = val;
      renderFacetPills();
      reloadAfterFilterChange();
    });

    if (refs.activeTagWrap) {
      clear(refs.activeTagWrap);
      if (state.filters.tag) {
        refs.activeTagWrap.hidden = false;
        refs.activeTagWrap.appendChild(
          el(
            "button",
            {
              type: "button",
              className: "kv-active-tag-chip",
              title: "点击移除标签筛选",
              onClick: () => {
                state.filters.tag = "";
                renderFacetPills();
                reloadAfterFilterChange();
              },
            },
            el("span", { text: `#${state.filters.tag}` }),
            el("span", { className: "kv-chip-x", text: "×" })
          )
        );
      } else {
        refs.activeTagWrap.hidden = true;
      }
    }
  }

  function reloadAfterFilterChange() {
    if (state.searchMode && state.searchQuery) {
      runHybridSearch(state.searchQuery);
    } else {
      fetchDocsList();
    }
  }

  /* ---------- KPI Telemetry Ribbon ---------- */

  function renderKpis() {
    if (!refs.kpiGrid) return;
    clear(refs.kpiGrid);
    const s = state.stats || {};
    const byOrigin = s.by_origin || {};
    const byMod = s.by_modality || {};

    const totalDocs = s.total_docs ?? state.docs.length ?? 0;
    const totalChunks = s.total_chunks ?? 0;
    const distilledCount = byOrigin.auto_distilled ?? 0;
    const manualCount = byOrigin.manual_note ?? 0;
    const importedCount = byOrigin.imported_file ?? 0;
    const pdfCount = byMod.pdf ?? 0;
    const latexCount = byMod.latex ?? 0;
    const imageCount = byMod.image ?? 0;
    const covRatio = normalizedCoverageRatio(s.vector_coverage);
    const covLabel = s.vector_coverage !== undefined && s.vector_coverage !== null
      ? formatCoveragePct(s.vector_coverage)
      : "--";

    const card1 = el(
      "div",
      { className: "kpi-card kv-kpi-card kv-kpi-total" },
      el("div", { className: "kpi-label" }, el("span", { text: "总知识条目" }), badge("Zone K", "badge-accent")),
      el("div", { className: "kpi-value mono", text: formatInt(totalDocs) }),
      el("div", { className: "kpi-meta", text: `索引切片 ${formatInt(totalChunks)} 段` })
    );

    const card2 = el(
      "div",
      { className: "kpi-card kv-kpi-card kv-kpi-distilled" },
      el("div", { className: "kpi-label" }, el("span", { text: "严格自动蒸馏卡" }), badge("Strict", "kv-badge-origin-distilled")),
      el("div", { className: "kpi-value mono", text: formatInt(distilledCount) }),
      el("div", { className: "kpi-meta", text: `手动卡片 ${formatInt(manualCount)} 条` })
    );

    const card3 = el(
      "div",
      { className: "kpi-card kv-kpi-card kv-kpi-imported" },
      el("div", { className: "kpi-label" }, el("span", { text: "多模态文献 & 图表" }), badge("Multimodal", "kv-badge-mod-image")),
      el("div", { className: "kpi-value mono", text: formatInt(importedCount) }),
      el("div", {
        className: "kpi-meta mono",
        text: `PDF ${formatInt(pdfCount)} · LaTeX ${formatInt(latexCount)} · 图表 ${formatInt(imageCount)}`,
      })
    );

    const covTrack = el(
      "div",
      { className: "progress-track kv-cov-track" },
      el("div", {
        className: "progress-seg seg-graph",
        style: { width: `${Math.round(covRatio * 100)}%` },
      })
    );

    const card4 = el(
      "div",
      { className: `kpi-card kv-kpi-card ${covRatio >= 0.9 ? "metric-good" : "metric-warn"}` },
      el("div", { className: "kpi-label" }, el("span", { text: "768d 向量覆盖率" }), badge("emb-2", "badge-ok")),
      el("div", { className: "kpi-value mono", text: covLabel }),
      covTrack
    );

    refs.kpiGrid.appendChild(card1);
    refs.kpiGrid.appendChild(card2);
    refs.kpiGrid.appendChild(card3);
    refs.kpiGrid.appendChild(card4);
  }

  /* ---------- Strict Auto-Distillation Preview & Commit ---------- */

  function syncDistillButtonState() {
    if (refs.distillBtn) {
      refs.distillBtn.disabled = Boolean(state.distillLoading || state.distillCommitting);
    }
  }

  async function runDistillPreview(limitOverride = null) {
    if (state.distillCommitting) return;
    if (limitOverride !== null) {
      state.distillLimit = limitOverride;
    }
    const req = distillReq.begin();
    const myResetSeq = resetSeq;
    state.distillOpen = true;
    state.distillLoading = true;
    state.distillResult = null;
    syncDistillButtonState();
    renderDistillDrawer();

    try {
      const res = await api.post(
        "/api/knowledge/distill",
        {
          limit: state.distillLimit,
          dry_run: true,
        },
        { signal: req.signal }
      );
      if (req.isStale() || myResetSeq !== resetSeq) return;
      state.distillResult = res;
    } catch (err) {
      if (req.isStale() || myResetSeq !== resetSeq || isAbortError(err)) return;
      state.distillResult = { error: err?.message || String(err) };
    } finally {
      if (!req.isStale() && myResetSeq === resetSeq) {
        state.distillLoading = false;
        syncDistillButtonState();
        renderDistillDrawer();
      }
    }
  }

  async function commitDistill() {
    if (state.distillCommitting || state.distillLoading) return;
    distillReq.cancel();
    const myResetSeq = resetSeq;
    state.distillLoading = true;
    state.distillCommitting = true;
    syncDistillButtonState();
    renderDistillDrawer();
    try {
      const res = await api.post("/api/knowledge/distill", {
        limit: state.distillLimit,
        dry_run: false,
      });
      if (myResetSeq !== resetSeq) return;
      const accepted = res?.accepted ?? res?.cards?.length ?? 0;
      const rejected = res?.rejected ?? 0;
      showToast(
        `严格蒸馏完成：写入 ${accepted} 张知识卡，门控拦截 ${rejected} 条低密度对话`,
        accepted > 0 ? "ok" : "info"
      );
      state.distillOpen = false;
      state.distillLoading = false;
      state.distillCommitting = false;
      state.distillResult = null;
      syncDistillButtonState();
      renderDistillDrawer();
      notifyMutated();
      const firstId = getDocId(res?.cards?.[0]);
      await load(firstId || null);
    } catch (err) {
      if (myResetSeq !== resetSeq) return;
      showToast(`严格蒸馏提交失败：${err?.message || err}`, "error");
      state.distillLoading = false;
      state.distillCommitting = false;
      syncDistillButtonState();
      renderDistillDrawer();
    }
  }

  function renderDistillDrawer() {
    const drawer = refs.distillDrawer;
    if (!drawer) return;
    drawer.hidden = !state.distillOpen;
    if (!state.distillOpen) return;
    clear(drawer);

    const distillBusy = Boolean(state.distillLoading || state.distillCommitting);
    const limitSelect = el(
      "select",
      {
        className: "select kv-distill-limit",
        "aria-label": "扫描近轮原话数量",
        disabled: distillBusy,
        onChange: (ev) => {
          const val = Number.parseInt(ev.target.value, 10);
          if (Number.isFinite(val)) runDistillPreview(val);
        },
      },
      ...[20, 40, 80].map((n) => {
        const opt = el("option", { value: String(n), text: `扫描近 ${n} 轮` });
        if (state.distillLimit === n) opt.selected = true;
        return opt;
      })
    );

    const header = el(
      "div",
      { className: "kv-distill-head" },
      el(
        "div",
        { className: "flex items-center gap-2 flex-wrap" },
        badge("STRICT 宁缺毋滥门控", "kv-badge-origin-distilled"),
        el("strong", { className: "text-sm", text: "近轮对话严格蒸馏预览 (Dry-Run)" })
      ),
      el(
        "div",
        { className: "flex items-center gap-2" },
        limitSelect,
        el("button", {
          type: "button",
          className: "btn btn-icon btn-xs btn-ghost",
          "aria-label": "关闭蒸馏预览",
          disabled: state.distillCommitting,
          text: "×",
          onClick: () => {
            if (state.distillCommitting) return;
            distillReq.cancel();
            state.distillOpen = false;
            state.distillLoading = false;
            syncDistillButtonState();
            renderDistillDrawer();
          },
        })
      )
    );
    drawer.appendChild(header);

    if (state.distillLoading) {
      drawer.appendChild(
        el(
          "div",
          { className: "loading-box kv-distill-loading" },
          el("span", { className: "spinner" }),
          el("span", {
            text: state.distillCommitting
              ? "正在写入严格蒸馏卡片并构建 768d 语义索引..."
              : "正在按严格高信噪比门控评估近期原话，过滤日常寒暄与临时修补...",
          })
        )
      );
      return;
    }

    const res = state.distillResult;
    if (!res) return;

    if (res.error) {
      drawer.appendChild(
        el(
          "div",
          { className: "alert alert-error mt-2 items-center justify-between flex-wrap" },
          el("span", { text: `严格蒸馏预览失败：${res.error}` }),
          el("button", {
            type: "button",
            className: "btn btn-xs",
            text: "重试",
            onClick: () => runDistillPreview(),
          })
        )
      );
      return;
    }

    const scanned = res.scanned_events ?? 0;
    const accepted = res.accepted ?? (Array.isArray(res.cards) ? res.cards.length : 0);
    const rejected = res.rejected ?? 0;
    const cards = Array.isArray(res.cards) ? res.cards : [];

    // Strict Gate Telemetry Strip
    drawer.appendChild(
      el(
        "div",
        { className: "kv-distill-stats" },
        badge(`扫描原话: ${formatInt(scanned)}`, "badge-mono"),
        badge(`✅ 通过严格门控: ${formatInt(accepted)}`, "badge-ok badge-mono"),
        badge(`🛡️ 门控拦截/去重: ${formatInt(rejected)}`, "badge-warn badge-mono"),
        res.mode ? badge(`mode: ${res.mode}`, "badge-mono") : null
      )
    );

    if (cards.length === 0) {
      drawer.appendChild(
        el(
          "div",
          { className: "kv-distill-empty" },
          el("span", {
            text: "本窗口内未发现满足「高密度可复用知识」标准的新候选卡片（已自动拦截日常对话与重复条目，保护知识舱信噪比）。",
          })
        )
      );
      return;
    }

    const previewList = el("div", { className: "kv-distill-cards" });
    for (const card of cards) {
      const cat = formatCategoryMeta(card.category);
      const eids = Array.isArray(card.evidence_event_ids) ? card.evidence_event_ids : [];
      const tags = Array.isArray(card.tags) ? card.tags : [];
      previewList.appendChild(
        el(
          "div",
          { className: "kv-distill-card" },
          el(
            "div",
            { className: "flex items-center justify-between gap-2 flex-wrap" },
            el(
              "div",
              { className: "flex items-center gap-2 flex-wrap" },
              badge(cat.label, cat.badgeClass),
              el("strong", { className: "text-sm", text: card.title || "未命名候选卡片" })
            ),
            eids.length > 0
              ? badge(`证据 ${eids.length} 条`, "badge-accent badge-mono")
              : null
          ),
          card.summary || card.content
            ? el("p", {
                className: "kv-distill-summary",
                text: truncateText(card.summary || card.content, 200),
              })
            : null,
          tags.length > 0
            ? el(
                "div",
                { className: "flex flex-wrap gap-1 mt-1" },
                ...tags.slice(0, 6).map((t) => badge(`#${t}`, "badge-mono"))
              )
            : null
        )
      );
    }
    drawer.appendChild(previewList);

    drawer.appendChild(
      el(
        "div",
        { className: "kv-distill-actions" },
        el("span", {
          className: "text-xs muted",
          text: "确认写入后将自动切分、768d 向量化，并投射到外环星环图书馆。",
        }),
        el(
          "div",
          { className: "flex items-center gap-2" },
          el("button", {
            type: "button",
            className: "btn btn-sm btn-ghost",
            text: "取消",
            onClick: () => {
              state.distillOpen = false;
              renderDistillDrawer();
            },
          }),
          el("button", {
            type: "button",
            id: "kv-distill-commit-btn",
            className: "btn btn-primary btn-sm",
            text: `确认写入知识舱 (${cards.length} 张)`,
            onClick: () => commitDistill(),
          })
        )
      )
    );
  }

  /* ---------- Data Fetching: Docs List & Hybrid Search ---------- */

  function buildDocsListQueryParams() {
    const params = {
      include_archived: state.filters.include_archived ? "true" : "false",
      limit: 100,
    };
    if (state.filters.origin) params.origin = state.filters.origin;
    if (state.filters.category && state.filters.category !== "concept_idea") {
      params.category = state.filters.category;
    }
    if (state.filters.modality) params.modality = state.filters.modality;
    if (state.filters.tag) params.tag = state.filters.tag;
    return params;
  }

  async function syncListWithoutReselect() {
    if (!ensureMounted()) return;
    searchReq.cancel();
    const req = listReq.begin();
    try {
      const data = await api.get("/api/knowledge/docs", buildDocsListQueryParams(), {
        signal: req.signal,
      });
      if (req.isStale()) return;
      state.stats = data?.stats || state.stats;
      let items = Array.isArray(data?.items) ? data.items : [];
      if (state.filters.category === "concept_idea") {
        items = items.filter((item) => matchesCategoryFilter(item.category, "concept_idea"));
      }
      state.docs = items;
      renderKpis();
      renderList();
      highlightSelectedCard();
    } catch (err) {
      if (req.isStale() || isAbortError(err)) return;
    }
  }

  async function fetchDocsList({
    selectAfter = null,
    keepSelection = true,
    notifySelection = true,
  } = {}) {
    if (!ensureMounted()) return;
    searchReq.cancel();
    const req = listReq.begin();
    state.searchMode = false;
    renderSearchBanner();

    if (refs.listBody) {
      clear(refs.listBody);
      refs.listBody.appendChild(
        el(
          "div",
          { className: "loading-box" },
          el("span", { className: "spinner" }),
          el("span", { text: "正在加载知识舱条目..." })
        )
      );
    }

    try {
      const data = await api.get("/api/knowledge/docs", buildDocsListQueryParams(), {
        signal: req.signal,
      });
      if (req.isStale()) return;

      state.stats = data?.stats || state.stats;
      let items = Array.isArray(data?.items) ? data.items : [];
      if (state.filters.category === "concept_idea") {
        items = items.filter((item) => matchesCategoryFilter(item.category, "concept_idea"));
      }
      state.docs = items;

      renderKpis();
      renderList();

      const targetDocId =
        selectAfter ||
        (keepSelection && state.selectedDocId && items.some((d) => getDocId(d) === state.selectedDocId)
          ? state.selectedDocId
          : null) ||
        (items.length > 0 ? getDocId(items[0]) : null);

      if (targetDocId) {
        await selectDoc(targetDocId, {
          notify: notifySelection,
          skipListSync: true,
        });
      } else {
        detailReq.cancel();
        state.selectedDocId = null;
        state.selectedChunkId = null;
        state.selectedDetail = null;
        notifyDocSelect(null);
        renderReaderEmpty();
      }
    } catch (err) {
      if (req.isStale() || isAbortError(err)) return;
      if (refs.listBody) {
        clear(refs.listBody);
        refs.listBody.appendChild(
          el(
            "div",
            { className: "alert alert-error flex-col gap-2" },
            el("span", { text: `加载知识舱失败：${err?.message || err}` }),
            el("button", {
              type: "button",
              className: "btn btn-xs",
              text: "重试",
              onClick: () => fetchDocsList({ selectAfter, keepSelection, notifySelection }),
            })
          )
        );
      }
    }
  }

  async function runHybridSearch(queryText, { keepSelection = false, notifySelection = true } = {}) {
    if (!ensureMounted()) return;
    const q = String(queryText || "").trim();
    if (!q) {
      clearSearch();
      return;
    }

    listReq.cancel();
    const req = searchReq.begin();
    state.searchMode = true;
    state.searchQuery = q;
    state.searchElapsedMs = null;
    if (refs.clearSearchBtn) refs.clearSearchBtn.hidden = false;
    renderSearchBanner();

    if (refs.listBody) {
      clear(refs.listBody);
      refs.listBody.appendChild(
        el(
          "div",
          { className: "loading-box" },
          el("span", { className: "spinner" }),
          el("span", { text: `正在混合检索 “${truncateText(q, 24)}”...` })
        )
      );
    }

    try {
      const body = {
        query: q,
        top_k: state.filters.category === "concept_idea" ? 30 : 18,
        include_archived: Boolean(state.filters.include_archived),
      };
      if (state.filters.origin) body.origin = state.filters.origin;
      if (state.filters.category && state.filters.category !== "concept_idea") {
        body.category = state.filters.category;
      }
      if (state.filters.modality) body.modality = state.filters.modality;
      if (state.filters.tag) body.tag = state.filters.tag;

      const data = await api.post("/api/knowledge/search", body, { signal: req.signal });
      if (req.isStale()) return;

      let hits = Array.isArray(data?.hits) ? data.hits : [];
      if (state.filters.category === "concept_idea") {
        hits = hits.filter((h) => matchesCategoryFilter(h.category, "concept_idea"));
      }
      state.searchHits = hits;
      state.searchElapsedMs = data?.elapsed_ms ?? null;

      renderSearchBanner();
      renderList();

      const hit = resolveKnowledgeSearchHit(
        hits,
        keepSelection ? state.selectedDocId : null,
        state.selectedChunkId
      );
      if (hit) {
        const docId = getDocId(hit);
        const chunkId = hit.chunk_id || null;
        await selectDoc(docId, {
          chunkId,
          keepChunkView: keepSelection && docId === state.selectedDocId && chunkId === state.selectedChunkId,
          notify: notifySelection,
          skipListSync: true,
        });
      } else {
        detailReq.cancel();
        state.selectedDocId = null;
        state.selectedChunkId = null;
        state.selectedDetail = null;
        notifyDocSelect(null);
        renderReaderEmpty(`未找到与 “${q}” 匹配的知识切片，可尝试放宽上方筛选条件。`);
      }
    } catch (err) {
      if (req.isStale() || isAbortError(err)) return;
      showToast(`混合检索失败：${err?.message || err}`, "error");
      if (refs.listBody) {
        clear(refs.listBody);
        refs.listBody.appendChild(
          el("div", { className: "alert alert-error", text: `检索失败：${err?.message || err}` })
        );
      }
    }
  }

  function clearSearch() {
    searchReq.cancel();
    state.searchMode = false;
    state.searchQuery = "";
    state.searchHits = [];
    state.searchElapsedMs = null;
    if (refs.searchInput) refs.searchInput.value = "";
    if (refs.clearSearchBtn) refs.clearSearchBtn.hidden = true;
    renderSearchBanner();
    fetchDocsList({ keepSelection: true });
  }

  function renderSearchBanner() {
    const banner = refs.searchBanner;
    if (!banner) return;
    clear(banner);
    if (!state.searchMode) {
      banner.hidden = true;
      return;
    }
    banner.hidden = false;
    banner.appendChild(
      el(
        "div",
        { className: "flex items-center gap-2 flex-wrap" },
        badge("768d + FTS5 RRF", "badge-accent badge-mono"),
        el("span", {
          className: "text-xs",
          text: `查询 “${truncateText(state.searchQuery, 40)}” · 命中 ${state.searchHits.length} 条`,
        }),
        state.searchElapsedMs !== null
          ? el("span", { className: "text-xs muted mono", text: `(${formatMs(state.searchElapsedMs)})` })
          : null
      )
    );
    banner.appendChild(
      el("button", {
        type: "button",
        className: "btn btn-xs btn-ghost",
        text: "返回全部目录",
        onClick: () => clearSearch(),
      })
    );
  }

  /* ---------- Left List Rendering (Docs & Search Hits) ---------- */

  function renderList() {
    const listBody = refs.listBody;
    if (!listBody) return;
    clear(listBody);

    const rows = state.searchMode ? state.searchHits : state.docs;
    if (refs.listHeaderTitle) {
      refs.listHeaderTitle.textContent = state.searchMode ? "混合检索命中" : "知识舱目录";
    }
    if (refs.listHeaderMeta) {
      refs.listHeaderMeta.textContent = `${rows.length} 条`;
    }

    if (rows.length === 0) {
      listBody.appendChild(
        el(
          "div",
          { className: "empty-state kv-list-empty" },
          el("div", {
            text: state.searchMode
              ? "没有匹配的知识切片。"
              : "当前筛选下暂无知识条目。",
          }),
          !state.searchMode
            ? el("button", {
                type: "button",
                className: "btn btn-sm btn-primary mt-3",
                text: "＋ 导入第一份文献或卡片",
                onClick: () => openIngestDrawer("upload"),
              })
            : null
        )
      );
      return;
    }

    for (const item of rows) {
      const docId = getDocId(item);
      const isSelected =
        docId === state.selectedDocId &&
        (!state.searchMode || !state.selectedChunkId || item.chunk_id === state.selectedChunkId);

      const mod = formatModalityMeta(item.modality);
      const cat = formatCategoryMeta(item.category);
      const orig = formatOriginMeta(item.origin);
      const thumbDataUrl = sanitizePreviewDataUrl(item.preview_data_url);
      const thumbUrl =
        thumbDataUrl ||
        (docHasAsset(item) && String(item.modality || "").trim().toLowerCase() === "image"
          ? buildKnowledgeAssetUrl(docId)
          : null);
      const isPinned = Boolean(item.pinned);
      const isArchived = Boolean(item.archived);

      const topBadges = el(
        "div",
        { className: "kv-card-top" },
        el(
          "div",
          { className: "flex items-center gap-1 flex-wrap" },
          badge(`${mod.icon} ${mod.shortLabel}`, mod.badgeClass),
          badge(`${orig.icon} ${orig.shortLabel}`, orig.badgeClass),
          isPinned ? badge("📌", "kv-badge-pin", "已置顶") : null,
          isArchived ? badge("归档", "badge-info") : null
        ),
        !state.searchMode && item.chunk_count !== undefined
          ? el("span", { className: "kv-chunk-pill mono", text: `${item.chunk_count} 切片` })
          : null
      );

      const textCol = el(
        "div",
        { className: "kv-card-main" },
        el("div", { className: "kv-card-title", text: item.title || "(未命名条目)" }),
        !state.searchMode && item.summary
          ? el("div", { className: "kv-card-summary", text: truncateText(item.summary, 110) })
          : null
      );

      const bodyRow = el("div", { className: "kv-card-body-row" }, textCol);
      if (thumbUrl) {
        const thumbImg = el("img", {
          className: "kv-card-thumb",
          alt: item.title || "图表缩略图",
          loading: "lazy",
        });
        thumbImg.src = thumbUrl;
        bodyRow.appendChild(thumbImg);
      }

      // Search-specific score breakdown + matched section/snippet
      let searchExtras = null;
      if (state.searchMode) {
        const scoreRow = el("div", { className: "kv-score-pills" });
        if (item.rrf_score !== undefined && item.rrf_score !== null) {
          scoreRow.appendChild(badge(`RRF ${formatScore(item.rrf_score, 4)}`, "kv-score-rrf badge-mono"));
        }
        if (item.vector_cos !== undefined && item.vector_cos !== null) {
          scoreRow.appendChild(badge(`Vec ${formatScore(item.vector_cos, 3)}`, "kv-score-vec badge-mono"));
        }
        const lexScore = item.lexical_score ?? item.fts_score;
        if (lexScore !== undefined && lexScore !== null) {
          scoreRow.appendChild(badge(`FTS5 ${formatScore(lexScore, 2)}`, "kv-score-fts badge-mono"));
        }

        const sectionParts = [];
        if (item.section_heading) sectionParts.push(`§ ${item.section_heading}`);
        if (item.page_number !== null && item.page_number !== undefined) {
          sectionParts.push(`p.${item.page_number}`);
        }

        searchExtras = el(
          "div",
          { className: "kv-hit-extras" },
          scoreRow,
          sectionParts.length > 0
            ? el("div", { className: "kv-hit-section mono", text: sectionParts.join(" · ") })
            : null,
          item.snippet
            ? el("div", { className: "kv-hit-snippet", text: truncateText(item.snippet, 140) })
            : null
        );
      }

      const cardFooter = el(
        "div",
        { className: "kv-card-foot" },
        el("span", { className: `kv-card-cat ${cat.badgeClass}`, text: cat.shortLabel }),
        el("span", {
          className: "text-xs muted mono",
          text: item.updated_at || item.created_at
            ? formatRelativeTime(item.updated_at || item.created_at)
            : (Array.isArray(item.tags) && item.tags.length > 0 ? `#${item.tags[0]}` : ""),
        })
      );

      const cardEl = el(
        "button",
        {
          type: "button",
          role: "option",
          className: `kv-doc-card${isSelected ? " is-selected" : ""}`,
          "aria-selected": String(isSelected),
          dataset: { docId, chunkId: item.chunk_id || "" },
          onClick: () => selectDoc(docId, { chunkId: item.chunk_id || null }),
        },
        el("span", { className: `kv-card-accent-bar ${cat.barClass}`, "aria-hidden": "true" }),
        el("div", { className: "kv-card-inner" }, topBadges, bodyRow, searchExtras, cardFooter)
      );

      listBody.appendChild(cardEl);
    }
  }

  function highlightSelectedCard() {
    if (!refs.listBody) return;
    const cards = refs.listBody.querySelectorAll(".kv-doc-card");
    for (const card of cards) {
      const sameDoc = card.dataset.docId === state.selectedDocId;
      const sameChunk =
        !state.searchMode ||
        !state.selectedChunkId ||
        card.dataset.chunkId === state.selectedChunkId;
      const active = sameDoc && sameChunk;
      card.classList.toggle("is-selected", active);
      card.setAttribute("aria-selected", String(active));
    }
  }

  /* ---------- Right Detail Reader ---------- */

  async function selectDoc(
    docId,
    { chunkId = null, notify = true, skipListSync = false, keepChunkView = false } = {}
  ) {
    if (!ensureMounted()) return;
    const cleanId = String(docId || "").trim();
    if (!cleanId) {
      detailReq.cancel();
      state.selectedDocId = null;
      state.selectedChunkId = null;
      state.selectedDetail = null;
      highlightSelectedCard();
      if (notify) notifyDocSelect(null);
      renderReaderEmpty();
      return;
    }

    if (!skipListSync) {
      const currentRows = state.searchMode ? state.searchHits : state.docs;
      const inCurrentList = currentRows.some((d) => getDocId(d) === cleanId);
      const hasIncompatibleFilters =
        state.searchMode ||
        Boolean(
          state.filters.origin ||
            state.filters.category ||
            state.filters.modality ||
            state.filters.tag
        );
      if (!inCurrentList && hasIncompatibleFilters) {
        searchReq.cancel();
        state.searchMode = false;
        state.searchQuery = "";
        state.searchHits = [];
        state.searchElapsedMs = null;
        if (refs.searchInput) refs.searchInput.value = "";
        if (refs.clearSearchBtn) refs.clearSearchBtn.hidden = true;
        renderSearchBanner();
        state.filters.origin = "";
        state.filters.category = "";
        state.filters.modality = "";
        state.filters.tag = "";
        renderFacetPills();
        await fetchDocsList({
          selectAfter: cleanId,
          keepSelection: false,
          notifySelection: notify,
        });
        return;
      }
    }

    state.selectedDocId = cleanId;
    state.selectedChunkId = chunkId || null;
    if (!keepChunkView) state.activeChunkView = chunkId || "auto";
    state.deleteConfirmDocId = null;
    state.figureZoomed = false;
    state.linkSaving = false;
    if (linkSearchTimer) {
      clearTimeout(linkSearchTimer);
      linkSearchTimer = null;
    }
    highlightSelectedCard();
    if (notify) notifyDocSelect(cleanId);

    const req = detailReq.begin();
    if (refs.readerPane) {
      refs.readerPane.scrollTop = 0;
      clear(refs.readerPane);
      refs.readerPane.appendChild(
        el(
          "div",
          { className: "loading-box" },
          el("span", { className: "spinner" }),
          el("span", { text: "正在读取知识详情与切片..." })
        )
      );
    }

    try {
      const detail = await api.get(`/api/knowledge/docs/${encodeURIComponent(cleanId)}`, null, {
        signal: req.signal,
      });
      if (req.isStale()) return;
      state.selectedDetail = detail;
      renderReader();
      if (refs.readerPane) refs.readerPane.scrollTop = 0;

      if (!state.linkTargetsLoaded) {
        fetchLinkTargets("", { updateDefaultCache: true }).then((loaded) => {
          if (loaded && state.selectedDocId === cleanId && refs.readerPane?.isConnected !== false) {
            if (typeof refs.refreshLinkedMemoryChips === "function") {
              refs.refreshLinkedMemoryChips();
            }
          }
        });
      }

      if (!state.searchMode && detail?.doc && !state.docs.some((d) => getDocId(d) === cleanId)) {
        if (detail.doc.archived && !state.filters.include_archived) {
          state.filters.include_archived = true;
          if (refs.archiveCheck) refs.archiveCheck.checked = true;
          syncListWithoutReselect();
        } else if (!skipListSync) {
          syncListWithoutReselect();
        }
      }
    } catch (err) {
      if (req.isStale() || isAbortError(err)) return;
      if (refs.readerPane) {
        clear(refs.readerPane);
        refs.readerPane.appendChild(
          el(
            "div",
            { className: "alert alert-error items-center justify-between flex-wrap" },
            el("span", { text: `读取条目失败 (${cleanId})：${err?.message || err}` }),
            el("button", {
              type: "button",
              className: "btn btn-xs",
              text: "重试",
              onClick: () => selectDoc(cleanId, { chunkId, notify, skipListSync }),
            })
          )
        );
      }
    }
  }

  function renderReaderEmpty(message = null) {
    if (!refs.readerPane) return;
    clear(refs.readerPane);
    refs.readerPane.appendChild(
      el(
        "div",
        { className: "empty-state kv-reader-empty" },
        el("div", { className: "kv-reader-empty-icon", "aria-hidden": "true", text: "🪐" }),
        el("div", {
          className: "kv-reader-empty-title",
          text: message || "选择左侧知识条目以查看全文、数学公式、高清图表与 Layer 0 原话溯源",
        }),
        el("p", {
          className: "text-xs muted mt-2",
          text: "知识舱独立存储于 Zone K，支持通过外环星环图书馆一键双向联动定位。",
        })
      )
    );
  }

  function renderFormulaCard(latexText, env = "") {
    const cleanLatex = String(latexText || "").trim();
    if (!cleanLatex) return null;
    return el(
      "div",
      { className: "kv-formula-card" },
      el(
        "div",
        { className: "kv-formula-head" },
        el(
          "span",
          { className: "kv-formula-label" },
          el("span", { className: "kv-formula-sym", text: "∑" }),
          el("span", { text: env ? `LaTeX · ${env}` : "LaTeX 数学公式" })
        ),
        el("button", {
          type: "button",
          className: "btn btn-ghost btn-xs",
          text: "复制 LaTeX",
          onClick: () => copyTextSafe(cleanLatex, "LaTeX 公式"),
        })
      ),
      el("pre", { className: "kv-formula-pre" }, el("code", { text: cleanLatex }))
    );
  }

  function renderCodeCard(codeText, language = "") {
    const cleanCode = String(codeText ?? "");
    return el(
      "div",
      { className: "kv-code-card" },
      el(
        "div",
        { className: "kv-code-head" },
        badge(language ? language.toUpperCase() : "CODE", "kv-badge-mod-code badge-mono"),
        el("button", {
          type: "button",
          className: "btn btn-ghost btn-xs",
          text: "复制代码",
          onClick: () => copyTextSafe(cleanCode, "代码片段"),
        })
      ),
      el("pre", { className: "md-code-block kv-code-pre" }, el("code", { text: cleanCode }))
    );
  }

  function renderChunkContent(chunk, docModality) {
    const wrapper = el("div", { className: "kv-chunk-content" });
    const rawCaption = String(chunk?.caption || "").trim();
    const rawBody = String(chunk?.content ?? chunk?.text ?? chunk?.body ?? "").trim();

    if (chunk?.formula_latex) {
      const fCard = renderFormulaCard(chunk.formula_latex);
      if (fCard) wrapper.appendChild(fCard);
    }

    if (rawCaption && rawCaption !== rawBody) {
      wrapper.appendChild(
        el("div", { className: "kv-chunk-caption text-sm secondary", text: rawCaption })
      );
    }

    const effectiveBody = rawBody || rawCaption;
    if (!effectiveBody) {
      if (!chunk?.formula_latex && !sanitizePreviewDataUrl(chunk?.preview_data_url)) {
        wrapper.appendChild(el("div", { className: "text-xs muted", text: "（该切片正文为空）" }));
      }
      return wrapper;
    }

    if (!rawBody && rawCaption) {
      return wrapper;
    }

    if (chunk?.modality === "code" || docModality === "code") {
      const blocks = extractFormulaAndCodeBlocks(rawBody);
      const hasFenced = blocks.some((b) => b.type === "code" || b.type === "formula");
      if (!hasFenced) {
        wrapper.appendChild(renderCodeCard(rawBody, ""));
        return wrapper;
      }
    }

    const blocks = extractFormulaAndCodeBlocks(rawBody);
    for (const blk of blocks) {
      if (blk.type === "formula") {
        // Avoid duplicating identical formula_latex already rendered above
        if (chunk?.formula_latex && blk.content.trim() === String(chunk.formula_latex).trim()) {
          continue;
        }
        const fCard = renderFormulaCard(blk.content, blk.env || "");
        if (fCard) wrapper.appendChild(fCard);
      } else if (blk.type === "code") {
        wrapper.appendChild(renderCodeCard(blk.content, blk.language || ""));
      } else if (blk.content) {
        const mdBox = el("div", { className: "md-preview kv-md-body" });
        mdBox.appendChild(renderSafeMarkdown(blk.content));
        wrapper.appendChild(mdBox);
      }
    }

    return wrapper;
  }

  function renderReader() {
    const pane = refs.readerPane;
    if (!pane) return;
    const detail = state.selectedDetail;
    const doc = detail?.doc;
    if (!doc) {
      renderReaderEmpty();
      return;
    }

    clear(pane);
    const docId = getDocId(doc);
    const nodeId = doc.node_id || `knowledge:${docId}`;
    const chunks = Array.isArray(detail.chunks) ? detail.chunks : [];
    const mod = formatModalityMeta(doc.modality);
    const cat = formatCategoryMeta(doc.category);
    const orig = formatOriginMeta(doc.origin);
    const isPinned = Boolean(doc.pinned);
    const isArchived = Boolean(doc.archived);
    const tags = Array.isArray(doc.tags) ? doc.tags : [];
    const entities = Array.isArray(doc.entities) ? doc.entities : [];
    const relatedMemoryIds = Array.isArray(doc.related_memory_ids) ? doc.related_memory_ids : [];
    const evidenceIds = Array.isArray(doc.evidence_event_ids) ? doc.evidence_event_ids : [];

    // Resolve active chunk selection
    let selectedChunkObj = null;
    if (chunks.length > 0) {
      if (state.activeChunkView === "all") {
        selectedChunkObj = null;
      } else if (state.activeChunkView !== "auto") {
        selectedChunkObj = chunks.find((c) => (c.id || c.chunk_id) === state.activeChunkView) || chunks[0];
      } else if (state.selectedChunkId) {
        selectedChunkObj = chunks.find((c) => (c.id || c.chunk_id) === state.selectedChunkId) || chunks[0];
      } else {
        selectedChunkObj = chunks[0];
      }
    }

    // 1. Reader Header
    const locateBtn = el(
      "button",
      {
        type: "button",
        id: "kv-locate-galaxy-btn",
        className: "btn btn-sm kv-btn-galaxy",
        title: `在记忆星图外环星带中飞行定位 (${nodeId})`,
        onClick: () => {
          if (typeof onLocateInGalaxy === "function") {
            onLocateInGalaxy(nodeId);
          } else {
            showToast(`节点 ID: ${nodeId}`, "info");
          }
        },
      },
      el("span", { text: "🪐 在外环星带中定位" })
    );

    const docModKey = String(doc.modality || "").trim().toLowerCase();
    const assetUrl = docHasAsset(doc) ? buildKnowledgeAssetUrl(docId) : null;
    const assetLink =
      assetUrl && (docModKey === "pdf" || docModKey === "image")
        ? el("a", {
            className: "btn btn-sm kv-asset-link",
            href: assetUrl,
            target: "_blank",
            rel: "noopener noreferrer",
            text: docModKey === "pdf" ? "📄 打开 / 下载原始 PDF" : "🖼️ 查看原图",
          })
        : null;

    let pinBtn;
    let archiveBtn;
    let deleteBtn;
    const setReaderMutationBusy = (busy) => {
      if (pinBtn && pinBtn.isConnected) pinBtn.disabled = busy;
      if (archiveBtn && archiveBtn.isConnected) archiveBtn.disabled = busy;
      if (deleteBtn && deleteBtn.isConnected) deleteBtn.disabled = busy;
    };

    pinBtn = el("button", {
      type: "button",
      className: `btn btn-sm${isPinned ? " kv-btn-pinned" : ""}`,
      text: isPinned ? "📌 已置顶" : "📌 置顶",
      onClick: async () => {
        if (pinBtn.disabled) return;
        const myResetSeq = resetSeq;
        setReaderMutationBusy(true);
        try {
          await apiPatch(api, `/api/knowledge/docs/${encodeURIComponent(docId)}`, {
            pinned: !isPinned,
          });
          if (myResetSeq !== resetSeq) return;
          showToast(isPinned ? "已取消置顶" : "已置顶该知识条目", "ok", 2200);
          notifyMutated();
          await refresh();
        } catch (err) {
          if (myResetSeq !== resetSeq) return;
          showToast(`更新置顶状态失败：${err?.message || err}`, "error");
        } finally {
          if (myResetSeq === resetSeq) setReaderMutationBusy(false);
        }
      },
    });

    archiveBtn = el("button", {
      type: "button",
      className: "btn btn-sm btn-ghost",
      text: isArchived ? "恢复归档" : "归档",
      onClick: async () => {
        if (archiveBtn.disabled) return;
        const myResetSeq = resetSeq;
        setReaderMutationBusy(true);
        try {
          await apiPatch(api, `/api/knowledge/docs/${encodeURIComponent(docId)}`, {
            archived: !isArchived,
          });
          if (myResetSeq !== resetSeq) return;
          showToast(isArchived ? "已恢复至活跃知识舱" : "已归档该知识条目", "ok", 2400);
          notifyMutated();
          await refresh({ keepSelection: true, notifySelection: true });
        } catch (err) {
          if (myResetSeq !== resetSeq) return;
          showToast(`归档操作失败：${err?.message || err}`, "error");
        } finally {
          if (myResetSeq === resetSeq) setReaderMutationBusy(false);
        }
      },
    });

    deleteBtn = el("button", {
      type: "button",
      className: "btn btn-sm btn-danger",
      text: "删除",
      onClick: () => {
        state.deleteConfirmDocId = state.deleteConfirmDocId === docId ? null : docId;
        renderReader();
      },
    });

    const headerBadges = el(
      "div",
      { className: "flex flex-wrap items-center gap-1 mb-2" },
      badge(orig.label, orig.badgeClass),
      badge(cat.label, cat.badgeClass),
      badge(`${mod.icon} ${mod.label}`, mod.badgeClass),
      isPinned ? badge("📌 置顶", "kv-badge-pin") : null,
      isArchived ? badge("已归档", "badge-info") : null,
      badge(`${chunks.length || doc.chunk_count || 0} 切片`, "badge-mono")
    );

    const metaBits = [
      doc.source_uri ? el("span", { className: "kv-source-uri mono", title: doc.source_uri, text: `来源: ${doc.source_uri}` }) : null,
      doc.updated_at || doc.created_at
        ? el("span", { className: "mono", text: `更新: ${formatTimestamp(doc.updated_at || doc.created_at)}` })
        : null,
      el("span", { className: "mono", text: `ID: ${docId}` }),
    ].filter(Boolean);

    const readerHeader = el(
      "div",
      { className: "kv-reader-header" },
      headerBadges,
      el("h3", { className: "kv-reader-title", text: doc.title || "(未命名条目)" }),
      el("div", { className: "kv-reader-meta text-xs muted" }, ...metaBits),
      el("div", { className: "kv-reader-actions" }, locateBtn, assetLink, pinBtn, archiveBtn, deleteBtn)
    );
    pane.appendChild(readerHeader);

    // Inline Safe Delete Confirmation Bar
    if (state.deleteConfirmDocId === docId) {
      const cancelDeleteBtn = el("button", {
        type: "button",
        className: "btn btn-xs btn-ghost",
        text: "取消",
        onClick: () => {
          state.deleteConfirmDocId = null;
          renderReader();
        },
      });
      const confirmDeleteBtn = el("button", {
        type: "button",
        className: "btn btn-xs btn-danger",
        text: "确认删除",
        onClick: async () => {
          if (confirmDeleteBtn.disabled) return;
          const myResetSeq = resetSeq;
          confirmDeleteBtn.disabled = true;
          cancelDeleteBtn.disabled = true;
          setReaderMutationBusy(true);
          confirmDeleteBtn.textContent = "删除中...";
          try {
            await apiDelete(api, `/api/knowledge/docs/${encodeURIComponent(docId)}`);
            if (myResetSeq !== resetSeq) return;
            showToast("已删除该知识条目", "ok");
            if (state.deleteConfirmDocId === docId) {
              state.deleteConfirmDocId = null;
            }
            const deletedWasSelected = state.selectedDocId === docId;
            if (deletedWasSelected) {
              state.selectedDocId = null;
              state.selectedChunkId = null;
              state.selectedDetail = null;
              notifyDocSelect(null);
            }
            notifyMutated();
            await fetchDocsList({ keepSelection: !deletedWasSelected });
          } catch (err) {
            if (myResetSeq !== resetSeq) return;
            showToast(`删除失败：${err?.message || err}`, "error");
            if (confirmDeleteBtn.isConnected) {
              confirmDeleteBtn.disabled = false;
              confirmDeleteBtn.textContent = "确认删除";
            }
            if (cancelDeleteBtn.isConnected) cancelDeleteBtn.disabled = false;
            setReaderMutationBusy(false);
          }
        },
      });

      pane.appendChild(
        el(
          "div",
          { className: "confirm-bar kv-delete-confirm", role: "alert" },
          el("span", {
            className: "text-sm",
            text: `确认永久删除《${truncateText(doc.title || docId, 32)}》及其全部切片与 768d 向量？（不会影响 Layer 0 原话）`,
          }),
          el("div", { className: "flex items-center gap-2" }, cancelDeleteBtn, confirmDeleteBtn)
        )
      );
    }

    // 2. Executive Summary Callout
    if (doc.summary) {
      pane.appendChild(
        el(
          "div",
          { className: "kv-summary-callout" },
          el("div", { className: "kv-section-eyebrow", text: "核心摘要 · EXECUTIVE SUMMARY" }),
          el("p", { className: "kv-summary-text", text: doc.summary })
        )
      );
    }

    // 3. High-Res Figure Preview Frame (strictly sanitized data URL or authenticated image asset)
    const previewDataUrl = sanitizePreviewDataUrl(
      selectedChunkObj?.preview_data_url || doc.preview_data_url
    );
    const previewUrl = previewDataUrl || (assetUrl && docModKey === "image" ? assetUrl : null);
    if (previewUrl) {
      const figImg = el("img", {
        className: `kv-figure-img${state.figureZoomed ? " is-zoomed" : ""}`,
        alt: doc.title || "多模态图表预览",
        loading: "lazy",
      });
      figImg.src = previewUrl;

      pane.appendChild(
        el(
          "figure",
          { className: "kv-figure-frame" },
          el(
            "div",
            { className: "kv-figure-bar" },
            el("span", { className: "kv-section-eyebrow", text: "🖼️ 多模态视觉预览 · FIGURE FRAME" }),
            el("button", {
              type: "button",
              className: "btn btn-ghost btn-xs",
              text: state.figureZoomed ? "适应窗口" : "展开原尺寸",
              onClick: () => {
                state.figureZoomed = !state.figureZoomed;
                renderReader();
              },
            })
          ),
          el("div", { className: "kv-figure-stage" }, figImg)
        )
      );
    }

    // Top-level doc formula (render when not already shown on displayed chunk(s))
    const displayedChunks =
      chunks.length > 0
        ? (state.activeChunkView === "all" ? chunks : [selectedChunkObj || chunks[0]])
        : [];
    const docFormulaClean = String(doc.formula_latex || "").trim();
    const formulaAlreadyInChunks =
      docFormulaClean &&
      displayedChunks.some((ch) => String(ch?.formula_latex || "").trim() === docFormulaClean);
    if (docFormulaClean && !formulaAlreadyInChunks) {
      const topFormula = renderFormulaCard(docFormulaClean);
      if (topFormula) pane.appendChild(topFormula);
    }

    // 4. Chunk Navigator Pills & Structured Body
    if (chunks.length > 0) {
      const chunksToRender = state.activeChunkView === "all" ? chunks : [selectedChunkObj || chunks[0]];

      if (chunks.length > 1) {
        const navBar = el("div", { className: "kv-chunk-nav", role: "tablist", "aria-label": "文档切片导航" });
        const allActive = state.activeChunkView === "all";
        navBar.appendChild(
          el("button", {
            type: "button",
            role: "tab",
            "aria-selected": String(allActive),
            className: `kv-chunk-nav-pill${allActive ? " active" : ""}`,
            text: `全部切片 (${chunks.length})`,
            onClick: () => {
              state.activeChunkView = "all";
              renderReader();
            },
          })
        );

        chunks.forEach((ch, idx) => {
          const cid = ch.id || ch.chunk_id || `idx_${idx}`;
          const isCurrent =
            state.activeChunkView !== "all" &&
            (selectedChunkObj?.id || selectedChunkObj?.chunk_id) === (ch.id || ch.chunk_id);
          const isMatchedHit = Boolean(state.searchMode && state.selectedChunkId && cid === state.selectedChunkId);
          const parts = [`切片 ${idx + 1}`];
          if (ch.section_heading) parts.push(truncateText(ch.section_heading, 20));
          if (ch.page_number !== null && ch.page_number !== undefined) parts.push(`p.${ch.page_number}`);

          navBar.appendChild(
            el("button", {
              type: "button",
              role: "tab",
              "aria-selected": String(isCurrent),
              className: `kv-chunk-nav-pill${isCurrent ? " active" : ""}${isMatchedHit ? " is-hit" : ""}`,
              title: ch.section_heading || `切片 ${idx + 1}`,
              text: parts.join(" · "),
              onClick: () => {
                state.activeChunkView = cid;
                renderReader();
              },
            })
          );
        });

        pane.appendChild(navBar);
      }

      const bodySection = el("div", { className: "kv-chunks-stack" });
      chunksToRender.forEach((ch, renderIdx) => {
        const idxInDoc = chunks.indexOf(ch);
        const displayIdx = idxInDoc >= 0 ? idxInDoc + 1 : renderIdx + 1;
        const chMod = formatModalityMeta(ch.modality || doc.modality);
        const vecKind = String(ch.vector_kind || "none").toLowerCase();
        const vecBadge =
          vecKind === "semantic"
            ? badge("768d 语义向量", "badge-ok")
            : vecKind === "legacy_hash"
              ? badge("Legacy Hash", "badge-warn")
              : badge("待向量化", "");

        const chHeadBits = [
          badge(`切片 ${displayIdx}/${chunks.length}`, "badge-mono"),
          badge(`${chMod.icon} ${chMod.shortLabel}`, chMod.badgeClass),
          ch.section_heading
            ? el("span", { className: "kv-chunk-heading", text: `§ ${ch.section_heading}` })
            : null,
          ch.page_number !== null && ch.page_number !== undefined
            ? badge(`p.${ch.page_number}`, "badge-mono")
            : null,
        ].filter(Boolean);

        bodySection.appendChild(
          el(
            "article",
            { className: "kv-chunk-card" },
            el(
              "div",
              { className: "kv-chunk-card-head" },
              el("div", { className: "flex items-center gap-1 flex-wrap" }, ...chHeadBits),
              vecBadge
            ),
            renderChunkContent(ch, doc.modality)
          )
        );
      });
      pane.appendChild(bodySection);
    }

    // 5. Tags, Interactive Memory Links (Entities & Memory Nodes) & Layer 0 Verbatim Evidence Footer
    const footer = el("div", { className: "kv-reader-footer" });

    if (tags.length > 0) {
      footer.appendChild(
        el(
          "div",
          { className: "kv-footer-group" },
          el("div", { className: "kv-section-eyebrow", text: "标签 · TAGS" }),
          el(
            "div",
            { className: "flex flex-wrap gap-1" },
            ...tags.map((tag) =>
              el("button", {
                type: "button",
                className: "kv-tag-chip",
                title: `按标签 #${tag} 筛选知识舱`,
                text: `#${tag}`,
                onClick: () => {
                  state.filters.tag = state.filters.tag === tag ? "" : tag;
                  renderFacetPills();
                  reloadAfterFilterChange();
                },
              })
            )
          )
        )
      );
    }

    // Interactive Memory Links Manager ("记忆关联（实体 & 记忆节点）")
    const primaryNbId = pickPrimaryNotebookTarget(state.linkTargets);
    const hasNotebookLinked = relatedMemoryIds.some((id) =>
      String(id || "").toLowerCase().startsWith("notebook:")
    );

    const quickNotebookBtn = el("button", {
      type: "button",
      id: "kv-link-notebook-btn",
      className: `btn btn-xs${hasNotebookLinked ? " kv-btn-pinned" : ""}`,
      title: `一键锚定到小本本 (${primaryNbId})`,
      text: hasNotebookLinked ? "📓 已关联小本本" : "📓 关联小本本",
      onClick: async () => {
        if (state.linkSaving) return;
        const myResetSeq = resetSeq;
        if (!state.linkTargetsLoaded) {
          await fetchLinkTargets("", { updateDefaultCache: true });
          if (myResetSeq !== resetSeq || state.selectedDocId !== docId) return;
        }
        const nbTargetId = pickPrimaryNotebookTarget(state.linkTargets);
        if (quickNotebookBtn.isConnected !== false) {
          quickNotebookBtn.setAttribute("title", `一键锚定到小本本 (${nbTargetId})`);
        }
        if (relatedMemoryIds.includes(nbTargetId)) {
          showToast("当前条目已关联该小本本节点", "info", 2000);
          return;
        }
        const nextIds = mergeUniqueValues(relatedMemoryIds, [nbTargetId], { maxLen: 32 });
        await saveDocLinks(docId, { related_memory_ids: nextIds });
      },
    });

    const chipRemoveBtnStyle = {
      background: "transparent",
      border: "0",
      color: "inherit",
      cursor: "pointer",
      padding: "0 0 0 5px",
      fontSize: "13px",
      lineHeight: "1",
      opacity: "0.82",
    };

    const entityChipsWrap = el(
      "div",
      { id: "kv-linked-entities", className: "flex flex-wrap gap-1 items-center" },
      ...(entities.length > 0
        ? entities.map((ent) =>
            el(
              "span",
              { className: "kv-entity-chip", dataset: { entity: ent } },
              el("span", { text: `✦ ${ent}` }),
              el("button", {
                type: "button",
                className: "kv-chip-x",
                "aria-label": `移除实体 ${ent}`,
                title: `移除实体 ${ent}`,
                style: chipRemoveBtnStyle,
                text: "×",
                onClick: async () => {
                  const nextEntities = entities.filter((item) => item !== ent);
                  await saveDocLinks(docId, { entities: nextEntities });
                },
              })
            )
          )
        : [el("span", { className: "text-xs muted", text: "暂无关联实体" })])
    );

    const memoryChipsWrap = el("div", {
      id: "kv-linked-memories",
      className: "flex flex-wrap gap-1 items-center",
    });

    const renderLinkedMemoryChips = () => {
      if (memoryChipsWrap.isConnected === false && memoryChipsWrap.childNodes.length > 0) return;
      if (quickNotebookBtn.isConnected !== false) {
        const resolvedNbId = pickPrimaryNotebookTarget(state.linkTargets);
        quickNotebookBtn.setAttribute("title", `一键锚定到小本本 (${resolvedNbId})`);
      }
      clear(memoryChipsWrap);
      if (relatedMemoryIds.length === 0) {
        memoryChipsWrap.appendChild(
          el("span", { className: "text-xs muted", text: "暂无关联记忆节点" })
        );
        return;
      }
      for (const mid of relatedMemoryIds) {
        const memMeta = formatRelatedMemoryMeta(mid, state.linkTargetMap);
        memoryChipsWrap.appendChild(
          el(
            "span",
            {
              className: `badge ${memMeta.badgeClass} kv-memory-chip`,
              dataset: { memoryId: mid },
              title: mid,
            },
            el("span", { text: memMeta.displayLabel }),
            el("button", {
              type: "button",
              className: "kv-chip-x",
              "aria-label": `移除记忆关联 ${mid}`,
              title: `移除记忆关联 ${mid}`,
              style: chipRemoveBtnStyle,
              text: "×",
              onClick: async () => {
                const nextIds = relatedMemoryIds.filter((item) => item !== mid);
                await saveDocLinks(docId, { related_memory_ids: nextIds });
              },
            })
          )
        );
      }
    };
    renderLinkedMemoryChips();
    refs.refreshLinkedMemoryChips = renderLinkedMemoryChips;

    const linkSearchInput = el("input", {
      id: "kv-link-search-input",
      type: "text",
      className: "input",
      style: { flex: "1", minWidth: "180px" },
      placeholder: "搜索小本本 / 事实 / 自身记忆 / 实体，或输入逗号分隔实体名直接添加...",
      "aria-label": "搜索或添加关联实体与记忆节点",
    });

    const linkPickerResults = el("div", {
      id: "kv-link-picker-results",
      hidden: true,
      style: {
        display: "flex",
        flexDirection: "column",
        gap: "6px",
        padding: "8px",
        borderRadius: "var(--radius-sm)",
        border: "1px solid var(--border-subtle)",
        background: "var(--bg-surface-2)",
        maxHeight: "220px",
        overflowY: "auto",
      },
    });

    const commitQuickAddInput = async () => {
      const rawText = linkSearchInput.value.trim();
      if (!rawText || state.linkSaving) return;
      const { entities: addEnts, memoryIds: addMems } = splitQuickLinkTokens(rawText);
      const patch = {};
      if (addEnts.length > 0) {
        patch.entities = mergeUniqueValues(entities, addEnts, {
          maxLen: 32,
          caseInsensitive: true,
        });
      }
      if (addMems.length > 0) {
        patch.related_memory_ids = mergeUniqueValues(relatedMemoryIds, addMems, { maxLen: 32 });
      }
      if (Object.keys(patch).length === 0) return;
      const ok = await saveDocLinks(docId, patch);
      if (ok && linkSearchInput.isConnected) {
        linkSearchInput.value = "";
      }
    };

    const linkAddBtn = el("button", {
      type: "button",
      id: "kv-link-add-btn",
      className: "btn btn-xs btn-primary",
      text: "＋ 添加",
      onClick: () => commitQuickAddInput(),
    });

    const renderPickerResults = (targets) => {
      clear(linkPickerResults);
      if (!targets) {
        linkPickerResults.hidden = true;
        return;
      }
      const mems = Array.isArray(targets.memories) ? targets.memories : [];
      const ents = Array.isArray(targets.entities) ? targets.entities : [];
      if (mems.length === 0 && ents.length === 0) {
        linkPickerResults.hidden = true;
        return;
      }

      const entLowerSet = new Set(entities.map((e) => String(e).toLowerCase()));
      const memIdSet = new Set(relatedMemoryIds);

      if (mems.length > 0) {
        linkPickerResults.appendChild(
          el("div", { className: "text-xs muted", text: "可选记忆节点（点击关联）" })
        );
        for (const mem of mems.slice(0, 12)) {
          if (!mem?.id) continue;
          const already = memIdSet.has(mem.id);
          const meta = formatRelatedMemoryMeta(mem.id, state.linkTargetMap);
          linkPickerResults.appendChild(
            el(
              "button",
              {
                type: "button",
                className: "btn btn-xs btn-ghost",
                disabled: already,
                dataset: { pickMemoryId: mem.id },
                style: {
                  justifyContent: "space-between",
                  textAlign: "left",
                  width: "100%",
                  gap: "8px",
                },
                onClick: async () => {
                  if (already || state.linkSaving) return;
                  const nextIds = mergeUniqueValues(relatedMemoryIds, [mem.id], { maxLen: 32 });
                  await saveDocLinks(docId, { related_memory_ids: nextIds });
                },
              },
              el(
                "span",
                { className: "truncate", text: `${meta.icon} ${mem.label || mem.id}` }
              ),
              el("span", {
                className: "text-xs muted mono",
                text: already
                  ? "已关联"
                  : mem.preview
                    ? truncateText(mem.preview, 28)
                    : meta.prefixLabel,
              })
            )
          );
        }
      }

      if (ents.length > 0) {
        linkPickerResults.appendChild(
          el("div", { className: "text-xs muted", text: "可选星图实体（点击添加）" })
        );
        const entRow = el("div", { className: "flex flex-wrap gap-1" });
        for (const ent of ents.slice(0, 16)) {
          const ename = String(ent?.name || "").trim();
          if (!ename) continue;
          const already = entLowerSet.has(ename.toLowerCase());
          entRow.appendChild(
            el("button", {
              type: "button",
              className: "kv-tag-chip",
              disabled: already,
              dataset: { pickEntityName: ename },
              text: already ? `✓ ${ename}` : `＋ ✦ ${ename}`,
              onClick: async () => {
                if (already || state.linkSaving) return;
                const nextEntities = mergeUniqueValues(entities, [ename], {
                  maxLen: 32,
                  caseInsensitive: true,
                });
                await saveDocLinks(docId, { entities: nextEntities });
              },
            })
          );
        }
        linkPickerResults.appendChild(entRow);
      }

      linkPickerResults.hidden = false;
    };

    const queryAndRenderPicker = async (qStr) => {
      const targets = await fetchLinkTargets(qStr, {
        updateDefaultCache: !qStr && !state.linkTargetsLoaded,
      });
      if (linkPickerResults.isConnected === false) return;
      renderPickerResults(targets);
    };

    linkSearchInput.addEventListener("focus", () => {
      const q = linkSearchInput.value.trim();
      if (!q && state.linkTargets) {
        renderPickerResults(state.linkTargets);
      } else {
        queryAndRenderPicker(q);
      }
    });

    linkSearchInput.addEventListener("input", () => {
      if (linkSearchTimer) clearTimeout(linkSearchTimer);
      const q = linkSearchInput.value.trim();
      linkSearchTimer = setTimeout(() => {
        linkSearchTimer = null;
        queryAndRenderPicker(q);
      }, 180);
    });

    linkSearchInput.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter") {
        ev.preventDefault();
        commitQuickAddInput();
      } else if (ev.key === "Escape") {
        linkPickerResults.hidden = true;
      }
    });

    footer.appendChild(
      el(
        "div",
        {
          id: "kv-memory-links-section",
          className: "kv-footer-group kv-memory-links-section",
        },
        el(
          "div",
          { className: "flex items-center justify-between gap-2 flex-wrap" },
          el("div", {
            className: "kv-section-eyebrow",
            text: "记忆关联（实体 & 记忆节点） · MEMORY LINKS",
          }),
          quickNotebookBtn
        ),
        entityChipsWrap,
        memoryChipsWrap,
        el(
          "div",
          { className: "flex items-center gap-2 flex-wrap" },
          linkSearchInput,
          linkAddBtn
        ),
        linkPickerResults
      )
    );

    if (evidenceIds.length > 0) {
      footer.appendChild(
        el(
          "div",
          { className: "kv-footer-group" },
          el("div", {
            className: "kv-section-eyebrow",
            text: `Layer 0 不可变原话溯源 (${evidenceIds.length})`,
          }),
          el(
            "div",
            { className: "flex flex-wrap gap-1" },
            ...evidenceIds.map((eid) => evidenceChip(eid, onOpenEvidence))
          )
        )
      );
    }

    pane.appendChild(footer);
  }

  /* ---------- Drawer Controls ---------- */

  function setIngestOpen(open) {
    state.ingestOpen = Boolean(open);
    if (refs.ingestDrawer) {
      refs.ingestDrawer.hidden = !state.ingestOpen;
    }
    if (refs.ingestToggleBtn) {
      refs.ingestToggleBtn.setAttribute("aria-expanded", String(state.ingestOpen));
      refs.ingestToggleBtn.classList.toggle("active", state.ingestOpen);
    }
    if (state.ingestOpen && !state.linkTargetsLoaded) {
      fetchLinkTargets("", { updateDefaultCache: true });
    }
  }

  function toggleIngestDrawer() {
    setIngestOpen(!state.ingestOpen);
  }

  function setIngestTab(tab) {
    state.ingestTab = tab === "text" ? "text" : "upload";
    const isUpload = state.ingestTab === "upload";
    if (refs.tabUploadBtn) {
      refs.tabUploadBtn.classList.toggle("active", isUpload);
      refs.tabUploadBtn.setAttribute("aria-selected", String(isUpload));
    }
    if (refs.tabTextBtn) {
      refs.tabTextBtn.classList.toggle("active", !isUpload);
      refs.tabTextBtn.setAttribute("aria-selected", String(!isUpload));
    }
    if (refs.uploadForm) refs.uploadForm.hidden = !isUpload;
    if (refs.textForm) refs.textForm.hidden = isUpload;
    if (!isUpload && refs.textTitle) {
      refs.textTitle.focus({ preventScroll: true });
    }
  }

  /* ---------- Public Controller Surface ---------- */

  async function load(initialDocId = null) {
    if (!ensureMounted()) return;
    const cleanTarget = initialDocId ? String(initialDocId).trim() : null;
    await fetchDocsList({
      selectAfter: cleanTarget,
      keepSelection: Boolean(cleanTarget),
      notifySelection: Boolean(cleanTarget),
    });
  }

  function openIngestDrawer(defaultTab = "upload") {
    if (!ensureMounted()) return;
    setIngestTab(defaultTab);
    setIngestOpen(true);
    if (refs.ingestDrawer && typeof refs.ingestDrawer.scrollIntoView === "function") {
      refs.ingestDrawer.scrollIntoView({ behavior: "smooth", block: "nearest" });
    }
  }

  async function refresh({ keepSelection = true, notifySelection = true } = {}) {
    if (!ensureMounted()) return;
    if (state.searchMode && state.searchQuery) {
      const myResetSeq = resetSeq;
      const query = state.searchQuery;
      // Refresh both KPI stats and active hybrid search
      try {
        const statsResp = await api.get("/api/knowledge/docs", { limit: 1 });
        if (myResetSeq !== resetSeq) return;
        if (statsResp?.stats) {
          state.stats = statsResp.stats;
          renderKpis();
        }
      } catch {
        // Non-blocking stats refresh
      }
      if (myResetSeq !== resetSeq || !state.searchMode || query !== state.searchQuery) return;
      await runHybridSearch(query, { keepSelection, notifySelection });
    } else {
      await fetchDocsList({ keepSelection, notifySelection });
    }
  }

  function getSelectedDocId() {
    return state.selectedDocId;
  }

  function reset() {
    resetSeq += 1;
    listReq.cancel();
    detailReq.cancel();
    searchReq.cancel();
    distillReq.cancel();
    linkTargetsReq.cancel();
    if (linkSearchTimer) {
      clearTimeout(linkSearchTimer);
      linkSearchTimer = null;
    }
    uploadReadPromise = null;
    state.mounted = false;
    state.stats = null;
    state.docs = [];
    state.searchMode = false;
    state.searchQuery = "";
    state.searchElapsedMs = null;
    state.searchHits = [];
    state.filters = {
      origin: "",
      category: "",
      modality: "",
      tag: "",
      include_archived: false,
    };
    state.selectedDocId = null;
    state.selectedChunkId = null;
    state.activeChunkView = "auto";
    state.selectedDetail = null;
    state.ingestOpen = false;
    state.ingestTab = "upload";
    state.selectedUploadFile = null;
    state.selectedUploadB64 = null;
    state.selectedUploadPreview = null;
    state.distillOpen = false;
    state.distillLoading = false;
    state.distillCommitting = false;
    state.distillLimit = 40;
    state.distillResult = null;
    state.deleteConfirmDocId = null;
    state.figureZoomed = false;
    state.linkTargets = null;
    state.linkTargetsLoaded = false;
    state.linkTargetMap.clear();
    state.linkSaving = false;
    for (const key of Object.keys(refs)) {
      delete refs[key];
    }
    rootEl = null;
    const target = resolveContainer();
    if (target) clear(target);
  }

  return {
    load,
    selectDoc,
    openIngestDrawer,
    refresh,
    getSelectedDocId,
    reset,
  };
}
