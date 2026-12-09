// The page frame's helpers, shared by app.js and handed to each screen: element builders, the guarded call, the notice and
// the footer. Text is set with textContent on plain elements only, never on an ion-* one.
import { t } from "./strings.js";

const $ = (selector) => document.querySelector(selector);
export const show_ = (node, on) => { node.style.display = on ? "" : "none"; };

export function el(tag, attrs, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (key === "class") node.className = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else node.setAttribute(key, value);
  }
  for (const child of children.flat()) if (child != null) node.append(child);
  return node;
}
export const button = (text, onclick, extra) => el("button", Object.assign({ type: "button", onclick }, extra), text);

export function notice(text) {
  const node = $("#notice");
  node.textContent = text || "";
  show_(node, !!text);
}
export const messageOf = (error) => error.body && error.body.options ? t("error.options", { message: error.message, options: error.body.options.join(", ") }) : error.message;
// `background` shows what fails and leaves the notice otherwise; `guard`, for the user's own action, clears it first.
export async function background(work) {
  try { return await work(); } catch (error) { notice(messageOf(error)); }
}
export function guard(work) {
  notice("");
  return background(work);
}

// A page's footer: its action buttons above the tab bar (none hides it); a pushed page sets it on each render, giving its `root`.
export function footer(content, root) {
  if (root && !root.live()) return;
  const node = $("#footer");
  node.replaceChildren(...(content ? [content] : []));
  show_(node, !!content);
}

// The pages by name -> { tab, title(arg), render(root, arg), footer?(arg), lists?, live? }; the screens register theirs.
export const makePages = () => ({});
