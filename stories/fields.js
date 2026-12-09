// The field builder: one section of `GET /api/settings` becomes a descriptor (which widget, its value, its limits, why it is locked),
// the owner's input becomes a value (`parse`), and a descriptor becomes one `ion-item` (`row`). No key has code of its own here: the
// widget follows the key's schema and value. Text is set on inner spans, never on an ion-* element.
import { t } from "./strings.js";

const type = (schema) => (Array.isArray(schema.type) ? schema.type[0] : schema.type);
const kind = (value) => (Array.isArray(value) ? "array" : value === null ? "null" : typeof value);

function widgetOf(schema, value) {
  const branches = schema.oneOf || [];
  if (schema.enum) return "select";
  const own = type(schema) || (branches.find((b) => type(b) === kind(value)) || branches[0] || {}).type;
  if (own === "boolean") return "toggle";
  if (own === "integer" || own === "number") return "number";
  if (own === "array") {
    const items = (schema.items && type(schema.items)) || "string";
    return items === "string" || items === "integer" || items === "number" ? "list" : "json";
  }
  if (own === "object") return "json";
  if (!type(schema) && branches.length) {      // a string or a structure: the stored value says which
    if (Array.isArray(value)) return "list";
    if (value !== null && typeof value === "object") return "json";
  }
  return "text";
}

function reasonOf(section, view) {
  if (section.secret) return "settings.reason.secret";
  if (!view.editable) return "settings.reason.not_editable";
  if (section.readonly) return view.listener === "public" ? "settings.reason.phone" : "settings.reason.machine";
  return null;
}

// describe(section, view) -> {path, label, widget, value, options, min, max, itemType, description, changed, below, reason}
export function describe(section, view) {
  const schema = section.schema || {};
  const reason = reasonOf(section, view);
  const itemType = schema.items ? type(schema.items) : "string";
  return {
    path: section.path, label: section.segments[section.segments.length - 1], value: section.value, layer: section.layer,
    widget: reason ? "readonly" : widgetOf(schema, section.value), reason, options: schema.enum || null,
    min: schema.minimum, max: schema.maximum, itemType, description: schema.description || "",
    changed: section.layer === "machine", below: section.below, machine: section.layer === "machine",
  };
}

export const show = (value) => (value === null || value === undefined ? "" : Array.isArray(value) ? value.map(show).join(", ") : typeof value === "object" ? JSON.stringify(value) : String(value));

function number(raw, field) {
  const text = String(raw).trim();
  const value = Number(text);
  if (text === "" || Number.isNaN(value) || (field.itemType !== "number" && field.widget !== "list" && !Number.isInteger(value))) return { error: "settings.error.integer" };
  if (field.min !== undefined && value < field.min) return { error: "settings.error.min", vars: { min: field.min } };
  if (field.max !== undefined && value > field.max) return { error: "settings.error.max", vars: { max: field.max } };
  return { value };
}

// parse(descriptor, raw) -> {value} | {error: key, vars?}: what the owner typed, as the value to write.
export function parse(field, raw) {
  if (field.widget === "toggle") return { value: !!raw };
  if (field.widget === "number") return number(raw, field);
  if (field.widget === "list") {
    const parts = String(raw).split(",").map((s) => s.trim()).filter(Boolean);
    if (field.itemType === "integer" || field.itemType === "number") {
      const values = [];
      for (const part of parts) { const one = number(part, { widget: "number", itemType: field.itemType }); if (one.error) return one; values.push(one.value); }
      return { value: values };
    }
    return { value: parts };
  }
  if (field.widget === "json") {
    try { return { value: JSON.parse(String(raw)) }; } catch (error) { return { error: "settings.error.json" }; }
  }
  return { value: String(raw) };
}

export const matches = (field, query) => (field.path + " " + field.description).toLowerCase().includes(query.toLowerCase());

// control(el, field, onChange) -> the widget of an editable field; onChange(raw) gets the owner's input. `field.labels` (value -> text) names a select's options.
export function control(el, field, onChange) {
  const value = show(field.value);
  let node;
  if (field.widget === "select") {
    const choices = field.options.includes(field.value) ? field.options : [field.value, ...field.options];
    node = el("ion-select", { "data-input": "", value: String(field.value), interface: "action-sheet" },
      choices.map((one) => el("ion-select-option", { value: String(one) }, String((field.labels && field.labels[one]) || one))));
  } else if (field.widget === "toggle") {
    node = el("ion-toggle", { "data-input": "", slot: "end" });
    if (field.value) node.setAttribute("checked", "");
  } else if (field.widget === "json") {
    node = el("ion-textarea", { "data-input": "", value: JSON.stringify(field.value), autoGrow: "true" });
  } else {
    node = el("ion-input", { "data-input": "", value, type: field.widget === "number" ? "number" : "text", enterkeyhint: "done" });
  }
  node.addEventListener("ionChange", (event) => onChange(field.widget === "toggle" ? event.detail.checked : event.detail.value));
  return node;
}

// row(el, field, {onChange, onReset, error}) -> an ion-item: the key, its description, the changed mark, the widget or the lock.
export function row(el, field, { onChange, onReset, error }) {
  const body = [el("h3", {}, field.label.replace(/_/g, " ")), el("div", { class: "key" }, field.path)];
  if (field.description) body.push(el("div", { class: "desc" }, field.description));
  if (field.changed) {
    const mark = el("div", { class: "changed" }, el("span", {}, t("settings.changed") + (field.below ? " · " + t("settings.below", { value: show(field.below.value), layer: field.below.layer }) : "")));
    if (onReset) mark.append(" ", el("button", { type: "button", class: "link", onclick: () => onReset(field) }, t("button.reset")));
    body.push(mark);
  }
  if (error) body.push(el("div", { class: "err" }, error));
  if (field.widget === "readonly") {
    return el("ion-item", { "data-path": field.path }, el("ion-label", { class: "ion-text-wrap" }, body),
      el("ion-note", { slot: "end", class: "mono" }, el("span", {}, show(field.value))),
      el("ion-icon", { slot: "end", name: "lock-closed-outline", title: t(field.reason) }));
  }
  return el("ion-item", { "data-path": field.path }, el("ion-label", { class: "ion-text-wrap" }, body),
    control(el, field, (raw) => onChange(field, raw)));
}
