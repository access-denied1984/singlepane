// The Settings tab: Look, Work (Queue, Roles, Subscriptions, Providers, Repositories), Notifications and All settings. Every key is a row
// of the field builder; only the Roles, Subscriptions, Providers and Repositories pages know more than the schema says.
import { t } from "../strings.js";
import { describe, row, control, parse, matches } from "../fields.js";

const PROVIDER_KINDS = ["subscription", "api_key", "local"];
const THEMES = ["telegram", "linear", "github"];
const APPEARANCES = ["system", "light", "dark"];
const TOAST_MS = 6000;

const named = (prefix, value) => { const key = prefix + "." + value; const text = t(key); return text === key ? value : text; };
const labels = (prefix, values) => Object.fromEntries(values.map((value) => [value, value === "" ? t("settings.look.default") : named(prefix, value)]));
const clock = (iso) => String(iso || "").slice(11, 16);

export function register(PAGES, { el, button, notice, guard, refresh, show, look }) {
  let view = null;                 // the sections the page shown has read, merged (or the whole view a PUT answers)
  let reading = [];                // the names of those sections
  let whole = false;               // whether `view` holds every section
  let listed = null;               // the last list of sections
  let asked = 0;                   // the reads of sections begun: only the latest one becomes `view`
  let errors = {};                 // path -> the refusal the server gave for that field
  let toast = null;                // {text, undo?: change}
  let timer = null;
  let shown = null;                // the page last painted: a re-render of it (the `settings` event) keeps the toast and errors

  const list_ = async () => { listed = await SP.get("/api/settings"); return listed; };
  // The first answer's version is kept: were it older than another's, the next write is a conflict and all is read again.
  // False: a later read began meanwhile (another page), and this one's answer is dropped.
  async function load(names, all = false, mine = ++asked) {
    const found = await Promise.all(names.map((name) => SP.get("/api/settings?section=" + encodeURIComponent(name))));
    if (mine !== asked) return false;
    view = Object.assign({}, ...found, { version: found[0].version, sections: found.flatMap((one) => one.sections),
      tables: found.flatMap((one) => one.tables || []) });
    reading = names;
    whole = all;
    return true;
  }
  const loadAll = async () => {
    const mine = ++asked;
    const names = (await list_()).sections.map((one) => one.path);
    return mine === asked && load(names, true, mine);
  };
  const fieldOf = (path) => { const section = view.sections.find((s) => s.path === path); return section ? describe(section, view) : null; };
  const sections = (test) => view.sections.filter((section) => test(section.segments)).map((section) => describe(section, view));

  // One write: the keys go into engine.toml with the version read; what the server refuses is shown, never lost.
  async function save(change, repaint, { undo = null, text = "settings.saved" } = {}) {
    const body = Object.assign({ version: view.version }, change);
    try {
      view = await SP.put("/api/settings", body);
      whole = true;
    } catch (error) {
      if (error.status === 409) { await load(reading); errors = {}; notice(t("settings.conflict")); repaint(); return false; }
      if (error.status === 400 && error.body && error.body.path) { errors[error.body.path] = error.message; repaint(); return false; }
      throw error;
    }
    errors = {};
    toast = { text: t(text), undo };
    clearTimeout(timer);
    timer = setTimeout(() => { toast = null; repaint(); }, TOAST_MS);
    repaint();
    return true;
  }
  // The change that puts `paths` back: their machine value, or a reset where the machine file held none.
  function inverse(paths) {
    const set = {}, reset = [];
    for (const path of paths) {
      const section = view.sections.find((s) => s.path === path);
      if (section && section.layer === "machine") set[path] = section.value; else reset.push(path);
    }
    return Object.assign({}, Object.keys(set).length ? { set } : {}, reset.length ? { reset } : {});
  }
  const write = (change, repaint, after) => {
    const undo = inverse([...Object.keys(change.set || {}), ...(change.reset || [])]);
    return guard(async () => { if (await save(change, repaint, { undo }) && after) await after(); });
  };
  const toastNode = (repaint) => (toast ? el("div", { class: "toast" }, el("span", {}, toast.text),
    ...(toast.undo ? [" ", button(t("button.undo"), () => guard(async () => {
      const change = toast.undo; toast = null;
      await save(change, repaint, { text: "settings.undone" });
    }))] : [])) : null);

  // The page of a list of fields: reads its sections (`reads(arg)`, or `fetch`), paints `build()` and again after every change.
  // `early()` is what a page just opened shows before the reads answer.
  function page(name, build, extra) {
    const { prepare, reads, fetch, early, ...more } = extra || {};
    PAGES[name] = Object.assign({
      tab: "settings", title: (arg) => String(arg),
      async render(root, arg) {
        const key = name + "\u0000" + String(arg);
        const opened = key !== shown;
        if (opened) { errors = {}; toast = null; }
        shown = key;
        if (early && (root.fresh || opened)) root.replaceChildren(...early());
        const read = fetch ? fetch() : load(reads(arg));
        const mine = asked;
        const [done, data] = await Promise.all([read, prepare ? prepare(arg) : null]);     // the page's reads go out together
        if (done === false || mine !== asked) return;
        // a toast or a write of a page already left: `view` no longer holds what it draws
        const repaint = () => {
          if (root.live && !root.live()) return;
          root.replaceChildren(...[toastNode(repaint), ...build(repaint, arg, data)].filter(Boolean));
        };
        repaint();
      },
    }, more);
  }

  const rowOf = (field, repaint) => row(el, field, {
    error: errors[field.path],
    onChange: (one, raw) => {
      const parsed = parse(one, raw);
      if (parsed.error) { errors[one.path] = t(parsed.error, parsed.vars); return repaint(); }
      return write({ set: { [one.path]: parsed.value } }, repaint, one.path.startsWith("look.") ? () => look.apply() : null);
    },
    onReset: (one) => write({ reset: [one.path] }, repaint, one.path.startsWith("look.") ? () => look.apply() : null),
  });
  const list = (fields, repaint) => el("ion-list", { inset: "true" }, fields.map((field) => rowOf(field, repaint)));
  const nav = (label, name, arg, note) => el("ion-item", { button: "true", detail: "true", "data-go": name, onclick: () => show(name, arg) },
    el("ion-label", {}, el("span", {}, label), ...(note ? [el("div", { class: "desc" }, note)] : [])));
  const header = (key) => el("ion-list-header", {}, el("span", {}, t(key)));

  // --- the root: search, then Look, Work, Notifications, All settings
  const lookData = () => SP.get("/api/look?lang=" + encodeURIComponent((look && look.lang && look.lang()) || ""));
  function lookRows(found, repaint) {
    const row_ = (key, options, value, names) => {
      const base = fieldOf("look." + key);
      return rowOf(base.widget === "readonly" ? base : Object.assign({}, base, { widget: "select", options, value, labels: names }), repaint);
    };
    const themes = THEMES.includes(found.theme.name) ? THEMES : [found.theme.name, ...THEMES];
    const fonts = ["", ...found.fonts], languages = ["", ...found.languages];
    return [row_("theme", themes, fieldOf("look.theme").value, labels("theme", themes)),
      row_("appearance", APPEARANCES, found.appearance, labels("look.appearance", APPEARANCES)),
      row_("font", fonts, found.font, labels("font", fonts)),
      row_("language", languages, found.language_setting, labels("language", languages))];
  }

  const groups = (looks) => [
    header("settings.group.look"), el("ion-list", { inset: "true" }, looks),
    header("settings.group.work"), el("ion-list", { inset: "true" }, [
      nav(t("settings.page.queue"), "settings-queue"), nav(t("settings.page.roles"), "settings-roles"),
      nav(t("settings.page.subs"), "settings-subs"), nav(t("settings.page.providers"), "settings-providers"),
      nav(t("settings.page.repos"), "settings-repos")]),
    header("settings.group.notifications"), el("ion-list", { inset: "true" }, [nav(t("settings.page.notify"), "settings-notify")]),
    header("settings.group.all"), el("ion-list", { inset: "true" }, [nav(t("settings.page.all"), "settings-all", undefined, t("settings.all_note"))]),
  ];
  const loading = () => el("p", { class: "muted" }, t("page.loading"));

  page("settings", (repaint, _arg, found) => {
    let query = "";
    let searching = null;        // the read of every section, made at the first search
    const results = el("div", {});
    const looks = lookRows(found, repaint);
    const paintResults = () => {
      if (query.trim() && !whole) {
        results.replaceChildren(loading());
        if (!searching) searching = guard(async () => { try { if (await loadAll()) paintResults(); } finally { searching = null; } });
      } else if (query.trim()) {
        const found = view.sections.map((s) => describe(s, view)).filter((field) => matches(field, query.trim()));
        results.replaceChildren(found.length ? list(found, repaint) : el("p", { class: "muted" }, t("settings.search_none")));
      } else results.replaceChildren(...groups(looks));
    };
    const bar = el("ion-searchbar", { "data-search": "", placeholder: t("settings.search") });
    bar.addEventListener("ionInput", (event) => { query = (event.detail && event.detail.value) || ""; paintResults(); });
    paintResults();
    return [bar, results];
  }, { title: () => t("page.settings"), prepare: lookData, reads: () => ["look"], early: () => groups([loading()]) });

  // --- the pages of fields
  const under = (...prefix) => (segments) => prefix.every((one, index) => segments[index] === one);
  page("settings-queue", (repaint) => [list(sections(under("queue")), repaint)], { title: () => t("settings.page.queue"), reads: () => ["queue"] });

  page("settings-notify", (repaint) => [list(sections(under("telegram")), repaint)], { title: () => t("settings.page.notify"), reads: () => ["telegram"] });

  page("settings-all", () => [el("ion-list", { inset: "true" }, listed.sections.map((one) => nav(one.title, "settings-section", one.path)))],
    { title: () => t("settings.page.all"), fetch: list_ });
  page("settings-section", (repaint, name) => [list(sections(under(name)), repaint)], { reads: (name) => [name] });

  // --- Repositories: the names, then one repository's keys
  const repositories = () => {
    const found = ((view.tables || []).find((one) => one.path === "repositories") || {}).names;
    return found || [...new Set(view.sections.filter((s) => s.segments[0] === "repositories").map((s) => s.segments[1]))];
  };
  page("settings-repos", () => {
    const names = repositories();
    return names.length ? [el("ion-list", { inset: "true" }, names.map((name) => nav(name, "settings-repo", name)))] : [el("p", { class: "muted" }, t("settings.repos_none"))];
  }, { title: () => t("settings.page.repos"), reads: () => ["repositories"] });
  page("settings-repo", (repaint, name) => [list(sections(under("repositories", name)), repaint)], { reads: () => ["repositories"] });

  // --- Roles: the picked model, the model list in order, the instruction
  page("settings-roles", () => [el("ion-list", { inset: "true" }, view.roles.map((role) =>
    nav(role.name, "settings-role", role.name, role.picks ? t("settings.picks", { model: role.picks }) : role.error || t("settings.waits"))))], { title: () => t("settings.page.roles"), reads: () => ["roles"] });

  // Asked beside the sections; a role with no `instruction` answers 404.
  const instructionOf = (name) => SP.get("/api/roles/" + encodeURIComponent(name) + "/instruction")
    .catch((error) => { if (error.status === 404) return null; throw error; });
  function instruction(name, found, repaint) {
    if (!found) return null;
    const area = el("ion-textarea", { "data-input": "", value: found.text || "", autoGrow: "true" });
    let typed = found.text || "";
    area.addEventListener("ionInput", (event) => { typed = event.detail.value; });
    const done = (change) => guard(async () => {
      try { await change(); } catch (error) { if (error.status === 409) notice(t("settings.conflict")); else throw error; }
      await refresh();
    });
    return el("div", {}, header("settings.instruction"), el("div", { class: "note" }, t("settings.instruction_note")), area,
      el("div", { class: "row" },
        button(t("button.save"), () => done(() => SP.put("/api/roles/" + encodeURIComponent(name) + "/instruction", { version: found.version, text: typed }))),
        button(t("button.reset"), () => done(() => SP.del("/api/roles/" + encodeURIComponent(name) + "/instruction?version=" + encodeURIComponent(found.version))))));
  }
  page("settings-role", (repaint, name, found) => {
    const role = view.roles.find((one) => one.name === name) || { models: [], picks: null };
    const key = `roles.${name}.models`;
    const models = (view.sections.find((s) => s.path === key) || { value: [] }).value;
    const readonly = describe(view.sections.find((s) => s.path === key) || { path: key, segments: key.split("."), schema: {} }, view).widget === "readonly";
    const status = (model) => (role.models.find((one) => one.model === model) || { open: true, reason: "" });
    const put = (next) => write({ set: { [key]: next } }, repaint);
    const move = (index, step) => { const next = models.slice(); [next[index], next[index + step]] = [next[index + step], next[index]]; put(next); };
    const rows = models.map((model, index) => el("ion-item", { "data-model": model },
      el("ion-label", {}, el("span", {}, model), el("div", { class: "desc" }, status(model).open ? t("settings.open") : t("settings.closed", { reason: status(model).reason }))),
      ...(readonly ? [] : [button(t("button.up"), () => move(index, -1), index === 0 ? { disabled: "" } : {}),
        button(t("button.down"), () => move(index, 1), index === models.length - 1 ? { disabled: "" } : {}),
        button(t("button.remove"), () => put(models.filter((_, at) => at !== index)))])));
    const offers = [];
    for (const provider of view.providers) for (const model of provider.models) if (!models.includes(`${provider.name}:${model}`)) offers.push(`${provider.name}:${model}`);
    const out = [el("div", { class: "note" }, role.picks ? t("settings.picks", { model: role.picks }) : role.error || t("settings.waits")),
      el("ion-list", { inset: "true" }, rows)];
    if (!readonly && offers.length) {
      out.push(el("ion-list", { inset: "true" }, el("ion-item", {}, control(el, { widget: "select", options: ["", ...offers], value: "", labels: { "": t("settings.add_model") } },
        (value) => { if (value) put([...models, value]); }))));
    }
    out.push(list(sections((segments) => under("roles", name)(segments) && segments[2] !== "models" && segments[2] !== "instruction"), repaint));
    out.push(instruction(name, found, repaint));
    return out;
  }, { title: (arg) => String(arg), prepare: instructionOf, reads: () => ["roles"] });

  // --- Providers: the verdicts, Remove when removable, Add provider
  page("settings-providers", (repaint) => {
    const kinds = (((view.tables || []).find((one) => one.path === "providers") || {}).entry || {}).properties;
    const options = (kinds && kinds.kind && kinds.kind.enum) || PROVIDER_KINDS;
    let name = "", kind = options[0];
    const rows = view.providers.map((one) => el("ion-item", { "data-provider": one.name },
      el("ion-label", { class: "ion-text-wrap" }, el("h3", {}, one.name), el("div", { class: "desc" }, one.kind + " · " + (one.state === "open" ? t("settings.open") : t("settings.closed", { reason: one.reason }))),
        ...(one.used_by.length ? [el("div", { class: "desc" }, t("settings.used_by", { roles: one.used_by.join(", ") }))] : [])),
      ...(one.removable ? [button(t("button.remove"), () => write({ reset: [`providers.${one.name}`] }, repaint))] : [])));
    const nameInput = el("ion-input", { "data-add": "name", placeholder: t("settings.provider_name") });
    nameInput.addEventListener("ionInput", (event) => { name = event.detail.value || ""; });
    const kindInput = control(el, { widget: "select", options, value: kind, labels: labels("provider", options) }, (value) => { kind = value; });
    kindInput.setAttribute("data-add", "kind");
    return [el("ion-list", { inset: "true" }, rows), header("settings.add_provider"),
      el("ion-list", { inset: "true" }, el("ion-item", {}, nameInput), el("ion-item", {}, kindInput)),
      el("div", { class: "row" }, button(t("button.add_provider"), () => { if (name.trim()) write({ set: { [`providers.${name.trim()}.kind`]: kind } }, repaint); }))];
  }, { title: () => t("settings.page.providers"), reads: () => ["providers"] });

  // --- Subscriptions: the windows of each provider, from the readings the engine noted
  PAGES["settings-subs"] = {
    tab: "settings", lists: true, title: () => t("settings.page.subs"),
    async render(root) {
      const found = await SP.get("/api/providers");
      const bar = (label, percent, resets) => el("div", { class: "lim" },
        el("div", { class: "row" }, el("span", {}, label), el("span", {}, t("settings.percent", { percent: Math.round(percent) }) + (resets ? " · " + t("settings.resets", { time: String(resets).slice(5, 16).replace("T", " ") }) : ""))),
        el("ion-progress-bar", { value: percent / 100 }));
      const items = found.filter((one) => one.kind === "subscription" || one.reading).map((one) => {
        const reading = one.reading;
        return el("ion-item", { "data-provider": one.name },
          el("ion-label", { class: "ion-text-wrap" }, el("h3", {}, one.name),
            ...(reading ? [bar(t("settings.window.five_hour"), reading.five_hour, reading.five_hour_resets), bar(t("settings.window.week"), reading.week, reading.week_resets),
              ...(reading.stale ? [el("div", { class: "desc" }, t("settings.stale", { time: clock(reading.at) }))] : [])]
              : [el("div", { class: "desc" }, t("settings.not_read"))])));
      });
      root.replaceChildren(items.length ? el("ion-list", { inset: "true" }, items) : el("p", { class: "muted" }, t("settings.subs_none")));
    },
  };
}
