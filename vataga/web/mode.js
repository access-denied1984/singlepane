// Ionic reads its mode once, at load: the mode the owner chose (look.js keeps it here) is handed over before ionic.esm.js starts.
"use strict";
(function () {
  let chosen = "";
  try { chosen = window.localStorage.getItem("sp.mode") || ""; } catch (error) { /* no storage: Ionic picks its own */ }
  if (chosen) window.Ionic = { config: { mode: chosen } };
})();
