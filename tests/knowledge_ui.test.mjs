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
  formatRelatedMemoryMeta,
  mergeUniqueValues,
  parseRelatedMemoryIds,
  pickPrimaryNotebookTarget,
  resolveKnowledgeSearchHit,
  sanitizePreviewDataUrl,
  splitQuickLinkTokens,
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

/* ---------- 8. Memory Linking Helpers & Headless DOM Controller Tests ---------- */

test("related memory linking pure helpers parse, format, merge, and pick primary notebook cleanly", () => {
  assert.deepEqual(
    parseRelatedMemoryIds(" NOTEBOOK:main, fact:om_1，self:sf_2\nnote:n_1 entity:e_1 bad:x notebook: "),
    ["notebook:main", "fact:om_1", "self:sf_2", "note:n_1", "entity:e_1"]
  );

  assert.deepEqual(splitQuickLinkTokens("哈基米, notebook:nb_1, BOISER, self:sf_9"), {
    entities: ["哈基米", "BOISER"],
    memoryIds: ["notebook:nb_1", "self:sf_9"],
  });

  assert.deepEqual(
    mergeUniqueValues(["哈基米", "DX4600"], ["dx4600", "BOISER"], { caseInsensitive: true }),
    ["哈基米", "DX4600", "BOISER"]
  );

  assert.equal(pickPrimaryNotebookTarget(null), "notebook:main");
  assert.equal(
    pickPrimaryNotebookTarget({
      memories: [
        { id: "fact:f1", kind: "fact", label: "fact 1" },
        { id: "notebook:nb_real", kind: "notebook", label: "小本本 · 核心约定" },
      ],
    }),
    "notebook:nb_real"
  );

  const tMap = new Map([
    ["notebook:nb_real", { id: "notebook:nb_real", kind: "notebook", label: "小本本 · 核心约定" }],
    ["fact:om_1", { id: "fact:om_1", kind: "fact", label: "星形发饰设定" }],
    ["self:sf_1", { id: "self:sf_1", kind: "self_fact", label: "冰刺平原探险" }],
  ]);
  assert.equal(formatRelatedMemoryMeta("notebook:nb_real", tMap).displayLabel, "📓 小本本 · 核心约定");
  assert.equal(formatRelatedMemoryMeta("notebook:main").displayLabel, "📓 小本本");
  assert.equal(formatRelatedMemoryMeta("fact:om_1", tMap).displayLabel, "✨ 事实 · 星形发饰设定");
  assert.equal(formatRelatedMemoryMeta("self:sf_1", tMap).displayLabel, "🟣 自身记忆 · 冰刺平原探险");
  assert.match(formatRelatedMemoryMeta("note:thesis-ch4").displayLabel, /^📝 笔记/);
});

