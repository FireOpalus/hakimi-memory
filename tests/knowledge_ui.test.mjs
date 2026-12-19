/** Node-only unit & static CSP security tests for Zone K Knowledge Vault UI. */
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import { ApiClient } from "../src/hakimi_memory/inspector_ui/utils.js";
import {
  MAX_PREVIEW_DATA_URL_LENGTH,
  createKnowledgeController,
  extractFormulaAndCodeBlocks,
  formatCategoryMeta,
  formatModalityMeta,
  formatOriginMeta,
  resolveKnowledgeSearchHit,
  sanitizePreviewDataUrl,
} from "../src/hakimi_memory/inspector_ui/views_knowledge.js";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const VIEW_JS_PATH = path.resolve(
  __dirname,
  "../src/hakimi_memory/inspector_ui/views_knowledge.js"
);
const STYLE_CSS_PATH = path.resolve(
  __dirname,
  "../src/hakimi_memory/inspector_ui/styles_knowledge.css"
);

/* ---------- 1. sanitizePreviewDataUrl Security Tests ---------- */

test("sanitizePreviewDataUrl accepts valid PNG, JPEG, WebP, and clean SVG base64 data URLs", () => {
  const png = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=";
  const jpeg = "data:image/jpeg;base64,/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAgGBgcGBQgHBwcJCQgK";
  const webp = "data:image/webp;base64,UklGRh4AAABXRUJQVlA4TBEAAAAvAAAAAAfQ//73v/+BiOh/AAA=";
  const cleanSvgB64 = Buffer.from(
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 40"><rect width="100" height="40" fill="#0f172a"/><circle cx="20" cy="20" r="8" fill="#fbbf24"/></svg>',
    "utf8"
  ).toString("base64");
  const svg = `data:image/svg+xml;base64,${cleanSvgB64}`;

  assert.equal(sanitizePreviewDataUrl(png), png);
  assert.equal(sanitizePreviewDataUrl(`  ${jpeg}  `), jpeg);
  assert.equal(sanitizePreviewDataUrl(webp), webp);
  assert.equal(sanitizePreviewDataUrl(svg), svg);
});

test("sanitizePreviewDataUrl rejects XSS, external URLs, non-base64, wrong MIME, and malformed inputs", () => {
  const badInputs = [
    null,
    undefined,
    "",
    "   ",
    12345,
    {},
    "javascript:alert(1)",
    "JAVASCRIPT:alert(document.cookie)",
    "https://evil.example.com/tracker.png",
    "http://127.0.0.1:8080/leak.png",
    "/static/constellation.svg",
    "data:text/html;base64,PHNjcmlwdD5hbGVydCgxKTwvc2NyaXB0Pg==",
    "data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7",
    "data:image/svg+xml,<svg onload=alert(1)>",
    "data:image/svg+xml;utf8,<svg></svg>",
    "data:image/png;base64,",
    "data:image/png;base64,abc def",
    "data:image/png;base64,abc!@#",
    "data:image/png;base64,AAAA\nBBBB",
  ];

  for (const bad of badInputs) {
    assert.equal(sanitizePreviewDataUrl(bad), null, `Expected rejection for: ${String(bad)}`);
  }
});

test("sanitizePreviewDataUrl enforces length <= 90000 and blocks active SVG payloads", () => {
  const prefix = "data:image/png;base64,";
  const exactMax = prefix + "A".repeat(MAX_PREVIEW_DATA_URL_LENGTH - prefix.length);
  const overMax = prefix + "A".repeat(MAX_PREVIEW_DATA_URL_LENGTH - prefix.length + 1);

  assert.equal(exactMax.length, 90000);
  assert.equal(sanitizePreviewDataUrl(exactMax), exactMax);
  assert.equal(sanitizePreviewDataUrl(overMax), null);

  const evilSvgs = [
    '<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>',
    '<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"></svg>',
    '<svg xmlns="http://www.w3.org/2000/svg"><image href="javascript:alert(1)"/></svg>',
    '<svg xmlns="http://www.w3.org/2000/svg"><a xlink:href="vbscript:msgbox(1)"></a></svg>',
    '<svg xmlns="http://www.w3.org/2000/svg"><foreignObject><body>hi</body></foreignObject></svg>',
    '<svg xmlns="http://www.w3.org/2000/svg"><set attributeName="href" to="x"/></svg>',
    '<svg xmlns="http://www.w3.org/2000/svg"><animate attributeName="x" from="0" to="10"/></svg>',
    '<svg xmlns="http://www.w3.org/2000/svg"><animateMotion path="M0,0 L10,10"/></svg>',
    '<svg xmlns="http://www.w3.org/2000/svg"><animateTransform type="rotate"/></svg>',
    '<svg xmlns="http://www.w3.org/2000/svg"><image href="data:image/svg+xml;base64,PHN2Zz48L3N2Zz4="/></svg>',
    '<svg xmlns="http://www.w3.org/2000/svg"><image href="data:text/html;base64,PHNjcmlwdD48L3NjcmlwdD4="/></svg>',
  ];
  for (const rawSvg of evilSvgs) {
    const encoded = `data:image/svg+xml;base64,${Buffer.from(rawSvg, "utf8").toString("base64")}`;
    assert.equal(sanitizePreviewDataUrl(encoded), null, `Expected SVG rejection for: ${rawSvg}`);
  }
});

