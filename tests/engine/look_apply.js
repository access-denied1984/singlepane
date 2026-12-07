// Runs singlepane/web/look.js against a stub page and a stub SP.
// usage: node look_apply.js <web directory>
"use strict";
const path = require("path");
const { pathToFileURL } = require("url");

function page(answer) {
  const asked = [];
  const classes = new Set();
  const vars = {};
  const html = {
    classList: { toggle: (name, on) => (on ? classes.add(name) : classes.delete(name)), contains: (n) => classes.has(n) },
    style: { setProperty: (k, v) => { vars[k] = v; }, removeProperty: (k) => { delete vars[k]; }, fontFamily: "" },
    setAttribute() {},
  };
  const SP = { get: async (p) => { asked.push(p); return answer; } };
  return { asked, classes, vars, html, SP };
}

(async () => {
  const look = await import(pathToFileURL(path.join(process.argv[2], "look.js")).href);
  const answer = {
    theme: { name: "telegram", light: { "--ion-color-primary": "#0000ff", "font-family": "x" }, dark: { "--ion-color-primary": "#00ff00" } },
    appearance: "dark", font: "Inter", language: "ru", language_setting: "", mode: "auto", languages: ["en", "ru"], fonts: ["Inter"],
    strings: { "nav.back": "Назад" },
  };
  const p = page(answer);
  const telegram = { themeParams: { button_color: "#ff0000" }, initDataUnsafe: { user: { language_code: "ru" } } };
  const doc = { documentElement: p.html };
  const env = (extra) => Object.assign({ document: doc, matchMedia: () => ({ matches: false }), navigator: { language: "en-US" }, storage: null }, extra);
  await look.load(p.SP, telegram, env());
  const out = { asked: p.asked[0], primary: p.vars["--ion-color-primary"], dark_class: p.classes.has("ion-palette-dark"), family: p.html.style.fontFamily };
  const light = page({ ...answer, appearance: "light" });
  await look.load(light.SP, null, env({ document: { documentElement: light.html }, matchMedia: () => ({ matches: true }) }));
  out.light_class = light.classes.has("ion-palette-dark");
  await look.load(p.SP, telegram, env());
  out.reread = p.asked.length;
  const stored = new Map();
  let reloads = 0;
  const storage = { getItem: (k) => stored.get(k) || null, setItem: (k, v) => stored.set(k, v), removeItem: (k) => stored.delete(k) };
  look.apply({ ...answer, mode: "ios" }, null, env({ storage, reload: () => reloads++ }));
  look.apply({ ...answer, mode: "ios" }, null, env({ storage, reload: () => reloads++ }));
  out.reloads = reloads;
  out.mode = stored.get("sp.mode");
  console.log(JSON.stringify(out));
})().catch((error) => { console.error(error); process.exit(1); });
