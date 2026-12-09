// The Report page: what was done, what the limits took and where work got stuck in a day, a week, a month or any dates,
// then the older figures (ends, rounds, owner answers) under More. Text goes in inner spans, never on an ion-* element.
import { t } from "../strings.js";

const two = (n) => String(n).padStart(2, "0");
const ymd = (date) => `${date.getFullYear()}-${two(date.getMonth() + 1)}-${two(date.getDate())}`;
const noon = (day) => { const [year, month, date] = day.split("-").map(Number); return new Date(year, month - 1, date, 12); };
const plus = (date, days) => { const found = new Date(date); found.setDate(found.getDate() + days); return found; };

export function register(PAGES, { el, button, guard, show }) {
  let period = "week", offset = 0, custom = null;      // custom: [first day, day after the last]

  // The range [from, to) of the period shown, as local dates.
  function range() {
    const today = new Date();
    today.setHours(12, 0, 0, 0);
    if (period === "day") return [plus(today, offset), plus(today, offset + 1)];
    if (period === "week") { const monday = plus(today, -((today.getDay() + 6) % 7) + 7 * offset); return [monday, plus(monday, 7)]; }
    if (period === "month") return [new Date(today.getFullYear(), today.getMonth() + offset, 1), new Date(today.getFullYear(), today.getMonth() + offset + 1, 1)];
    return custom.map(noon);
  }

  const dateText = (date) => date.toLocaleDateString(undefined, { day: "numeric", month: "short" });
  function rangeText() {
    const [from, to] = range();
    if (period === "day") return (offset === 0 ? t("report.today") + ", " : "") + dateText(from);
    if (period === "month") return from.toLocaleDateString(undefined, { month: "long", year: "numeric" });
    return dateText(from) + " – " + dateText(plus(to, -1));
  }

  const PERIODS = { day: () => t("report.day"), week: () => t("report.week"), month: () => t("report.month"), custom: () => t("report.custom") };
  const CAUSES = { checks_failed: () => t("report.cause.checks_failed"), base_conflict: () => t("report.cause.base_conflict"),
    review_no_go: () => t("report.cause.review_no_go"), no_model: () => t("report.cause.no_model") };
  const duration = (minutes) => minutes < 60 ? t("report.minutes", { m: minutes })
    : minutes < 1440 ? t("report.hours", { h: Math.floor(minutes / 60), m: two(minutes % 60) })
    : t("report.days", { d: Math.floor(minutes / 1440), h: Math.floor((minutes % 1440) / 60) });
  const number = (value) => value < 10 ? value.toFixed(1) : String(Math.round(value));
  const tone = (percent) => percent >= 80 ? "danger" : percent >= 50 ? "warning" : "primary";

  const header = (title, sub) => el("ion-list-header", {}, el("ion-label", {}, el("span", {}, title), sub ? el("span", { class: "muted" }, " " + sub) : null));
  const block = (title, sub, rows) => el("ion-list", { inset: "" }, header(title, sub), rows);
  const row = (title, value) => el("ion-item", {}, el("ion-label", {}, el("span", {}, title)), el("ion-note", { slot: "end" }, el("span", {}, value)));
  const taskRow = (ref, title, note, extra) => el("ion-item", { "data-ref": ref, button: "", detail: "false", onclick: () => show("task", ref) },
    el("ion-label", {}, el("h3", {}, title), el("p", {}, ref), extra), note == null ? null : el("ion-note", { slot: "end" }, el("span", {}, note)));
  const none = () => el("p", { class: "muted" }, t("report.none"));
  const unrecorded = () => el("p", { class: "muted" }, t("report.not_recorded"));

  function percent(item) {
    if (item.percent_week == null) return t("report.not_recorded");
    const text = t("report.percent", { percent: number(item.percent_week) });
    return item.unmeasured_runs ? text + " " + t("report.unmeasured", { count: item.unmeasured_runs }) : text;
  }
  const tokens = (item) => t("report.tokens", { count: Object.values(item.tokens).reduce((sum, count) => sum + count, 0) });

  function done(found) {
    const d = found.done;
    const summary = el("div", { class: "row" },
      el("span", {}, el("b", {}, String(d.merged.length)), " " + t("report.merged_count")),
      d.median_minutes != null ? el("span", {}, duration(d.median_minutes) + " " + t("report.median")) : null,
      d.longest ? el("span", {}, duration(d.longest.minutes) + " " + t("report.longest") + " " + d.longest.ref) : null);
    const merged = d.merged.map((m) => taskRow(m.ref, m.title, m.took_minutes != null ? duration(m.took_minutes) : null));
    const epics = d.epics.map((e) => el("ion-item", { "data-ref": e.ref },
      el("ion-label", {}, el("h3", {}, e.title),
        el("ion-progress-bar", { value: String(e.all ? e.done / e.all : 0) }),
        el("p", {}, e.ref + " · " + t("report.of", { done: e.done, all: e.all }) + (e.added ? " · " + t("report.added", { count: e.added }) : "")
          + (e.added && !e.added_known ? " · " + t("report.added_unknown") : "")))));
    return [block(t("report.done"), "", [summary, ...merged]), block(t("report.epics"), "", epics.length ? epics : none())];
  }

  function limits(found) {
    const l = found.limits;
    const pools = l.providers.map((p) => el("ion-item", {}, el("div", { class: "pool" }, el("b", {}, p.name),
      [["five_hour", "report.five_hour"], ["week", "report.week_window"]].map(([key, label]) => el("div", {},
        el("div", { class: "row" }, el("span", {}, t(label) + (p[key + "_resets"] ? " · " + t("report.resets", { at: new Date(p[key + "_resets"]).toLocaleString(undefined, { day: "numeric", month: "short", hour: "numeric", minute: "2-digit" }) }) : "")), el("b", {}, number(p[key]) + " %")),
        el("ion-progress-bar", { color: tone(p[key]), value: String(Math.min(p[key], 100) / 100) }))))));
    const rows = (items, make) => items.length ? items.map(make) : unrecorded();
    const shown = l.providers.length > 0 || [...l.by_task, ...l.by_role].some((item) => item.percent_week != null);
    return [block(t("report.limits"), "", pools.length ? pools : unrecorded()),
      block(t("report.by_task"), t("report.of_week"), rows(l.by_task, (item) => taskRow(item.ref, item.title || item.ref, percent(item), el("p", {}, tokens(item))))),
      block(t("report.by_role"), t("report.of_week"), rows(l.by_role, (item) => el("ion-item", {},
        el("ion-label", {}, el("h3", {}, item.role), el("p", {}, tokens(item))), el("ion-note", { slot: "end" }, el("span", {}, percent(item)))))),
      shown ? el("p", { class: "muted" }, t("report.limits_caveat")) : null];
  }

  function stuck(found) {
    const s = found.stuck;
    const refs = (items) => items.map((ref) => taskRow(ref, ref, null));
    const cause = (name) => name in CAUSES ? CAUSES[name]() : name;
    const since = s.fixes_since && new Date(s.fixes_since) > new Date(found.from) ? s.fixes_since.slice(0, 10) : null;
    const causes = Object.entries(s.causes).filter(([, count]) => count).map(([name, count]) => row(cause(name), String(count)));
    return [block(t("report.stuck"), "", [
        row(t("report.first_review"), t("report.first_review_value", s.first_review)),
        row(t("report.asked"), String(s.asked)),
        row(t("report.waited"), s.waited_minutes != null ? duration(s.waited_minutes) : t("report.not_recorded")),
        row(t("report.gave_up"), String(s.gave_up.length))]),
      s.round_limit.length ? block(t("report.round_limit"), "", refs(s.round_limit)) : null,
      block(t("report.fixes"), String(s.fixes.length), [...refs(s.fixes),
        el("p", { class: "muted" }, t("report.fixes_scope") + (since ? " · " + t("report.fixes_since", { since }) : ""))]),
      block(t("report.causes"), "", causes.length ? causes : none())];
  }

  function more(found) {
    const ended = found.ended.map((e) => taskRow(e.ref, e.ref, e.reason));
    return block(t("report.more"), "", [
      ...(ended.length ? ended : [none()]),
      ...Object.entries(found.rounds).map(([role, count]) => row(t("report.rounds") + " · " + role, role + ": " + count)),
      row("", t("report.owner_answers", { count: found.owner_answers })),
      row("", t("report.orchestrator_answers", { count: found.orchestrator_answers ?? 0 }))]);
  }

  // The date sheet of Custom: two days, the last one included.
  async function pick(load) {
    const [from, to] = custom ? [custom[0], ymd(plus(noon(custom[1]), -1))] : range().map(ymd);
    const first = el("ion-datetime", { presentation: "date", value: from }), last = el("ion-datetime", { presentation: "date", value: to });
    const modal = el("ion-modal", {},
      el("ion-header", {}, el("ion-toolbar", {}, el("ion-title", {}, el("span", {}, t("report.custom"))))),
      el("ion-content", {}, el("ion-list", {},
        el("ion-item", {}, el("ion-label", {}, el("span", {}, t("report.from"))), first),
        el("ion-item", {}, el("ion-label", {}, el("span", {}, t("report.to"))), last)),
        el("div", { class: "row" },
          button(t("button.cancel"), () => modal.dismiss()),
          button(t("button.show"), async () => {
            const a = String(first.value).slice(0, 10), b = String(last.value).slice(0, 10);
            custom = [a, ymd(plus(noon(b < a ? a : b), 1))];
            period = "custom";
            await modal.dismiss();
            await load();
          }, { "data-show": "" }))));
    modal.addEventListener("didDismiss", () => modal.remove());
    document.body.append(modal);
    await modal.present();
  }

  PAGES.report = {
    tab: "report", lists: true, title: () => t("page.report"),
    async render(root) {
      const again = () => PAGES.report.render(root);      // a new read of the page, not a second write of this one
      const load = async () => {
        if (period === "custom" && !custom) period = "week";
        const [from, to] = range();
        let found = null, failed = null;
        try { found = await SP.get("/api/report?from=" + ymd(from) + "&to=" + ymd(to)); } catch (error) { failed = error; }
        const status = failed && failed.status ? t("api.http_error", { status: failed.status }) : null;
        const step = (change) => () => guard(() => { offset += change; return again(); });
        const arrows = period === "custom";
        root.replaceChildren(
          el("ion-segment", { value: period, onionChange: (event) => guard(async () => {
            const value = event.detail.value;
            if (value === period) return;
            if (value === "custom") { await pick(again); return; }
            period = value; offset = 0; await again();
          }) }, ["day", "week", "month", "custom"].map((name) => el("ion-segment-button", { value: name }, el("ion-label", {}, el("span", {}, PERIODS[name]()))))),
          el("div", { class: "row" },
            el("ion-button", Object.assign({ "data-nav": "prev", fill: "clear", onclick: step(-1) }, arrows ? { disabled: "" } : {}), el("ion-icon", { slot: "icon-only", name: "chevron-back" })),
            el("span", { "data-range": "", onclick: () => { if (arrows) guard(() => pick(again)); } }, rangeText()),
            el("ion-button", Object.assign({ "data-nav": "next", fill: "clear", onclick: step(1) }, arrows || offset >= 0 ? { disabled: "" } : {}), el("ion-icon", { slot: "icon-only", name: "chevron-forward" }))),
          // A read that failed takes the figures' place: the page root still holds what was drawn before, maybe by another tab.
          ...(failed ? [block(t("report.failed"), "", [el("p", { class: "muted" }, failed.message),
              status && status !== failed.message ? el("p", { class: "muted" }, status) : null].filter(Boolean))]
            : [...done(found), ...limits(found), ...stuck(found), more(found)].filter(Boolean)));
      };
      await load();
    },
  };
}
