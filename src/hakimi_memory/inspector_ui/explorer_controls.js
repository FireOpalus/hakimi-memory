/** Compact versions of the existing explorer controls. The form, fields,
 * URL, and submit handler stay the same across viewport changes. */
import { el, svgEl } from "./utils.js";

export function addSubtabMenu(buttons, selectTab) {
  const extra = buttons.filter(b => !b.hidden && ["timeline", "sessions_world", "episodes"].includes(b.dataset.subtab));
  const more = el("select", {
    className: "subtab-more", "aria-label": "更多记忆分区", "aria-controls": "explorer-content",
    onChange: () => selectTab(more.value),
  }, el("option", { value: "", disabled: true, text: "更多" }));
  for (const button of extra) {
    button.classList.add("subtab-extra");
    more.append(el("option", { value: button.dataset.subtab, text: button.textContent }));
  }
  buttons[0]?.parentNode.append(more);
  return name => {
    const active = extra.some(btn => btn.dataset.subtab === name);
    more.classList.toggle("active", active);
    more.value = active ? name : "";
  };
}

function icon(path) {
  return svgEl("svg", {
    width: 18, height: 18, viewBox: "0 0 24 24", fill: "none", stroke: "currentColor",
    "stroke-width": 1.7, "stroke-linecap": "round", "stroke-linejoin": "round", "aria-hidden": "true",
  }, svgEl("path", { d: path }));
}

// Attach the mobile controls before the first paint. A detail request can
// finish well after the corresponding list and its form have been rendered.
export function searchFilterBar(attributes, ...children) {
  const form = el("form", attributes, ...children);
  if (typeof HTMLDialogElement !== "undefined") addFilterSheet(form);
  return form;
}

function addFilterSheet(form) {
  const keyword = form.querySelector(".grow input");
  const fields = [...form.querySelectorAll(":scope > .field-group:not(.grow), :scope > .check-toggle")]
    .filter(group => group.querySelector("select, input"));
  if (!keyword || !fields.length) return;
  const controls = fields.map(group => group.querySelector("select, input"));
  const query = keyword.closest(".field-group");
  const sheetId = keyword.id + "-filters";
  const read = c => c.type === "checkbox" ? c.checked : c.value;
  const write = (c, v) => { if (c.type === "checkbox") c.checked = v; else c.value = v; };
  const defaults = controls.map(c => c.type === "checkbox" ? false : c.options?.[0]?.value ?? "");
  const count = controls.filter((c, i) => read(c) !== defaults[i]).length;
  const open = el("button", {
    className: "btn filter-open", type: "button", "aria-haspopup": "dialog", "aria-controls": sheetId,
  }, icon("M3 6h4m4 0h10M3 17h10m4 0h4M7 4h4v4H7zM13 15h4v4h-4z"), count ? "筛选 " + count : "筛选");
  const advanced = el("div", { className: "filter-fields" });
  fields[0].before(advanced);
  advanced.append(...fields);

  const footer = el("footer", null,
    el("button", { className: "btn", type: "button", text: "重置",
      onClick: () => controls.forEach((c, i) => write(c, defaults[i])) }),
    el("button", { className: "btn btn-primary", type: "submit", text: "应用筛选" }));
  const dialog = el("dialog", { className: "filter-sheet", id: sheetId, "aria-label": "筛选条件" },
    el("header", null, el("strong", { text: "筛选条件" }),
      el("button", { className: "btn btn-ghost", type: "button", text: "取消", onClick: () => dialog.close() })),
    footer);
  let previous;
  open.addEventListener("click", () => {
    previous = controls.map(read);
    footer.before(advanced);
    dialog.showModal();
    controls[0].focus();
  });
  // Changes in the modal become preferences only on submit. Closing the
  // native dialog (including Escape) restores all unsubmitted desktop edits.
  dialog.addEventListener("close", () => {
    if (dialog.open) return;
    controls.forEach((c, i) => write(c, previous[i]));
    query.before(advanced);
  });
  dialog.addEventListener("click", event => {
    if (event.target !== dialog) return;
    const r = dialog.getBoundingClientRect();
    if (
      event.clientX < r.left ||
      event.clientX > r.right ||
      event.clientY < r.top ||
      event.clientY > r.bottom
    ) {
      dialog.close();
    }
  });
  form.classList.add("search-filters");
  const submit = form.querySelector('button[type="submit"]');
  submit.replaceChildren(icon("M15.5 15.5 21 21M18 10.5a7.5 7.5 0 1 1-15 0 7.5 7.5 0 0 1 15 0"),
    el("span", { text: "搜索" }));
  submit.setAttribute("aria-label", "搜索");
  keyword.type = "search";
  keyword.autocomplete = "off";
  keyword.enterKeyHint = "search";
  form.append(open, dialog);
}