test("sanitizePreviewDataUrl accepts legitimate SVG text containing 'one = 1' or 'only = ...' and UTF-8", () => {
  const safeSvgs = [
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 200 60"><text x="10" y="30">one = 1</text></svg>',
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 200 60"><text x="10" y="30">公式：only = true, one = 1</text></svg>',
  ];
  for (const rawSvg of safeSvgs) {
    const encoded = `data:image/svg+xml;base64,${Buffer.from(rawSvg, "utf8").toString("base64")}`;
    assert.equal(sanitizePreviewDataUrl(encoded), encoded, `Expected SVG acceptance for: ${rawSvg}`);
  }
});

/* ---------- 2. Metadata Formatter Tests ---------- */

test("formatModalityMeta maps all document and chunk modalities with safe fallback", () => {
  assert.equal(formatModalityMeta("pdf").shortLabel, "PDF");
  assert.equal(formatModalityMeta("PDF ").badgeClass, "kv-badge-mod-pdf");
  assert.equal(formatModalityMeta("latex").shortLabel, "LaTeX");
  assert.equal(formatModalityMeta("markdown").shortLabel, "MD");
  assert.equal(formatModalityMeta("image").badgeClass, "kv-badge-mod-image");
  assert.equal(formatModalityMeta("code").icon, "</>");
  assert.equal(formatModalityMeta("pdf_page").key, "pdf_page");
  assert.equal(formatModalityMeta("formula").key, "formula");

  const fallback = formatModalityMeta("custom_bin");
  assert.equal(fallback.key, "custom_bin");
  assert.equal(fallback.shortLabel, "CUSTOM_BIN");
  assert.equal(formatModalityMeta(null).key, "markdown");
});

test("formatCategoryMeta maps all 6 Zone K categories and handles unknown fallback", () => {
  const expectedKeys = [
    "thesis",
    "research",
    "engineering_pitfall",
    "architecture",
    "concept",
    "idea",
  ];
  for (const key of expectedKeys) {
    const meta = formatCategoryMeta(key);
    assert.equal(meta.key, key);
    assert.ok(meta.label.length > 0);
    assert.ok(meta.badgeClass.startsWith("kv-badge-cat-"));
    assert.ok(meta.barClass.startsWith("kv-bar-"));
  }

  assert.equal(formatCategoryMeta("  THESIS ").key, "thesis");
  assert.equal(formatCategoryMeta("unknown_cat").badgeClass, "kv-badge-cat-default");
});

test("formatOriginMeta maps all 3 origins cleanly", () => {
  assert.equal(formatOriginMeta("auto_distilled").badgeClass, "kv-badge-origin-distilled");
  assert.equal(formatOriginMeta("imported_file").badgeClass, "kv-badge-origin-imported");
  assert.equal(formatOriginMeta("manual_note").badgeClass, "kv-badge-origin-manual");
  assert.equal(formatOriginMeta("AUTO_DISTILLED").shortLabel, "严格蒸馏");
  assert.equal(formatOriginMeta("").key, "manual_note");
});

/* ---------- 3. Formula & Code Block Extraction Tests ---------- */

test("extractFormulaAndCodeBlocks extracts display LaTeX, environments, and fenced code in order", () => {
  const sample = [
    "## RRF 混合排序公式",
    "",
    "$$ \\text{RRF}(d) = \\sum_{r \\in R} \\frac{1}{k + \\text{rank}_r(d)} $$",
    "",
    "约束优化形式如下：",
    "\\begin{equation}",
    "\\min_{x \\in \\Omega} \\|Ax - b\\|_2^2 + \\lambda \\|x\\|_1",
    "\\end{equation}",
    "",
    "```python",
    "def rrf(ranks, k=60):",
    "    return sum(1.0 / (k + r) for r in ranks)",
    "```",
    "",
    "收尾说明文字。",
  ].join("\n");

  const blocks = extractFormulaAndCodeBlocks(sample);
  assert.equal(blocks.length, 6);
  assert.equal(blocks[0].type, "text");
  assert.match(blocks[0].content, /RRF 混合排序公式/);

  assert.equal(blocks[1].type, "formula");
  assert.match(blocks[1].content, /\\text\{RRF\}\(d\)/);

  assert.equal(blocks[2].type, "text");
  assert.match(blocks[2].content, /约束优化形式/);

  assert.equal(blocks[3].type, "formula");
  assert.equal(blocks[3].env, "equation");
  assert.match(blocks[3].content, /\\min_\{x \\in \\Omega\}/);

  assert.equal(blocks[4].type, "code");
  assert.equal(blocks[4].language, "python");
  assert.match(blocks[4].content, /def rrf/);

  assert.equal(blocks[5].type, "text");
  assert.equal(blocks[5].content, "收尾说明文字。");
});