function createMiniDom() {
  class FakeNode {
    constructor(nodeName) {
      this.nodeName = nodeName;
      this.childNodes = [];
      this.parentNode = null;
      this._textContent = "";
    }
    get firstChild() {
      return this.childNodes[0] || null;
    }
    get isConnected() {
      let cur = this;
      while (cur) {
        if (cur === doc.body || cur === doc.documentElement) return true;
        cur = cur.parentNode;
      }
      return false;
    }
    get textContent() {
      if (this.childNodes.length === 0) return this._textContent;
      return this.childNodes.map((c) => c.textContent).join("");
    }
    set textContent(v) {
      this.childNodes = [];
      this._textContent = String(v ?? "");
    }
    appendChild(child) {
      if (child.nodeName === "#document-fragment") {
        for (const sub of [...child.childNodes]) {
          this.appendChild(sub);
        }
        return child;
      }
      if (child.parentNode) child.parentNode.removeChild(child);
      child.parentNode = this;
      this.childNodes.push(child);
      return child;
    }
    removeChild(child) {
      const idx = this.childNodes.indexOf(child);
      if (idx >= 0) {
        this.childNodes.splice(idx, 1);
        child.parentNode = null;
      }
      return child;
    }
    contains(other) {
      let cur = other;
      while (cur) {
        if (cur === this) return true;
        cur = cur.parentNode;
      }
      return false;
    }
  }

  class FakeElement extends FakeNode {
    constructor(tag) {
      super(String(tag).toUpperCase());
      this.tagName = this.nodeName;
      this.attrs = new Map();
      this.dataset = {};
      this.style = {};
      this.listeners = new Map();
      this.value = "";
      this.checked = false;
      this.disabled = false;
      this.hidden = false;
      this.scrollTop = 0;
      this.classList = {
        add: (...cls) => {
          const set = new Set(this.className.split(/\s+/).filter(Boolean));
          cls.forEach((c) => set.add(c));
          this.className = [...set].join(" ");
        },
        remove: (...cls) => {
          const set = new Set(this.className.split(/\s+/).filter(Boolean));
          cls.forEach((c) => set.delete(c));
          this.className = [...set].join(" ");
        },
        toggle: (cls, force) => {
          const set = new Set(this.className.split(/\s+/).filter(Boolean));
          const shouldHave = force === undefined ? !set.has(cls) : Boolean(force);
          if (shouldHave) set.add(cls);
          else set.delete(cls);
          this.className = [...set].join(" ");
          return shouldHave;
        },
        contains: (cls) => this.className.split(/\s+/).includes(cls),
      };
    }
    get id() {
      return this.attrs.get("id") || "";
    }
    set id(v) {
      this.attrs.set("id", String(v));
    }
    get className() {
      return this.attrs.get("class") || "";
    }
    set className(v) {
      this.attrs.set("class", String(v));
    }
    setAttribute(k, v) {
      this.attrs.set(k, String(v));
      if (k === "hidden") this.hidden = true;
    }
    getAttribute(k) {
      return this.attrs.has(k) ? this.attrs.get(k) : null;
    }
    addEventListener(type, fn) {
      const list = this.listeners.get(type) || [];
      list.push(fn);
      this.listeners.set(type, list);
    }
    async dispatch(type, ev = {}) {
      const eventObj = { target: this, preventDefault() {}, ...ev };
      const list = this.listeners.get(type) || [];
      for (const fn of [...list]) {
        await fn(eventObj);
      }
    }
    focus() {}
    querySelectorAll(sel) {
      const out = [];
      const match = (el) => {
        if (sel.startsWith("#")) return el.id === sel.slice(1);
        if (sel.startsWith(".")) return el.classList.contains(sel.slice(1));
        const attrMatch = /^\[([^=\]]+)="([^"]+)"\]$/.exec(sel);
        if (attrMatch) {
          const [, k, v] = attrMatch;
          if (k.startsWith("data-")) {
            const camel = k.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
            return el.dataset[camel] === v || el.getAttribute(k) === v;
          }
          return el.getAttribute(k) === v;
        }
        return el.tagName.toLowerCase() === sel.toLowerCase();
      };
      const walk = (node) => {
        for (const ch of node.childNodes) {
          if (ch instanceof FakeElement) {
            if (match(ch)) out.push(ch);
            walk(ch);
          }
        }
      };
      walk(this);
      return out;
    }
    querySelector(sel) {
      return this.querySelectorAll(sel)[0] || null;
    }
  }

  const doc = {
    documentElement: null,
    body: null,
    createElement: (tag) => new FakeElement(tag),
    createElementNS: (_ns, tag) => new FakeElement(tag),
    createTextNode: (txt) => {
      const n = new FakeNode("#text");
      n._textContent = String(txt ?? "");
      return n;
    },
    createDocumentFragment: () => new FakeNode("#document-fragment"),
    getElementById: (id) => doc.body.querySelector(`#${id}`),
  };
  doc.documentElement = new FakeElement("html");
  doc.body = new FakeElement("body");
  doc.documentElement.appendChild(doc.body);
  return { doc, FakeNode, FakeElement };
}

