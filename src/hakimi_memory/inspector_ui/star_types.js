import { buildNodeSprite, paintStarStamp, starStyle } from "./constellation.js";
import { el } from "./utils.js";

export { starKind } from "./constellation.js";

// The key shows a sample magnitude from the original 2D atlas. An image
// uses the violet guide star even though it shares the document filter.
export const STAR_TYPES = {
  entity: { label: "实体", bucket: 0 },
  fact: { label: "事实", bucket: 3 },
  conversation: { label: "对话", detail: "Z2 对话原文", bucket: 2 },
  event: { label: "原话", detail: "单条原话证据", bucket: 4 },
  self_fact: { label: "自身", bucket: 1 },
  session: { label: "会话", bucket: 2 },
  notebook: { label: "小本本", bucket: 2 },
  note: { label: "笔记", bucket: 2 },
  episode: { label: "情景", bucket: 2 },
  public_experience: { label: "公共", bucket: 2 },
  knowledge_card: { label: "知识卡", bucket: 1 },
  knowledge_doc: { label: "文献", bucket: 1 },
  knowledge_media: { label: "图像", detail: "图像文献", bucket: 1 },
};
for (const [kind, type] of Object.entries(STAR_TYPES)) {
  type.dark = starStyle("dark", kind).fill;
  type.light = starStyle("light", kind).fill;
}

// Reuse a small bitmap per theme instead of keeping a canvas per inspector row.
const swatches = new Map();
function swatch(theme, kind, marker) {
  const key = theme + ":" + kind + ":" + marker;
  if (swatches.has(key)) return swatches.get(key);
  const box = document.createElement("canvas");
  box.width = box.height = 64;
  const ctx = box.getContext?.("2d");
  if (!ctx) return "none";
  const bucket = marker === "pin" ? 1 : STAR_TYPES[kind].bucket;
  const sprite = buildNodeSprite(theme, kind, bucket);
  ctx.translate(32, 32);
  ctx.scale(2.5, 2.5);
  paintStarStamp(ctx, sprite, kind, theme, kind === "event" ? 2.4 : 3.9, marker);
  const url = 'url("' + box.toDataURL() + '")';
  swatches.set(key, url);
  return url;
}

export function starIcon(kind, marker = "") {
  if (!Object.hasOwn(STAR_TYPES, kind)) kind = "fact";
  const icon = el("span", { className: "sky-glyph", "aria-hidden": "true", dataset: { kind } });
  for (const theme of ["dark", "light"]) {
    icon.style.setProperty("--star-" + theme, swatch(theme, kind, marker));
  }
  return icon;
}

// A temporary highlight only. Never change the saved layer filters, search hits
// or selected node when the pointer crosses the key.
export function createStarLegend(root, metadata, preview) {
  const buttons = new Map();
  let pinned = null;
  function show(kind) {
    for (const [key, button] of buttons) {
      button.setAttribute("aria-pressed", String(key === pinned));
      button.classList.toggle("highlight", kind === key);
    }
    preview(kind);
  }
  for (const [kind, type] of Object.entries(STAR_TYPES)) {
    const label = type.detail || metadata[kind].label;
    const button = el("button", {
      type: "button", hidden: true, dataset: { kind },
      "aria-label": "突出显示" + label, "aria-pressed": "false",
      onPointerEnter: e => { if (e.pointerType === "mouse") show(kind); },
      onPointerLeave: () => show(pinned),
      onFocus: () => show(kind),
      onBlur: () => show(pinned),
      onClick: () => {
        pinned = pinned === kind ? null : kind;
        show(pinned);
      },
      onKeyDown: e => {
        if (e.key !== "Escape") return;
        e.stopPropagation();
        pinned = null;
        show(null);
      },
    }, starIcon(kind), type.label);
    root.appendChild(button);
    buttons.set(kind, button);
  }
  return (counts) => {
    if (pinned && !counts?.get(pinned)) {
      pinned = null;
      show(null);
    }
    root.hidden = !counts?.size;
    for (const [kind, button] of buttons) {
      const count = counts?.get(kind) || 0;
      if (button.hidden !== !count) button.hidden = !count;
      if (!count) continue;
      const title = (STAR_TYPES[kind].detail || metadata[kind].label) + " · " + count.toLocaleString("zh-CN") + " 个 · 点击突出或恢复";
      if (button.title !== title) button.title = title;
    }
  };
}