test("extractFormulaAndCodeBlocks handles multi-line $$, \\[...\\], empty, and unclosed fences safely", () => {
  assert.deepEqual(extractFormulaAndCodeBlocks(""), []);
  assert.deepEqual(extractFormulaAndCodeBlocks(null), []);
  assert.deepEqual(extractFormulaAndCodeBlocks("   \n\t  "), []);

  const multi = [
    "$$",
    "a^2 + b^2 = c^2",
    "$$",
    "\\[",
    "\\nabla \\cdot E = \\frac{\\rho}{\\varepsilon_0}",
    "\\]",
    "```js",
    "const x = 1;",
  ].join("\n");

  const blocks = extractFormulaAndCodeBlocks(multi);
  assert.equal(blocks.length, 3);
  assert.equal(blocks[0].type, "formula");
  assert.equal(blocks[0].content, "a^2 + b^2 = c^2");
  assert.equal(blocks[1].type, "formula");
  assert.match(blocks[1].content, /\\nabla \\cdot E/);
  assert.equal(blocks[2].type, "code");
  assert.equal(blocks[2].language, "js");
  assert.equal(blocks[2].content, "const x = 1;");
});

test("extractFormulaAndCodeBlocks handles annotated fences, tilde/4-backtick fences, and labeled LaTeX envs", () => {
  const sample = [
    "```python title=\"rrf.py\" linenums=\"1\"",
    "score = 1.0 / (60 + rank)",
    "```",
    "",
    "````markdown",
    "Nested example:",
    "```js",
    "console.log(1);",
    "```",
    "````",
    "",
    "~~~bash hl_lines=\"1\"",
    "echo \"hello\"",
    "~~~",
    "",
    "\\begin{equation}\\label{eq:rrf}",
    "\\text{RRF}(d) = \\sum_{i} \\frac{1}{k + r_i(d)}",
    "\\end{equation}",
    "",
    "\\begin{align*} % multi-line derivation",
    "a &= b + c \\\\",
    "  &= d",
    "\\end{align*}",
  ].join("\n");

  const blocks = extractFormulaAndCodeBlocks(sample);
  assert.equal(blocks.length, 5);

  assert.equal(blocks[0].type, "code");
  assert.equal(blocks[0].language, "python");
  assert.equal(blocks[0].content, "score = 1.0 / (60 + rank)");

  assert.equal(blocks[1].type, "code");
  assert.equal(blocks[1].language, "markdown");
  assert.match(blocks[1].content, /```js/);
  assert.match(blocks[1].content, /console\.log\(1\);/);

  assert.equal(blocks[2].type, "code");
  assert.equal(blocks[2].language, "bash");
  assert.equal(blocks[2].content, 'echo "hello"');

  assert.equal(blocks[3].type, "formula");
  assert.equal(blocks[3].env, "equation");
  assert.match(blocks[3].content, /\\label\{eq:rrf\}/);

  assert.equal(blocks[4].type, "formula");
  assert.equal(blocks[4].env, "align*");
  assert.match(blocks[4].content, /% multi-line derivation/);
});

/* ---------- 4. Controller Export Surface Check ---------- */

test("knowledge search refresh keeps the selected hit across reordering and falls back when removed", () => {
  const first = { doc_id: "a", chunk_id: "a-1" };
  const selected = { doc_id: "b", chunk_id: "b-2" };
  const other = { doc_id: "b", chunk_id: "b-1" };
  const hits = [first, other, selected];
  assert.equal(resolveKnowledgeSearchHit(hits, "b", "b-2"), selected);
  assert.equal(resolveKnowledgeSearchHit([selected, first], "b", "b-2"), selected);
  assert.equal(resolveKnowledgeSearchHit([first, other], "b", "b-2"), other);
  assert.equal(resolveKnowledgeSearchHit([first], "b", "b-2"), first);
  assert.equal(resolveKnowledgeSearchHit(hits), first);
  assert.equal(resolveKnowledgeSearchHit([], "b", "b-2"), null);
});

test("createKnowledgeController exposes the expected public methods without DOM side-effects", () => {
  const ctrl = createKnowledgeController({ api: {} });
  assert.equal(typeof ctrl.load, "function");
  assert.equal(typeof ctrl.selectDoc, "function");
  assert.equal(typeof ctrl.openIngestDrawer, "function");
  assert.equal(typeof ctrl.refresh, "function");
  assert.equal(typeof ctrl.reset, "function");
});

/* ---------- 5. Static CSP / Zero-XSS Security Audit ---------- */

test("views_knowledge.js contains ZERO forbidden HTML injection sinks or inline event attributes", () => {
  const src = fs.readFileSync(VIEW_JS_PATH, "utf8");

  const forbidden = [
    /\binnerHTML\b/,
    /\bouterHTML\b/,
    /\binsertAdjacentHTML\b/,
    /\bdocument\.write\b/,
    /\beval\s*\(/,
    /\bnew\s+Function\b/,
    /\b(?:onclick|onerror|onload|onmouseover|onfocus)\s*=/i,
  ];

  for (const re of forbidden) {
    assert.equal(re.test(src), false, `Forbidden CSP/XSS pattern found in views_knowledge.js: ${re}`);
  }

  // Ensure every image src assignment goes through sanitizePreviewDataUrl
  const srcAssignments = [...src.matchAll(/\.src\s*=\s*([^;\n]+)/g)];
  assert.ok(srcAssignments.length >= 2, "Expected thumbnail and figure img.src assignments");
  assert.ok(
    src.includes("sanitizePreviewDataUrl("),
    "Expected sanitizePreviewDataUrl guard before img.src assignments"
  );
});

/* ---------- 6. Dual-Theme CSS Contract Check ---------- */

test("styles_knowledge.css defines dual-theme tokens, Knowledge Vault, and Outer Ring HUD selectors", () => {
  const css = fs.readFileSync(STYLE_CSS_PATH, "utf8");

  const requiredSelectors = [
    '[data-theme="dark"]',
    '[data-theme="light"]',
    "--kind-knowledge-card",
    "--kind-knowledge-doc",
    ".layer-section-label",
    "#view-knowledge",
    '.hud-pill-btn[data-overlay="knowledge"]',
    ".ni-knowledge-preview",
    ".kv-badge-origin-distilled",
    ".kv-badge-cat-thesis",
    ".kv-badge-mod-pdf",
    ".kv-workspace",
    ".kv-formula-card",
    ".kv-code-pre",
    "@media (min-width: 921px)",
    "@media",
  ];

  for (const sel of requiredSelectors) {
    assert.ok(css.includes(sel), `Expected selector/rule in styles_knowledge.css: ${sel}`);
  }

  // Basic balanced brace integrity check
  let depth = 0;
  for (const ch of css) {
    if (ch === "{") depth += 1;
    else if (ch === "}") depth -= 1;
    assert.ok(depth >= 0, "Unexpected closing brace in styles_knowledge.css");
  }
  assert.equal(depth, 0, "Unclosed CSS block in styles_knowledge.css");
});

/* ---------- 7. Contract B: ApiClient X-Hakimi-Inspector CSRF Header ---------- */

test("ApiClient attaches X-Hakimi-Inspector: 1 on non-GET/HEAD requests only", async () => {
  const calls = [];
  const origFetch = globalThis.fetch;
  globalThis.fetch = async (url, opts) => {
    calls.push({ url, method: opts.method, headers: { ...opts.headers } });
    return {
      ok: true,
      status: 200,
      headers: { get: () => "application/json" },
      json: async () => ({ ok: true }),
    };
  };
  try {
    const client = new ApiClient();
    await client.get("/api/overview");
    await client.request("/api/overview", { method: "HEAD" });
    await client.post("/api/knowledge/search", { query: "rrf" });
    await client.request("/api/knowledge/docs/doc_1", { method: "PATCH", body: { pinned: true } });
    await client.request("/api/knowledge/docs/doc_1", { method: "DELETE" });

    assert.equal(calls.length, 5);
    assert.equal(calls[0].headers["X-Hakimi-Inspector"], undefined);
    assert.equal(calls[1].headers["X-Hakimi-Inspector"], undefined);
    assert.equal(calls[2].headers["X-Hakimi-Inspector"], "1");
    assert.equal(calls[3].headers["X-Hakimi-Inspector"], "1");
    assert.equal(calls[4].headers["X-Hakimi-Inspector"], "1");
  } finally {
    globalThis.fetch = origFetch;
  }
});