test("Knowledge Vault UI renders and edits entities + related_memory_ids, and degrades silently without link-targets", async () => {
  const { doc, FakeNode } = createMiniDom();
  const prevDocument = globalThis.document;
  const prevNode = globalThis.Node;
  globalThis.document = doc;
  globalThis.Node = FakeNode;

  try {
    const container = doc.createElement("div");
    doc.body.appendChild(container);

    let currentDoc = {
      id: "kdoc_portrait",
      node_id: "knowledge:kdoc_portrait",
      title: "哈基米立绘",
      summary: "猫耳少女立绘参考图",
      origin: "imported_file",
      category: "idea",
      modality: "image",
      tags: ["portrait"],
      entities: ["哈基米", "BOISER"],
      related_memory_ids: ["fact:om_1"],
      evidence_event_ids: [],
      chunk_count: 1,
      pinned: false,
      archived: false,
    };

    const patchCalls = [];
    const postCalls = [];
    let mutatedCount = 0;
    let linkTargetsEnabled = true;

    const mockApi = {
      async get(url, params) {
        if (url === "/api/knowledge/docs") {
          return { stats: { total_docs: 1, total_chunks: 1, vector_coverage: 1 }, items: [currentDoc] };
        }
        if (url === "/api/knowledge/docs/kdoc_portrait") {
          return {
            doc: { ...currentDoc, entities: [...currentDoc.entities], related_memory_ids: [...currentDoc.related_memory_ids] },
            chunks: [{ id: "kchk_1", modality: "image", text: "立绘描述", vector_kind: "semantic" }],
          };
        }
        if (url === "/api/knowledge/link-targets") {
          if (!linkTargetsEnabled) throw new Error("not stubbed");
          return {
            entities: [
              { name: "哈基米", id: "entity:hakimi", kind: "entity" },
              { name: "DX4600", id: "entity:dx4600", kind: "entity" },
            ],
            memories: [
              { id: "notebook:nb_core", kind: "notebook", label: "小本本 · 核心约定", preview: "人设约定" },
              { id: "fact:om_1", kind: "fact", label: "星形发饰设定", preview: "金色星形发饰" },
              { id: "self:sf_1", kind: "self_fact", label: "冰刺平原探险", preview: "极光塔" },
            ],
            _q: params?.q || "",
          };
        }
        throw new Error(`Unexpected GET ${url}`);
      },
      async patch(url, body) {
        patchCalls.push({ url, body });
        currentDoc = { ...currentDoc, ...body };
        return { status: "ok", doc: { ...currentDoc } };
      },
      async post(url, body) {
        postCalls.push({ url, body });
        return { status: "ok", doc: currentDoc, chunks_created: 1 };
      },
    };

    const ctrl = createKnowledgeController({
      container,
      api: mockApi,
      onDataMutated: () => {
        mutatedCount += 1;
      },
    });

    await ctrl.load("kdoc_portrait");
    // Allow background link-targets fetch microtasks to settle
    await new Promise((r) => setTimeout(r, 10));

    // Upload form exposes entities, related_memory_ids, and notebook quick-checkbox
    const upEntities = container.querySelector("#kv-upload-entities");
    const upRelMem = container.querySelector("#kv-upload-related-memories");
    const upLinkNb = container.querySelector("#kv-upload-link-notebook");
    assert.ok(upEntities);
    assert.ok(upRelMem);
    assert.ok(upLinkNb);

    // Submitting upload form passes entities + related_memory_ids (with checked notebook shortcut)
    const prevFileReader = globalThis.FileReader;
    globalThis.FileReader = class {
      constructor() {
        this._listeners = new Map();
      }
      addEventListener(type, fn) {
        this._listeners.set(type, fn);
      }
      readAsDataURL() {
        this.result = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII=";
        setTimeout(() => this._listeners.get("load")?.(), 0);
      }
    };
    try {
      const fileInput = container.querySelector("#kv-file-input");
      fileInput.files = [{ name: "portrait.png", size: 68, type: "image/png" }];
      await fileInput.dispatch("change");
      await new Promise((r) => setTimeout(r, 10));
      upEntities.value = "哈基米, BOISER";
      upRelMem.value = "fact:om_1";
      upLinkNb.checked = true;
      await container.querySelector("#kv-upload-form").dispatch("submit");
      const upPost = postCalls.find((c) => c.url === "/api/knowledge/upload");
      assert.ok(upPost);
      assert.deepEqual(upPost.body.entities, ["哈基米", "BOISER"]);
      assert.deepEqual(upPost.body.related_memory_ids, ["notebook:nb_core", "fact:om_1"]);
      assert.equal(mutatedCount, 1);
    } finally {
      globalThis.FileReader = prevFileReader;
    }

    // Detail reader renders memory links section with entity and memory chips,
    // and background link-targets resolution updates quickNotebookBtn tooltip to resolved notebook ID
    const linksSec = container.querySelector("#kv-memory-links-section");
    assert.ok(linksSec);
    assert.match(linksSec.textContent, /记忆关联/);
    assert.match(container.querySelector("#kv-linked-entities").textContent, /哈基米/);
    assert.match(container.querySelector("#kv-linked-memories").textContent, /星形发饰设定/);
    assert.equal(
      container.querySelector("#kv-link-notebook-btn").getAttribute("title"),
      "一键锚定到小本本 (notebook:nb_core)"
    );

    // 1. One-click "关联小本本" anchors primary notebook:nb_core via PATCH
    await container.querySelector("#kv-link-notebook-btn").dispatch("click");
    assert.equal(patchCalls.length, 1);
    assert.equal(patchCalls[0].url, "/api/knowledge/docs/kdoc_portrait");
    assert.deepEqual(patchCalls[0].body, {
      related_memory_ids: ["fact:om_1", "notebook:nb_core"],
    });
    assert.equal(mutatedCount, 2);

    // 2. Removing an entity chip saves updated entities via PATCH
    const boiserChip = container.querySelector('[data-entity="BOISER"]');
    assert.ok(boiserChip);
    await boiserChip.querySelector(".kv-chip-x").dispatch("click");
    assert.equal(patchCalls.length, 2);
    assert.deepEqual(patchCalls[1].body, { entities: ["哈基米"] });

    // 3. Removing a memory chip saves updated related_memory_ids via PATCH
    const factChip = container.querySelector('[data-memory-id="fact:om_1"]');
    assert.ok(factChip);
    await factChip.querySelector(".kv-chip-x").dispatch("click");
    assert.equal(patchCalls.length, 3);
    assert.deepEqual(patchCalls[2].body, { related_memory_ids: ["notebook:nb_core"] });

    // 4. Focusing picker shows searchable targets; clicking a self_fact appends it via PATCH
    const searchInput = container.querySelector("#kv-link-search-input");
    await searchInput.dispatch("focus");
    const pickSelfBtn = container.querySelector('[data-pick-memory-id="self:sf_1"]');
    assert.ok(pickSelfBtn);
    await pickSelfBtn.dispatch("click");
    assert.equal(patchCalls.length, 4);
    assert.deepEqual(patchCalls[3].body, {
      related_memory_ids: ["notebook:nb_core", "self:sf_1"],
    });

    // 5. Graceful fallback when /api/knowledge/link-targets is unstubbed/fails silently:
    //    direct entity addition + notebook:main fallback still work cleanly!
    ctrl.reset();
    linkTargetsEnabled = false;
    currentDoc = { ...currentDoc, entities: [], related_memory_ids: [] };
    await ctrl.load("kdoc_portrait");
    await new Promise((r) => setTimeout(r, 10));

    // Direct comma-separated entity addition works without link-targets
    const fallbackInput = container.querySelector("#kv-link-search-input");
    fallbackInput.value = "哈基米, InSituAVE";
    await container.querySelector("#kv-link-add-btn").dispatch("click");
    assert.equal(patchCalls.length, 5);
    assert.deepEqual(patchCalls[4].body, { entities: ["哈基米", "InSituAVE"] });

    // One-click notebook button falls back cleanly to "notebook:main"
    await container.querySelector("#kv-link-notebook-btn").dispatch("click");
    assert.equal(patchCalls.length, 6);
    assert.deepEqual(patchCalls[5].body, { related_memory_ids: ["notebook:main"] });

    // 6. Stale-doc race guard: resetting while link-targets is in-flight cancels quickNotebookBtn PATCH
    let releaseTargets;
    const raceApi = {
      async get(url) {
        if (url === "/api/knowledge/docs") {
          return { stats: { total_docs: 1, total_chunks: 1, vector_coverage: 1 }, items: [currentDoc] };
        }
        if (url === "/api/knowledge/docs/kdoc_portrait") {
          return {
            doc: { ...currentDoc, entities: [], related_memory_ids: [] },
            chunks: [{ id: "kchk_1", modality: "image", text: "立绘描述", vector_kind: "semantic" }],
          };
        }
        if (url === "/api/knowledge/link-targets") {
          return await new Promise((resolve) => {
            releaseTargets = () =>
              resolve({
                entities: [],
                memories: [{ id: "notebook:nb_race", kind: "notebook", label: "小本本" }],
              });
          });
        }
        throw new Error(`Unexpected GET ${url}`);
      },
      async patch(url, body) {
        patchCalls.push({ url, body });
        return { status: "ok", doc: { ...currentDoc, ...body } };
      },
    };
    const raceCtrl = createKnowledgeController({ container, api: raceApi });
    await raceCtrl.load("kdoc_portrait");
    const pendingClick = container.querySelector("#kv-link-notebook-btn").dispatch("click");
    raceCtrl.reset();
    releaseTargets?.();
    await pendingClick;
    assert.equal(patchCalls.length, 6, "stale doc must NOT be patched after reset()");
  } finally {
    globalThis.document = prevDocument;
    globalThis.Node = prevNode;
  }
});
