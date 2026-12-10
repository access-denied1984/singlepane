// The page's look: `GET /api/look` read once before the first render and again on a `settings` event, applied to <html>.
// Text is never set on an ion-* element here: only CSS variables, a class and attributes.
import { setStrings } from "./strings.js";

// Telegram's themeParams -> Ionic's variables (the `telegram` theme only).
const TELEGRAM = {
  bg_color: "--ion-background-color", button_color: "--ion-color-primary", text_color: "--ion-text-color",
  hint_color: "--ion-color-step-600", secondary_bg_color: "--ion-toolbar-background", section_bg_color: "--ion-item-background",
};
let setNow = [];      // the variables the last apply set

const world = (env) => ({
  document: (env && env.document) || document,
  matchMedia: (env && env.matchMedia) || ((query) => window.matchMedia(query)),
  storage: (env && "storage" in env ? env.storage : (typeof localStorage === "undefined" ? null : localStorage)),
  reload: (env && env.reload) || (() => window.location.reload()),
});

// The client's language for `?lang=`: the address, else Telegram's, else the browser's.
export function asked(params, telegram, navigatorLanguage) {
  const user = telegram && telegram.initDataUnsafe && telegram.initDataUnsafe.user;
  return (((params && params.get("lang")) || (user && user.language_code) || navigatorLanguage || "en") + "").toLowerCase();
}

export function apply(look, telegram, env) {
  const { document: doc, matchMedia, storage, reload } = world(env);
  const root = doc.documentElement;
  const dark = look.appearance === "dark" || (look.appearance === "system" && matchMedia("(prefers-color-scheme: dark)").matches);
  root.classList.toggle("ion-palette-dark", dark);
  const tokens = Object.assign({}, look.theme.light, dark ? look.theme.dark : {});
  if (telegram && telegram.themeParams && look.theme.name === "telegram") {
    for (const [key, variable] of Object.entries(TELEGRAM)) if (telegram.themeParams[key]) tokens[variable] = telegram.themeParams[key];
  }
  for (const name of setNow) root.style.removeProperty(name);
  setNow = [];
  let family = tokens["font-family"];
  delete tokens["font-family"];
  if (look.font) family = '"' + look.font + '", system-ui, sans-serif';
  for (const [name, value] of Object.entries(tokens)) { root.style.setProperty(name, value); setNow.push(name); }
  if (family) { root.style.setProperty("--ion-font-family", family); setNow.push("--ion-font-family"); root.style.fontFamily = family; }
  root.setAttribute("lang", look.language);
  setStrings(look.strings, look.strings);
  // the mode is read once at load: a changed one is kept for mode.js and the page loads again
  if (storage) {
    const wanted = look.mode === "auto" ? "" : look.mode;
    if ((storage.getItem("sp.mode") || "") !== wanted) {
      if (wanted) storage.setItem("sp.mode", wanted); else storage.removeItem("sp.mode");
      reload();
    }
  }
}

export async function load(SP, telegram, env) {
  const navigatorLanguage = (env && env.navigator ? env.navigator : (typeof navigator === "undefined" ? {} : navigator)).language;
  const look = await SP.get("/api/look?lang=" + encodeURIComponent(asked(SP.params, telegram, navigatorLanguage)));
  apply(look, telegram, env);
  return look;
}
