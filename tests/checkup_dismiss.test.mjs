/** Node-only unit tests for "均有效 · 非重复 (Keep Both)" duplicate-fact dismissal & undo drawer. */
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import { extractCheckupOverlay } from "../src/hakimi_memory/inspector_ui/constellation.js";
import { createCheckupController } from "../src/hakimi_memory/inspector_ui/views_overview_checkup.js";
import { createGraphHudController } from "../src/hakimi_memory/inspector_ui/graph_hud.js";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const UI_DIR = path.resolve(__dirname, "../src/hakimi_memory/inspector_ui");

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
    append(...items) {
      for (const item of items) {
        if (item === null || item === undefined || item === false) continue;
        if (item instanceof FakeNode) this.appendChild(item);
        else this.appendChild(doc.createTextNode(String(item)));
      }
    }
    replaceChildren(...items) {
      while (this.firstChild) this.removeChild(this.firstChild);
      this.append(...items);
    }
    removeChild(child) {
      const idx = this.childNodes.indexOf(child);
      if (idx >= 0) {
        this.childNodes.splice(idx, 1);
        child.parentNode = null;
      }
      return child;
    }
    remove() {
      if (this.parentNode) this.parentNode.removeChild(this);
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
      this.style = {
        setProperty: (k, v) => {
          this.style[k] = String(v);
        },
      };
      this.listeners = new Map();
      this.value = "";
      this.checked = false;
      this.disabled = false;
      this.hidden = false;
      this.scrollTop = 0;
      this.tabIndex = 0;
      this.offsetParent = {};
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
    get title() {
      return this.attrs.get("title") || "";
    }
    set title(v) {
      this.attrs.set("title", String(v));
    }
    setAttribute(k, v) {
      this.attrs.set(k, String(v));
      if (k === "hidden") this.hidden = true;
      if (k === "disabled") this.disabled = true;
    }
    getAttribute(k) {
      return this.attrs.has(k) ? this.attrs.get(k) : null;
    }
    hasAttribute(k) {
      return this.attrs.has(k);
    }
    getBoundingClientRect() {
      return { top: 0, left: 0, right: 0, bottom: 0, width: 0, height: 0 };
    }
    getClientRects() {
      return this.hidden ? [] : [{ width: 10, height: 10 }];
    }
    closest(sel) {
      let cur = this;
      while (cur && cur instanceof FakeElement) {
        if (matchesSimpleSelector(cur, sel)) return cur;
        cur = cur.parentNode;
      }
      return null;
    }
    matches(sel) {
      return matchesSimpleSelector(this, sel);
    }
    addEventListener(type, fn) {
      const list = this.listeners.get(type) || [];
      list.push(fn);
      this.listeners.set(type, list);
    }
    removeEventListener(type, fn) {
      const list = this.listeners.get(type) || [];
      const idx = list.indexOf(fn);
      if (idx >= 0) list.splice(idx, 1);
    }
    async dispatch(type, ev = {}) {
      const eventObj = {
        target: this,
        preventDefault() {},
        stopPropagation() {},
        ...ev,
      };
      const list = this.listeners.get(type) || [];
      for (const fn of [...list]) {
        await fn(eventObj);
      }
    }
    focus() {
      doc.activeElement = this;
    }
    querySelectorAll(sel) {
      const out = [];
      const parts = sel.split(",").map((s) => s.trim()).filter(Boolean);
      const walk = (node) => {
        for (const ch of node.childNodes) {
          if (ch instanceof FakeElement) {
            if (parts.some((p) => matchesSimpleSelector(ch, p))) out.push(ch);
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

  function matchesSimpleSelector(el, sel) {
    if (!sel) return false;
    if (sel.includes(" ")) {
      const tokens = sel.trim().split(/\s+/);
      const last = tokens[tokens.length - 1];
      if (!matchesSimpleSelector(el, last)) return false;
      let cur = el.parentNode;
      for (let i = tokens.length - 2; i >= 0; i -= 1) {
        let found = false;
        while (cur && cur instanceof FakeElement) {
          if (matchesSimpleSelector(cur, tokens[i])) {
            found = true;
            cur = cur.parentNode;
            break;
          }
          cur = cur.parentNode;
        }
        if (!found) return false;
      }
      return true;
    }
    if (sel.startsWith("#")) return el.id === sel.slice(1);
    if (sel.startsWith(".")) return el.classList.contains(sel.slice(1));
    if (sel === "[hidden]") return Boolean(el.hidden || el.hasAttribute("hidden"));
    if (sel === "[inert]") return el.hasAttribute("inert");
    if (sel === "[aria-hidden='true']") return el.getAttribute("aria-hidden") === "true";
    if (sel === ":disabled") return Boolean(el.disabled);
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
  }

  const docListeners = new Map();
  const doc = {
    documentElement: null,
    body: null,
    activeElement: null,
    hidden: false,
    createElement: (tag) => new FakeElement(tag),
    createElementNS: (_ns, tag) => new FakeElement(tag),
    createTextNode: (txt) => {
      const n = new FakeNode("#text");
      n._textContent = String(txt ?? "");
      return n;
    },
    createDocumentFragment: () => new FakeNode("#document-fragment"),
    getElementById: (id) => doc.body.querySelector(`#${id}`),
    querySelector: (sel) => doc.body.querySelector(sel),
    querySelectorAll: (sel) => doc.body.querySelectorAll(sel),
    addEventListener: (type, fn) => {
      const list = docListeners.get(type) || [];
      list.push(fn);
      docListeners.set(type, list);
    },
    removeEventListener: (type, fn) => {
      const list = docListeners.get(type) || [];
      const idx = list.indexOf(fn);
      if (idx >= 0) list.splice(idx, 1);
    },
  };
  doc.documentElement = new FakeElement("html");
  doc.body = new FakeElement("body");
  doc.documentElement.appendChild(doc.body);

  const storage = new Map();
  const win = {
    innerWidth: 1280,
    innerHeight: 800,
    devicePixelRatio: 1,
    location: { search: "", hash: "", href: "http://localhost:12151/" },
    history: { state: null, replaceState() {} },
    localStorage: {
      getItem: (k) => (storage.has(k) ? storage.get(k) : null),
      setItem: (k, v) => storage.set(k, String(v)),
      removeItem: (k) => storage.delete(k),
    },
    setTimeout: (fn, ms) => setTimeout(fn, ms),
    clearTimeout: (id) => clearTimeout(id),
    requestAnimationFrame: (fn) => setTimeout(() => fn(Date.now()), 0),
    cancelAnimationFrame: (id) => clearTimeout(id),
    addEventListener() {},
    removeEventListener() {},
    getComputedStyle: () => ({ display: "block", visibility: "visible", position: "static" }),
  };

  return { doc, win, FakeNode, FakeElement };
}

function installDomEnv(env) {
  const prev = {
    document: globalThis.document,
    window: globalThis.window,
    Node: globalThis.Node,
    Element: globalThis.Element,
  };
  globalThis.document = env.doc;
  globalThis.window = env.win;
  globalThis.Node = env.FakeNode;
  globalThis.Element = env.FakeElement;
  return () => {
    globalThis.document = prev.document;
    globalThis.window = prev.window;
    globalThis.Node = prev.Node;
    globalThis.Element = prev.Element;
  };
}

function mountCheckupDom(doc) {
  const checkupContent = doc.createElement("div");
  checkupContent.id = "checkup-content";
  const rerunBtn = doc.createElement("button");
  rerunBtn.id = "checkup-rerun-btn";
  const modal = doc.createElement("div");
  modal.id = "supersede-modal";
  modal.hidden = true;
  const modalCard = doc.createElement("div");
  modalCard.className = "modal-card";
  const modalClose = doc.createElement("button");
  modalClose.id = "supersede-modal-close";
  const modalBody = doc.createElement("div");
  modalBody.id = "supersede-modal-body";
  const modalFooter = doc.createElement("div");
  modalFooter.id = "supersede-modal-footer";
  modalCard.append(modalClose, modalBody, modalFooter);
  modal.appendChild(modalCard);

  const toastContainer = doc.createElement("div");
  toastContainer.id = "toast-container";

  doc.body.append(checkupContent, rerunBtn, modal, toastContainer);
  return { checkupContent, rerunBtn, modal, modalBody, modalFooter, toastContainer };
}

function makeDuplicateCheckupReport({ items = [], dismissedItems = [] } = {}) {
  const hasDup = items.length > 0;
  return {
    status: hasDup ? "degraded" : "healthy",
    health_score: hasDup ? 88 : 100,
    generated_at: 1735689600,
    summary_counts: {
      total_checks: 1,
      critical: 0,
      warn: hasDup ? 1 : 0,
      total_issues: items.length,
    },
    contradictions: [],
    checks: [
      {
        id: "duplicate_facts",
        title: "重复语义事实检测",
        status: hasDup ? "warn" : "ok",
        severity: "warn",
        count: items.length,
        score_penalty: hasDup ? 12 : 0,
        can_autofix: true,
        summary: hasDup ? `发现 ${items.length} 对高度相似事实` : "未发现重复事实",
        metrics: {
          candidate_pairs: items.length,
          dismissed_pairs: dismissedItems.length,
        },
        items,
        dismissed_items: dismissedItems,
      },
    ],
  };
}

/* ---------- 1. Supersede Dry-Run Modal: Keep Both flow + error recovery ---------- */

test("Supersede Dry-Run modal renders Keep Both button, posts dismiss, closes modal, refreshes checkup, and notifies onDataMutated", async () => {
  const env = createMiniDom();
  const restore = installDomEnv(env);
  try {
    const dom = mountCheckupDom(env.doc);
    const postCalls = [];
    let checkupGets = 0;
    let mutatedCalls = 0;
    let resolveDismiss = null;
    let dismissShouldFail = false;

    const reportAfter = makeDuplicateCheckupReport({
      items: [],
      dismissedItems: [
        {
          fact_a_id: "f_dup_1",
          fact_b_id: "f_can_1",
          fact_a_topic: "前端规范",
          fact_b_topic: "后端规范",
          fact_a_active: true,
          fact_b_active: true,
          reason: "user_keep_both",
          created_at: 1735689600,
        },
      ],
    });

    const api = {
      async get(url) {
        if (url === "/api/checkup") {
          checkupGets += 1;
          return reportAfter;
        }
        throw new Error(`Unexpected GET ${url}`);
      },
      async post(url, body) {
        postCalls.push({ url, body });
        if (url === "/api/checkup/supersede-fact" && body.dry_run) {
          return {
            duplicate_fact: { id: body.duplicate_fact_id, topic: "前端规范", text: "前端使用 ESM" },
            canonical_fact: { id: body.canonical_fact_id, topic: "后端规范", text: "后端使用 Python" },
            merged_evidence_ids: [],
            actions: ["mark superseded_by"],
          };
        }
        if (url === "/api/checkup/dismiss-duplicate") {
          if (dismissShouldFail) {
            throw new Error("network timeout");
          }
          return await new Promise((resolve) => {
            resolveDismiss = () =>
              resolve({
                dismissed: true,
                already_dismissed: false,
                fact_a_id: body.fact_id_a,
                fact_b_id: body.fact_id_b,
                reason: body.reason,
                created_at: 1735689600,
                layer0_untouched: true,
                both_facts_active: true,
              });
          });
        }
        throw new Error(`Unexpected POST ${url}`);
      },
    };

    const ctrl = createCheckupController({
      api,
      onDataMutated: () => {
        mutatedCalls += 1;
      },
    });

    await ctrl.openSupersedeDryRun("f_dup_1", "f_can_1");
    assert.equal(dom.modal.hidden, false);

    const buttons = dom.modalFooter.querySelectorAll("button");
    assert.equal(buttons.length, 4);
    const keepBothBtn = buttons.find((b) => b.classList.contains("btn-keep-both"));
    const swapBtn = buttons.find((b) => b.textContent.includes("交换保留方向"));
    const confirmBtn = buttons.find((b) => b.classList.contains("btn-primary"));
    assert.ok(keepBothBtn, "Expected Keep Both button in supersede modal footer");
    assert.equal(keepBothBtn.textContent, "✓ 均有效 · 非重复 (Keep Both)");
    assert.equal(
      keepBothBtn.title,
      "两条事实均不过时、互不替代：永久保留双活跃状态并忽略此重复告警（可在体检页随时撤销）"
    );

    // Error path restores all 3 buttons and keeps modal open
    dismissShouldFail = true;
    await keepBothBtn.dispatch("click");
    assert.equal(dom.modal.hidden, false);
    assert.equal(keepBothBtn.disabled, false);
    assert.equal(swapBtn.disabled, false);
    assert.equal(confirmBtn.disabled, false);
    assert.equal(keepBothBtn.textContent, "✓ 均有效 · 非重复 (Keep Both)");
    assert.equal(mutatedCalls, 0);

    // Success path: disables all 3 buttons while in-flight, then closes modal & refreshes
    dismissShouldFail = false;
    const clickPromise = keepBothBtn.dispatch("click");
    assert.equal(keepBothBtn.disabled, true);
    assert.equal(swapBtn.disabled, true);
    assert.equal(confirmBtn.disabled, true);
    assert.equal(keepBothBtn.textContent, "正在标记...");

    resolveDismiss();
    await clickPromise;

    const dismissCalls = postCalls.filter((c) => c.url === "/api/checkup/dismiss-duplicate");
    assert.equal(dismissCalls.length, 2);
    assert.deepEqual(dismissCalls[1].body, {
      fact_id_a: "f_dup_1",
      fact_id_b: "f_can_1",
      reason: "user_keep_both",
    });
    assert.equal(dom.modal.hidden, true);
    assert.equal(checkupGets, 1);
    assert.equal(mutatedCalls, 1);
    assert.match(dom.toastContainer.textContent, /已确认两条事实均有效（非重复）/);
  } finally {
    restore();
  }
});

/* ---------- 2. Checkup Table: renders both buttons and posts dismiss ---------- */

test("Checkup duplicate_facts table renders both Dry-Run and Keep Both buttons inside .dup-actions and posts dismiss", async () => {
  const env = createMiniDom();
  const restore = installDomEnv(env);
  try {
    const dom = mountCheckupDom(env.doc);
    const postCalls = [];
    let mutatedCalls = 0;
    let dismissed = false;

    const pairItem = {
      duplicate_fact_id: "f_a",
      canonical_fact_id: "f_b",
      duplicate_topic: "数据库配置 A",
      canonical_topic: "数据库配置 B",
      duplicate_text: "Zone 2 owner.sqlite3 使用 Fernet 加密",
      canonical_text: "Zone 1 session db 使用独立 Fernet 密钥",
      similarity: 0.91,
      match_type: "semantic",
      duplicate_heat: 3,
      canonical_heat: 5,
      duplicate_evidence_count: 1,
      canonical_evidence_count: 2,
    };

    const api = {
      async get(url) {
        if (url === "/api/checkup") {
          return dismissed
            ? makeDuplicateCheckupReport({
                items: [],
                dismissedItems: [
                  {
                    fact_a_id: "f_a",
                    fact_b_id: "f_b",
                    fact_a_topic: "数据库配置 A",
                    fact_b_topic: "数据库配置 B",
                    fact_a_active: true,
                    fact_b_active: true,
                    reason: "user_keep_both",
                    created_at: 1735689600,
                  },
                ],
              })
            : makeDuplicateCheckupReport({ items: [pairItem], dismissedItems: [] });
        }
        throw new Error(`Unexpected GET ${url}`);
      },
      async post(url, body) {
        postCalls.push({ url, body });
        if (url === "/api/checkup/dismiss-duplicate") {
          dismissed = true;
          return {
            dismissed: true,
            already_dismissed: false,
            fact_a_id: body.fact_id_a,
            fact_b_id: body.fact_id_b,
            reason: body.reason,
            created_at: 1735689600,
            layer0_untouched: true,
            both_facts_active: true,
          };
        }
        throw new Error(`Unexpected POST ${url}`);
      },
    };

    const ctrl = createCheckupController({
      api,
      onDataMutated: () => {
        mutatedCalls += 1;
      },
    });

    await ctrl.load(false);

    const actionsWrap = dom.checkupContent.querySelector(".dup-actions");
    assert.ok(actionsWrap, "Expected .dup-actions container in duplicate_facts row");
    const rowBtns = actionsWrap.querySelectorAll("button");
    assert.equal(rowBtns.length, 2);
    assert.equal(rowBtns[0].textContent, "预览合并 (Dry-Run)");
    assert.equal(rowBtns[1].textContent, "均有效 (非重复)");
    assert.ok(rowBtns[1].classList.contains("btn-keep-both"));
    assert.ok(rowBtns[1].classList.contains("btn-sm"));

    await rowBtns[1].dispatch("click");

    assert.equal(postCalls.length, 1);
    assert.equal(postCalls[0].url, "/api/checkup/dismiss-duplicate");
    assert.deepEqual(postCalls[0].body, {
      fact_id_a: "f_a",
      fact_id_b: "f_b",
      reason: "user_keep_both",
    });
    assert.equal(mutatedCalls, 1);

    // After refresh, table disappears and dismissed drawer is shown
    assert.equal(dom.checkupContent.querySelector(".dup-actions"), null);
    const details = dom.checkupContent.querySelector(".check-dismissed-details");
    assert.ok(details, "Expected dismissed pairs drawer after reload");
  } finally {
    restore();
  }
});

/* ---------- 3. Dismissed pairs drawer renders when items is empty & undo posts undismiss ---------- */

test("duplicate_facts card renders dismissed_items drawer even when items is empty (status=ok) and undo posts undismiss", async () => {
  const env = createMiniDom();
  const restore = installDomEnv(env);
  try {
    const dom = mountCheckupDom(env.doc);
    const postCalls = [];
    let mutatedCalls = 0;
    let checkupGets = 0;
    let isDismissed = true;

    const api = {
      async get(url) {
        if (url === "/api/checkup") {
          checkupGets += 1;
          return isDismissed
            ? makeDuplicateCheckupReport({
                items: [],
                dismissedItems: [
                  {
                    fact_a_id: "fact_alpha",
                    fact_b_id: "fact_beta",
                    fact_a_topic: "主题 Alpha",
                    fact_b_topic: "主题 Beta",
                    fact_a_active: true,
                    fact_b_active: true,
                    reason: "user_keep_both",
                    created_at: 1735689600,
                  },
                ],
              })
            : makeDuplicateCheckupReport({
                items: [
                  {
                    duplicate_fact_id: "fact_alpha",
                    canonical_fact_id: "fact_beta",
                    duplicate_topic: "主题 Alpha",
                    canonical_topic: "主题 Beta",
                    duplicate_text: "A",
                    canonical_text: "B",
                    similarity: 0.9,
                  },
                ],
                dismissedItems: [],
              });
        }
        throw new Error(`Unexpected GET ${url}`);
      },
      async post(url, body) {
        postCalls.push({ url, body });
        if (url === "/api/checkup/undismiss-duplicate") {
          isDismissed = false;
          return {
            undismissed: true,
            was_dismissed: true,
            fact_a_id: body.fact_id_a,
            fact_b_id: body.fact_id_b,
            layer0_untouched: true,
          };
        }
        throw new Error(`Unexpected POST ${url}`);
      },
    };

    const ctrl = createCheckupController({
      api,
      onDataMutated: () => {
        mutatedCalls += 1;
      },
    });

    await ctrl.load(false);
    assert.equal(checkupGets, 1);

    const dupCard = dom.checkupContent.querySelector('[data-check="duplicate_facts"]');
    assert.ok(dupCard, "Expected duplicate_facts card even when status=ok");
    assert.match(dupCard.querySelector(".check-card-header").textContent, /已忽略 1 对/);

    const details = dupCard.querySelector(".check-dismissed-details");
    assert.ok(details, "Expected .check-dismissed-details drawer even when items is empty");
    const summary = details.querySelector("summary");
    assert.equal(summary.textContent, "已确认均有效 · 非重复 (1 对)");
    assert.match(details.textContent, /主题 Alpha/);
    assert.match(details.textContent, /主题 Beta/);
    assert.match(details.textContent, /fact_alpha/);
    assert.match(details.textContent, /fact_beta/);

    const undoBtn = details.querySelector(".check-undismiss-btn");
    assert.ok(undoBtn);
    assert.equal(undoBtn.textContent, "撤销忽略");

    await undoBtn.dispatch("click");

    assert.equal(postCalls.length, 1);
    assert.equal(postCalls[0].url, "/api/checkup/undismiss-duplicate");
    assert.deepEqual(postCalls[0].body, {
      fact_id_a: "fact_alpha",
      fact_id_b: "fact_beta",
    });
    assert.equal(checkupGets, 2);
    assert.equal(mutatedCalls, 1);
    // Card now shows the restored duplicate pair row
    assert.ok(dom.checkupContent.querySelector(".dup-actions"));
  } finally {
    restore();
  }
});

/* ---------- 4. Constellation Node Inspector duplicate issue dismissal ---------- */

function mountGraphHudDom(doc) {
  const ids = [
    ["div", "graph-tooltip"],
    ["div", "graph-state-card"],
    ["aside", "node-inspector"],
    ["div", "node-inspector-body"],
    ["h3", "node-inspector-title"],
    ["div", "node-inspector-badges"],
    ["button", "node-inspector-close"],
    ["button", "node-inspector-pin"],
    ["div", "hud-layer-filters"],
    ["aside", "hud-left-rail"],
    ["button", "hud-left-rail-toggle"],
    ["span", "hud-graph-stats"],
    ["button", "btn-xray-toggle"],
    ["span", "xray-score-text"],
    ["div", "hud-xray-banner"],
    ["span", "hud-xray-banner-text"],
    ["button", "hud-xray-open-checkup"],
    ["input", "timeline-slider"],
    ["path", "timeline-bars"],
    ["use", "timeline-elapsed"],
    ["button", "timeline-play"],
    ["button", "timeline-live-btn"],
    ["span", "timeline-readout"],
    ["span", "timeline-count"],
    ["div", "toast-container"],
    ["div", "map-layout"],
    ["div", "topic-info"],
    ["select", "topic-picker"],
    ["div", "topic-labels"],
    ["button", "topic-back"],
    ["div", "topic-tools"],
    ["div", "label-tools"],
    ["button", "layout-orbit"],
    ["button", "layout-topics"],
    ["div", "nebula-labels"],
    ["select", "nebula-more"],
    ["button", "dialogue-toggle"],
    ["section", "dialogue-browser"],
    ["button", "dialogue-browser-close"],
    ["input", "dialogue-filter"],
    ["span", "dialogue-count"],
    ["div", "dialogue-list"],
    ["div", "dialogue-modes"],
    ["button", "episode-mode"],
    ["button", "followup-mode"],
    ["button", "conversation-mode"],
    ["div", "dialogue-stage"],
  ];
  const map = {};
  for (const [tag, id] of ids) {
    const node = doc.createElement(tag);
    node.id = id;
    if (
      id === "node-inspector" ||
      id === "graph-tooltip" ||
      id === "hud-xray-banner" ||
      id === "dialogue-browser" ||
      id === "dialogue-stage"
    ) {
      node.hidden = true;
    }
    if (id === "timeline-play") {
      node.appendChild(doc.createElement("path"));
    }
    doc.body.appendChild(node);
    map[id] = node;
  }
  return map;
}

function makeFakeGraph(nodes, edges) {
  const nodeById = new Map(nodes.map((n) => [n.id, n]));
  const g = {
    nodes,
    edges,
    nodeById,
    duplicateNodes: new Set(
      edges.filter((e) => e.kind === "duplicate").flatMap((e) => [e.source, e.target])
    ),
    callbacks: {},
    atlas: { enabled: false, focus: null, index: null, groups: [], groupsOf: () => [], contains: () => true, refresh() {} },
    searchHits: new Map(),
    timeRange: { now_ts: 1735689600 },
    viewportInsets: { top: 64, right: 16, bottom: 16, left: 16 },
    selectedId: null,
    onlyIssues: false,
    externalLabels: true,
    _visibilityRev: 0,
    setViewportInsets(v) { this.viewportInsets = v; },
    setOnlyIssues(v) { this.onlyIssues = Boolean(v); },
    setVisibleKinds() {},
    setXrayMode() {},
    setAsOfTimestamp() {},
    setShowKnowledgeRing() {},
    setDomainView() {},
    setEpisodeFocus() {},
    setConversationFocus() {},
    fitToView() {},
    setData(data) {
      this.nodes = Array.isArray(data?.nodes) ? data.nodes.map((n) => ({ ...n, issues: Array.isArray(n.issues) ? [...n.issues] : [] })) : [];
      this.edges = Array.isArray(data?.edges) ? data.edges.map((e) => ({ ...e })) : [];
      this.nodeById = new Map(this.nodes.map((n) => [n.id, n]));
      this.duplicateNodes = new Set(
        this.edges.filter((e) => e.kind === "duplicate").flatMap((e) => [e.source, e.target])
      );
    },
    applyCheckupOverlay(checkup) {
      const { issuesByNode, duplicateEdgeSpecs } = extractCheckupOverlay(checkup);
      for (const n of this.nodes) {
        n.issues = issuesByNode.get(n.id) ? [...issuesByNode.get(n.id)] : [];
      }
      this.edges = this.edges.filter((e) => e.kind !== "duplicate");
      this.duplicateNodes = new Set();
      for (const spec of duplicateEdgeSpecs) {
        if (!this.nodeById.has(spec.source) || !this.nodeById.has(spec.target)) continue;
        this.edges.push({ ...spec });
        this.duplicateNodes.add(spec.source);
        this.duplicateNodes.add(spec.target);
      }
    },
    clearSelection() { this.selectedId = null; },
    selectNode(id) {
      this.selectedId = id;
      const n = this.nodeById.get(id);
      if (n && this.callbacks.onNodeSelect) this.callbacks.onNodeSelect(n);
    },
    getNodeTemporalState() {
      return { visible: true, historicalActive: false, supersededGhost: false };
    },
    isNodeVisible(n) {
      if (this.onlyIssues) return Boolean(n?.issues?.length);
      return true;
    },
    isNodeInLayer() { return true; },
    isEdgeVisible() { return true; },
    getVisibleCounts() {
      return {
        nodes: this.nodes.filter((n) => this.isNodeVisible(n)).length,
        edges: this.edges.length,
        historical: 0,
      };
    },
    _bumpVisibilityRev() { this._visibilityRev += 1; },
    invalidateScene() {},
    _requestRender() {},
  };
  return g;
}

test("Node Inspector renders Keep Both button for duplicate_facts issue and clears issue + duplicate edge cleanly", async () => {
  const env = createMiniDom();
  const restore = installDomEnv(env);
  try {
    const dom = mountGraphHudDom(env.doc);
    const dupNode = {
      id: "fact:f_dup",
      raw_id: "f_dup",
      kind: "fact",
      zone: 2,
      label: "重复候选事实",
      text: "事实 A 内容",
      valid_from: 1735600000,
      source: "antigravity_mac",
      source_badge: "[AGY]",
      issues: [
        {
          check: "duplicate_facts",
          severity: "warn",
          label: "重复事实 (93%)",
          detail: "与主事实 f_canon 高度重复 (semantic)",
          partner_id: "fact:f_canon",
          duplicate_fact_id: "f_dup",
          canonical_fact_id: "f_canon",
          similarity: 0.93,
          match_type: "semantic",
        },
      ],
    };
    const canonNode = {
      id: "fact:f_canon",
      raw_id: "f_canon",
      kind: "fact",
      zone: 2,
      label: "主事实",
      text: "事实 B 内容",
      valid_from: 1735600000,
      source: "antigravity_mac",
      source_badge: "[AGY]",
      issues: [],
    };
    const dupEdge = {
      id: "e:dup:f_dup:f_canon",
      source: "fact:f_dup",
      target: "fact:f_canon",
      kind: "duplicate",
      relation: "重复 93%",
      xray_only: true,
      meta: { duplicate_fact_id: "f_dup", canonical_fact_id: "f_canon" },
    };

    const graph = makeFakeGraph([dupNode, canonNode], [dupEdge]);
    const postCalls = [];
    let mutatedCalls = 0;

    const api = {
      async post(url, body) {
        postCalls.push({ url, body });
        return {
          dismissed: true,
          already_dismissed: false,
          fact_a_id: body.fact_id_a,
          fact_b_id: body.fact_id_b,
          reason: body.reason,
          created_at: 1735689600,
          layer0_untouched: true,
          both_facts_active: true,
        };
      },
    };

    createGraphHudController({
      api,
      graph,
      onDataMutated: () => {
        mutatedCalls += 1;
      },
    });

    // Select the duplicate node to open Node Inspector
    graph.selectNode("fact:f_dup");
    assert.equal(dom["node-inspector"].hidden, false);

    const issueBox = dom["node-inspector-body"].querySelector(".ni-issue-box");
    assert.ok(issueBox, "Expected .ni-issue-box in Node Inspector");
    const keepBothBtn = issueBox.querySelector(".btn-keep-both");
    assert.ok(keepBothBtn, "Expected Keep Both button in Node Inspector issue row");
    assert.equal(keepBothBtn.textContent, "均有效 · 非重复");

    await keepBothBtn.dispatch("click");

    assert.equal(postCalls.length, 1);
    assert.equal(postCalls[0].url, "/api/checkup/dismiss-duplicate");
    assert.deepEqual(postCalls[0].body, {
      fact_id_a: "f_dup",
      fact_id_b: "f_canon",
      reason: "user_keep_both",
    });
    assert.equal(mutatedCalls, 1);
    assert.equal(dupNode.issues.length, 0);
    assert.equal(graph.edges.some((e) => e.kind === "duplicate"), false);
    assert.equal(graph.duplicateNodes.size, 0);
    assert.equal(dom["node-inspector-body"].querySelector(".ni-issue-box"), null);
    assert.equal(dom["node-inspector"].hidden, false);
  } finally {
    restore();
  }
});

test("Node Inspector invokes custom onDismissDuplicate callback, recovers on error, and closes inspector under onlyIssues lens", async () => {
  const env = createMiniDom();
  const restore = installDomEnv(env);
  try {
    const dom = mountGraphHudDom(env.doc);
    const dupNode = {
      id: "fact:f_d2",
      raw_id: "f_d2",
      kind: "fact",
      zone: 2,
      label: "仅异常节点",
      text: "内容",
      valid_from: 1735600000,
      source: "antigravity_mac",
      source_badge: "[AGY]",
      issues: [
        {
          check: "duplicate_facts",
          severity: "warn",
          label: "重复事实 (90%)",
          detail: "与主事实 f_c2 高度重复",
          partner_id: "fact:f_c2",
          duplicate_fact_id: "f_d2",
          canonical_fact_id: "f_c2",
        },
      ],
    };
    const graph = makeFakeGraph([dupNode], []);

    const cbCalls = [];
    let shouldFail = true;

    createGraphHudController({
      api: {},
      graph,
      onDismissDuplicate: async (dupId, canonId) => {
        cbCalls.push([dupId, canonId]);
        if (shouldFail) throw new Error("server busy");
      },
    });
    graph.setOnlyIssues(true);

    graph.selectNode("fact:f_d2");
    const keepBothBtn = dom["node-inspector-body"].querySelector(".btn-keep-both");
    assert.ok(keepBothBtn);

    // Error recovery: buttons re-enabled, inspector stays open
    await keepBothBtn.dispatch("click");
    assert.equal(cbCalls.length, 1);
    assert.deepEqual(cbCalls[0], ["f_d2", "f_c2"]);
    assert.equal(keepBothBtn.disabled, false);
    assert.equal(keepBothBtn.textContent, "均有效 · 非重复");
    assert.equal(dom["node-inspector"].hidden, false);

    // Success under onlyIssues lens: issue cleared -> node no longer visible -> inspector closes cleanly
    shouldFail = false;
    await keepBothBtn.dispatch("click");
    assert.equal(cbCalls.length, 2);
    assert.equal(dupNode.issues.length, 0);
    assert.equal(dom["node-inspector"].hidden, true);
  } finally {
    restore();
  }
});

test("Contradiction modal hides Keep Both (allowKeepBoth: false) even after swapping direction, and Confirm Supersede succeeds", async () => {
  const env = createMiniDom();
  const restore = installDomEnv(env);
  try {
    const dom = mountCheckupDom(env.doc);
    const postCalls = [];
    let mutatedCalls = 0;

    const reportWithContradiction = {
      ...makeDuplicateCheckupReport({ items: [], dismissedItems: [] }),
      contradictions: [
        {
          conflict_kind: "polarity",
          similarity: 0.89,
          shared_entities: ["BOISER"],
          conflict_detail: "状态极性相反",
          older_fact: { id: "f_old", topic: "偏好旧", text: "不喜欢咖啡", valid_from: 1735600000, updated_at: 1735600000, evidence_event_ids: [] },
          newer_fact: { id: "f_new", topic: "偏好新", text: "喜欢咖啡", valid_from: 1735680000, updated_at: 1735680000, evidence_event_ids: [] },
        },
      ],
    };

    const api = {
      async get(url) {
        if (url === "/api/checkup") return reportWithContradiction;
        throw new Error(`Unexpected GET ${url}`);
      },
      async post(url, body) {
        postCalls.push({ url, body });
        if (url === "/api/checkup/supersede-fact" && body.dry_run) {
          return {
            duplicate_fact: { id: body.duplicate_fact_id, topic: "旧", text: "old" },
            canonical_fact: { id: body.canonical_fact_id, topic: "新", text: "new" },
            merged_evidence_ids: [],
            actions: ["mark superseded_by"],
          };
        }
        if (url === "/api/checkup/supersede-fact" && !body.dry_run) {
          return { applied: true, layer0_untouched: true };
        }
        throw new Error(`Unexpected POST ${url}`);
      },
    };

    const ctrl = createCheckupController({
      api,
      onDataMutated: () => {
        mutatedCalls += 1;
      },
    });

    await ctrl.load(false);
    const contradictionBtn = dom.checkupContent
      .querySelectorAll("button")
      .find((b) => b.textContent.includes("预览裁决"));
    assert.ok(contradictionBtn, "Expected contradiction resolve button");

    await contradictionBtn.dispatch("click");
    assert.equal(dom.modal.hidden, false);
    assert.equal(dom.modalFooter.querySelector(".btn-keep-both"), null, "Contradiction modal must NOT render Keep Both");
    assert.equal(dom.modalFooter.querySelectorAll("button").length, 3);

    // Swap direction and verify allowKeepBoth: false is preserved
    const swapBtn = dom.modalFooter.querySelectorAll("button").find((b) => b.textContent.includes("交换保留方向"));
    assert.ok(swapBtn);
    await swapBtn.dispatch("click");
    assert.equal(dom.modalFooter.querySelector(".btn-keep-both"), null, "Swapped contradiction modal must STILL hide Keep Both");
    assert.equal(dom.modalFooter.querySelectorAll("button").length, 3);

    // Confirm supersede works cleanly without keepBothBtn
    const confirmBtn = dom.modalFooter.querySelector(".btn-primary");
    assert.ok(confirmBtn);
    await confirmBtn.dispatch("click");
    assert.equal(dom.modal.hidden, true);
    assert.equal(mutatedCalls, 1);
    const applyCall = postCalls.find((c) => c.url === "/api/checkup/supersede-fact" && c.body.dry_run === false);
    assert.deepEqual(applyCall.body, {
      duplicate_fact_id: "f_new",
      canonical_fact_id: "f_old",
      dry_run: false,
    });
  } finally {
    restore();
  }
});

test("Supersede modal swap-direction followed by Keep Both posts swapped IDs and symmetric local cleanup matches (b, a)", async () => {
  const env = createMiniDom();
  const restore = installDomEnv(env);
  try {
    const dom = mountCheckupDom(env.doc);
    const postCalls = [];
    let mutatedCalls = 0;

    const api = {
      async get(url) {
        if (url === "/api/checkup") return makeDuplicateCheckupReport({ items: [], dismissedItems: [] });
        throw new Error(`Unexpected GET ${url}`);
      },
      async post(url, body) {
        postCalls.push({ url, body });
        if (url === "/api/checkup/supersede-fact" && body.dry_run) {
          return {
            duplicate_fact: { id: body.duplicate_fact_id, topic: "T1", text: "X1" },
            canonical_fact: { id: body.canonical_fact_id, topic: "T2", text: "X2" },
            merged_evidence_ids: [],
            actions: ["mark superseded_by"],
          };
        }
        if (url === "/api/checkup/dismiss-duplicate") {
          return {
            dismissed: true,
            already_dismissed: false,
            fact_a_id: body.fact_id_a,
            fact_b_id: body.fact_id_b,
            reason: body.reason,
            created_at: 1735689600,
            layer0_untouched: true,
            both_facts_active: true,
          };
        }
        throw new Error(`Unexpected POST ${url}`);
      },
    };

    const ctrl = createCheckupController({
      api,
      onDataMutated: () => {
        mutatedCalls += 1;
      },
    });

    await ctrl.openSupersedeDryRun("f_dup_1", "f_can_1");
    const swapBtn = dom.modalFooter.querySelectorAll("button").find((b) => b.textContent.includes("交换保留方向"));
    await swapBtn.dispatch("click");

    const keepBothBtn = dom.modalFooter.querySelector(".btn-keep-both");
    assert.ok(keepBothBtn, "Swapped duplicate modal must still expose Keep Both");
    await keepBothBtn.dispatch("click");

    const dismissCall = postCalls.find((c) => c.url === "/api/checkup/dismiss-duplicate");
    assert.deepEqual(dismissCall.body, {
      fact_id_a: "f_can_1",
      fact_id_b: "f_dup_1",
      reason: "user_keep_both",
    });
    assert.equal(dom.modal.hidden, true);
    assert.equal(mutatedCalls, 1);
  } finally {
    restore();
  }
});

test("Node Inspector under onlyIssues does not close prematurely during checkup_pending when another issue remains", async () => {
  const env = createMiniDom();
  const restore = installDomEnv(env);
  try {
    const dom = mountGraphHudDom(env.doc);
    const makeNode = (issues) => ({
      id: "fact:f_multi",
      raw_id: "f_multi",
      kind: "fact",
      zone: 2,
      label: "多重告警事实",
      text: "同时包含重复与碎片告警",
      valid_from: 1735600000,
      source: "antigravity_mac",
      source_badge: "[AGY]",
      issues,
    });
    const canonNode = {
      id: "fact:f_canon",
      raw_id: "f_canon",
      kind: "fact",
      zone: 2,
      label: "主事实",
      text: "主事实文本",
      valid_from: 1735600000,
      source: "antigravity_mac",
      source_badge: "[AGY]",
      issues: [],
    };
    const initialDupIssue = {
      check: "duplicate_facts",
      severity: "warn",
      label: "重复事实 (92%)",
      detail: "与主事实 f_canon 高度重复",
      partner_id: "fact:f_canon",
      duplicate_fact_id: "f_multi",
      canonical_fact_id: "f_canon",
    };
    const fragIssue = {
      check: "fragmented_facts",
      severity: "warn",
      label: "碎片/低信息量",
      detail: "too_short",
    };

    const graph = makeFakeGraph(
      [makeNode([initialDupIssue, fragIssue]), canonNode],
      [
        {
          id: "e:dup:f_multi:f_canon",
          source: "fact:f_multi",
          target: "fact:f_canon",
          kind: "duplicate",
          xray_only: true,
          meta: { duplicate_fact_id: "f_multi", canonical_fact_id: "f_canon" },
        },
      ]
    );

    let resolveCheckup = null;
    const healthUpdates = [];
    const api = {
      async get(url) {
        if (url === "/api/graph/constellation") {
          return {
            tier: "galaxy",
            checkup_pending: true,
            nodes: [makeNode([]), { ...canonNode, issues: [] }],
            edges: [],
            counts: { by_kind: { fact: 2 }, edges: 0, issue_nodes: 0, duplicate_pairs: 0 },
            time_range: { min_ts: 1735500000, max_ts: 1735689600, now_ts: 1735689600 },
          };
        }
        if (url === "/api/checkup") {
          return await new Promise((resolve) => {
            resolveCheckup = () =>
              resolve({
                status: "degraded",
                health_score: 94,
                summary_counts: { total_checks: 2, warn: 1, critical: 0, total_issues: 1 },
                checks: [
                  { id: "duplicate_facts", status: "ok", severity: "warn", count: 0, items: [], dismissed_items: [] },
                  {
                    id: "fragmented_facts",
                    status: "warn",
                    severity: "warn",
                    count: 1,
                    items: [{ fact_id: "f_multi", reasons: ["too_short"] }],
                  },
                ],
              });
          });
        }
        throw new Error(`Unexpected GET ${url}`);
      },
      async post(url, body) {
        if (url === "/api/checkup/dismiss-duplicate") {
          return {
            dismissed: true,
            already_dismissed: false,
            fact_a_id: body.fact_id_a,
            fact_b_id: body.fact_id_b,
            reason: body.reason,
            created_at: 1735689600,
            layer0_untouched: true,
            both_facts_active: true,
          };
        }
        throw new Error(`Unexpected POST ${url}`);
      },
    };

    let hud;
    hud = createGraphHudController({
      api,
      graph,
      onHealthUpdate: (rep) => healthUpdates.push(rep),
      onDismissDuplicate: async (dupId, canonId) => {
        await api.post("/api/checkup/dismiss-duplicate", {
          fact_id_a: dupId,
          fact_id_b: canonId,
          reason: "user_keep_both",
        });
        // Mirror app.js flow: optimistic clear (also test reversed (canonId, dupId) matching!) -> load()
        hud.clearDismissedDuplicateLocally(canonId, dupId);
        await hud.load({ preservePositions: true, silent: true, forceRefresh: true });
      },
    });
    graph.setOnlyIssues(true);

    graph.selectNode("fact:f_multi");
    assert.equal(dom["node-inspector"].hidden, false);
    const keepBothBtn = dom["node-inspector-body"].querySelector(".btn-keep-both");
    assert.ok(keepBothBtn);

    // Click completes while background /api/checkup is still pending (checkup_pending === true)
    await keepBothBtn.dispatch("click");
    assert.equal(
      dom["node-inspector"].hidden,
      false,
      "Node Inspector must stay open while checkup_pending is true"
    );

    // Now resolve background checkup (with remaining fragmented_facts issue)
    assert.ok(
      resolveCheckup,
      `Expected background /api/checkup request to be in flight (toasts=${dom["toast-container"].textContent})`
    );
    resolveCheckup();
    await new Promise((r) => setTimeout(r, 10));

    assert.equal(dom["node-inspector"].hidden, false);
    assert.equal(dom["node-inspector-body"].querySelector(".btn-keep-both"), null);
    assert.match(dom["node-inspector-body"].textContent, /碎片\/低信息量/);
    assert.equal(healthUpdates.at(-1)?.health_score, 94);
  } finally {
    restore();
  }
});

/* ---------- 5. CSS Contract & Zero-XSS Static Security Checks ---------- */

test("styles.css and studio.css define dual-theme Keep Both & dismissed drawer selectors with balanced braces", () => {
  const stylesCss = fs.readFileSync(path.join(UI_DIR, "styles.css"), "utf8");
  const studioCss = fs.readFileSync(path.join(UI_DIR, "studio.css"), "utf8");

  for (const sel of [
    ".btn-keep-both",
    '[data-theme="light"] .btn-keep-both',
    ".dup-actions",
    ".check-dismissed-details",
    ".check-dismissed-summary",
    ".check-dismissed-row",
    ".check-undismiss-btn",
    ".badge-muted",
  ]) {
    assert.ok(stylesCss.includes(sel), `Expected selector in styles.css: ${sel}`);
  }
  assert.match(stylesCss, /\.modal-footer\s*\{[^}]*flex-wrap:\s*wrap/);
  assert.ok(studioCss.includes(".dup-actions"));
  assert.ok(studioCss.includes(".check-dismissed-row"));

  for (const [name, css] of [["styles.css", stylesCss], ["studio.css", studioCss]]) {
    let depth = 0;
    for (const ch of css) {
      if (ch === "{") depth += 1;
      else if (ch === "}") depth -= 1;
      assert.ok(depth >= 0, `Unexpected closing brace in ${name}`);
    }
    assert.equal(depth, 0, `Unclosed CSS block in ${name}`);
  }
});

test("edited inspector UI scripts contain zero forbidden HTML injection sinks", () => {
  const forbidden = [
    /\binnerHTML\b/,
    /\bouterHTML\b/,
    /\binsertAdjacentHTML\b/,
    /\bdocument\.write\b/,
    /\beval\s*\(/,
    /\bnew\s+Function\b/,
  ];
  for (const file of ["views_overview_checkup.js", "graph_hud.js", "app.js"]) {
    const src = fs.readFileSync(path.join(UI_DIR, file), "utf8");
    for (const re of forbidden) {
      assert.equal(re.test(src), false, `Forbidden sink ${re} found in ${file}`);
    }
  }
});
