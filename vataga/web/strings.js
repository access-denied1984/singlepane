// The page's texts: t(key, vars) reads the language table, then the English one, then gives the key itself.
// Agents' own text never goes through here: it is shown as written.
let table = {}, fallback = {};

export function setStrings(next, base) {
  table = next || {};
  fallback = base || table;
}

export function t(key, vars) {
  const text = key in table ? table[key] : key in fallback ? fallback[key] : key;
  return text.replace(/\{(\w+)\}/g, (whole, name) => (vars && name in vars ? String(vars[name]) : whole));
}

// The language: `?lang=` of the address, else Telegram's, else the browser's; anything but Russian is English.
export function language(params, telegramUser, browser) {
  const asked = (params.get("lang") || (telegramUser && telegramUser.language_code) || browser || "en").toLowerCase();
  return asked.startsWith("ru") ? "ru" : "en";
}

export async function loadStrings(lang, get = (name) => fetch("strings/" + name + ".json").then((answer) => answer.json())) {
  let base = {}, chosen = {};
  try { base = await get("en"); } catch (error) { /* keys are shown as they are */ }
  if (lang !== "en") { try { chosen = await get(lang); } catch (error) { chosen = base; } } else chosen = base;
  setStrings(chosen, base);
}

// api.js is a classic script: it reaches t through this global.
globalThis.SPStrings = { t, setStrings };
