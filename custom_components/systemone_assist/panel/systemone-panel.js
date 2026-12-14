/* System One Assist panel: how each request moved through the pipeline.
 *
 * One box per step, in order. A decision-model question shows its prompt and, beneath it, a bar for
 * every option's probability (the options the pipeline took are marked). An LLM step shows its prompt
 * and the answer it gave. Every box shows how long its step took. Past requests are listed on the left;
 * a request typed here runs for real, then shows up in the list.
 *
 * Plain JavaScript, no build step. All text from requests and devices goes in with textContent
 * (helper h), never as HTML.
 */

const SHOW_OPTIONS = 12;   // bars shown before "show more"

const KINDS = {
  decision: "Decision model",
  llm_value: "LLM · value",
  llm_reply: "LLM · reply",
  service: "Home Assistant · action",
  state: "Home Assistant · read",
  skipped: "Skipped",
  rewrite: "Home Assistant · aliases",
};

function h(tag, props, ...kids) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(props || {})) {
    if (value === false || value == null) continue;
    if (key === "class") el.className = value;
    else if (key === "style") el.style.cssText = value;
    else if (key.startsWith("on")) el.addEventListener(key.slice(2), value);
    else el.setAttribute(key, value === true ? "" : value);
  }
  for (const kid of kids.flat(Infinity)) {
    if (kid == null || kid === false) continue;
    el.append(kid);   // a string becomes a text node, a Node is added as is
  }
  return el;
}

// replaceChildren, minus the nulls and falses that would otherwise be written as text
const setKids = (el, ...kids) => el.replaceChildren(...kids.flat(Infinity).filter((k) => k != null && k !== false));

const OUTCOMES = {
  correct: { label: "Correct", chip: "actions", note: "everything as expected" },
  detour: { label: "Right result, wrong step", chip: "not_sure", note: "the actions taken (or not taken) were right, but a question on the way was answered differently" },
  settings: { label: "Wrong settings", chip: "not_sure", note: "the right actions on the right devices, with other settings" },
  wrong_actions: { label: "Wrong actions", chip: "error", note: "an action on the wrong device, the wrong action, or a missing one" },
};
const outcomeOf = (r) => r.benchmark.outcome || (r.benchmark.passed ? "correct" : "wrong_actions");
const fmtMs = (ms) => (ms == null ? "" : ms >= 1000 ? `${(ms / 1000).toFixed(2)} s` : `${ms} ms`);

function fmtPercent(p) {
  if (p > 0 && p < 0.001) return "<0.1%";
  return `${(p * 100).toFixed(p >= 0.995 || p < 0.1 ? 1 : 0)}%`;
}

const fmtValue = (v) => (typeof v === "string" ? v : JSON.stringify(v, null, 2));

function fmtTime(iso) {
  const d = new Date(iso);
  if (isNaN(d)) return "";
  const today = new Date().toDateString() === d.toDateString();
  return d.toLocaleString([], today ? { hour: "numeric", minute: "2-digit", second: "2-digit" }
    : { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
}

const STYLE = `
  :host { display: flex; flex-direction: column; height: 100%; height: 100dvh; overflow: hidden; box-sizing: border-box; color: var(--primary-text-color);
          background: var(--primary-background-color); font-family: var(--paper-font-body1_-_font-family, Roboto, sans-serif); }
  * { box-sizing: border-box; }
  .bar { flex: none; display: flex; align-items: center; gap: 8px; height: 56px; padding: 0 16px;
         background: var(--app-header-background-color, var(--primary-color)); color: var(--app-header-text-color, #fff); }
  .bar h1 { font-size: 20px; font-weight: 400; margin: 0; }
  .bar button { background: none; border: 0; color: inherit; font-size: 22px; cursor: pointer; padding: 4px 8px; }
  .layout { display: flex; flex: 1; min-height: 0; overflow: hidden; }
  .side { width: 360px; flex: none; min-height: 0; display: flex; flex-direction: column; border-right: 1px solid var(--divider-color); }
  .main { flex: 1; min-height: 0; overflow-y: auto; padding: 16px; min-width: 0; }
  .ask { flex: none; padding: 12px; border-bottom: 1px solid var(--divider-color); display: grid; gap: 8px; }
  .ask .line { display: flex; gap: 8px; }
  input, select, button.send { font: inherit; color: var(--primary-text-color); background: var(--card-background-color, #fff);
         border: 1px solid var(--divider-color); border-radius: 8px; padding: 8px 10px; min-width: 0; }
  input { flex: 1; }
  select { width: 100%; }
  button.send { background: var(--primary-color); color: var(--text-primary-color, #fff); border-color: transparent; cursor: pointer; }
  button.send:disabled { opacity: .5; cursor: default; }
  .note { font-size: 12px; color: var(--secondary-text-color); }
  .error-text { color: var(--error-color, #db4437); font-size: 13px; }
  .list { overflow-y: auto; flex: 1; min-height: 0; }
  .item { padding: 10px 14px; border-bottom: 1px solid var(--divider-color); cursor: pointer; }
  .item:hover { background: var(--secondary-background-color, rgba(127,127,127,.08)); }
  .item.sel { background: var(--secondary-background-color, rgba(127,127,127,.12)); box-shadow: inset 3px 0 var(--primary-color); }
  .item .text { overflow: hidden; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; word-break: break-word; }
  .item .meta, .chips { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 4px; font-size: 12px; color: var(--secondary-text-color); align-items: center; }
  .chip { padding: 1px 8px; border-radius: 10px; border: 1px solid var(--divider-color); font-size: 12px; }
  .chip.actions { border-color: var(--success-color, #43a047); color: var(--success-color, #43a047); }
  .chip.error, .chip.cannot { border-color: var(--error-color, #db4437); color: var(--error-color, #db4437); }
  .chip.not_sure, .chip.nothing { border-color: var(--warning-color, #f4a000); color: var(--warning-color, #f4a000); }
  .tabs { margin-left: auto; display: flex; gap: 4px; }
  .bar .tab { font: inherit; font-size: 15px; padding: 6px 12px; border-radius: 8px; opacity: .75; }
  .bar .tab.on { background: rgba(255,255,255,.22); opacity: 1; }
  .filters { display: flex; gap: 6px; flex-wrap: wrap; }
  .fbtn { font: inherit; font-size: 13px; padding: 3px 12px; border-radius: 14px; cursor: pointer; background: none;
          color: var(--primary-text-color); border: 1px solid var(--divider-color); }
  .fbtn.on { background: var(--primary-color); color: var(--text-primary-color, #fff); border-color: transparent; }
  .big { font-size: 28px; font-weight: 500; margin: 2px 0 10px; }
  .sub { margin: 14px 0 4px; font-size: 12px; text-transform: uppercase; letter-spacing: .04em; color: var(--secondary-text-color); }
  .fill.bad { background: var(--error-color, #db4437); }
  .fill.good { background: var(--success-color, #43a047); }
  .cols { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; margin-top: 8px; }
  @media (max-width: 800px) { .cols { grid-template-columns: 1fr; } }
  .empty { padding: 24px 16px; color: var(--secondary-text-color); }
  .card { background: var(--card-background-color, #fff); border-radius: var(--ha-card-border-radius, 12px);
          border: 1px solid var(--divider-color); padding: 14px 16px; margin: 0 auto 12px; max-width: 900px; }
  .summary .req { font-size: 20px; word-break: break-word; }
  .summary .reply { margin-top: 10px; padding: 8px 12px; border-left: 3px solid var(--primary-color); background: var(--secondary-background-color, rgba(127,127,127,.08)); white-space: pre-wrap; word-break: break-word; }
  .summary .banner { margin-top: 10px; color: var(--error-color, #db4437); white-space: pre-wrap; }
  .head { display: flex; justify-content: space-between; align-items: baseline; gap: 12px; font-size: 12px; color: var(--secondary-text-color); margin-bottom: 6px; }
  .head .tag { text-transform: uppercase; letter-spacing: .04em; }
  .head .ms { font-variant-numeric: tabular-nums; white-space: nowrap; }
  .prompt { font-weight: 500; margin-bottom: 10px; white-space: pre-wrap; word-break: break-word; }
  .row { display: grid; grid-template-columns: minmax(110px, 38%) 1fr 52px; align-items: center; gap: 10px; padding: 2px 0; font-size: 14px; }
  .row .label { word-break: break-word; }
  .row.picked .label { font-weight: 600; }
  .row.picked .label::before { content: "\\2713  "; color: var(--primary-color); }
  .track { height: 14px; border-radius: 7px; background: var(--secondary-background-color, rgba(127,127,127,.15)); overflow: hidden; }
  .fill { height: 100%; border-radius: 7px; background: var(--disabled-color, #9e9e9e); min-width: 1px; }
  .row.picked .fill { background: var(--primary-color); }
  .val { text-align: right; font-variant-numeric: tabular-nums; color: var(--secondary-text-color); font-size: 13px; }
  .row.picked .val { color: var(--primary-text-color); font-weight: 600; }
  .more { margin-top: 6px; background: none; border: 0; color: var(--primary-color); cursor: pointer; font: inherit; font-size: 13px; padding: 2px 0; }
  .answer-label { margin: 10px 0 4px; font-size: 12px; color: var(--secondary-text-color); text-transform: uppercase; letter-spacing: .04em; }
  pre { margin: 0; white-space: pre-wrap; word-break: break-word; font-family: var(--code-font-family, monospace); font-size: 13px; }
  .answer, .detail { padding: 8px 10px; border-radius: 8px; background: var(--secondary-background-color, rgba(127,127,127,.1)); }
  details { margin-top: 8px; font-size: 13px; color: var(--secondary-text-color); }
  details summary { cursor: pointer; }
  details pre { margin-top: 6px; color: var(--primary-text-color); }
  @media (max-width: 800px) {
    .layout { flex-direction: column; }
    .side { width: auto; border-right: 0; border-bottom: 1px solid var(--divider-color); max-height: 40%; }
  }
`;

class SystemOnePanel extends HTMLElement {
  constructor() {
    super();
    this.records = [];
    this.selected = null;      // a record id
    this.following = true;     // keep the newest request selected
    this.pending = 0;          // requests sent from this page and not answered yet
    this.askError = null;
    this.areas = [];
    this.view = "requests";   // or "benchmark"
    this.bench = null;         // the loaded benchmark file, or false when there is none
    this.benchSelected = null; // a benchmark record id, null for the overview
    this.filter = "all";       // all | an outcome key (correct, detour, settings, wrong_actions)
    this._narrow = false;
    this._started = false;
    this.attachShadow({ mode: "open" });
  }

  set hass(hass) {
    this._hass = hass;
    if (!this._started) {
      this._started = true;
      this._start();
    }
  }
  set narrow(value) { if (value !== this._narrow) { this._narrow = value; if (this._started) this._renderBar(); } }
  set route(_) {}
  set panel(_) {}

  disconnectedCallback() {
    if (this._unsub) { this._unsub(); this._unsub = null; }
    this._started = false;
  }

  async _start() {
    this._build();
    try {
      const [info, history] = await Promise.all([
        this._hass.callWS({ type: "systemone_assist/info" }),
        this._hass.callWS({ type: "systemone_assist/history" }),
      ]);
      this.areas = info.areas;
      this.records = history.records;
      this._renderSide();
      if (this.records.length) this.selected = this.records[0].id;
      this._renderList();
      this._renderDetail();
      this._unsub = await this._hass.connection.subscribeMessage((record) => this._onRecord(record),
        { type: "systemone_assist/subscribe" });
    } catch (err) {
      this.listEl.replaceChildren(h("div", { class: "empty error-text" }, `Could not load: ${err.message || err.code || err}`));
    }
  }

  _onRecord(record) {
    if (this.records.some((r) => r.id === record.id)) return;
    this.records.unshift(record);
    if (this.following) this.selected = record.id;
    this._renderList();
    this._renderDetail();
  }

  // ---- layout
  _build() {
    this.barEl = h("div", { class: "bar" });
    this.askEl = h("div", { class: "ask" });
    this.listEl = h("div", { class: "list" });
    this.detailEl = h("div", { class: "main" });
    this.shadowRoot.replaceChildren(h("style", {}, STYLE), this.barEl,
      h("div", { class: "layout" }, h("div", { class: "side" }, this.askEl, this.listEl), this.detailEl));
    this._renderBar();
    this._renderSide();
    this.listEl.replaceChildren(h("div", { class: "empty" }, "Loading..."));
  }

  _renderBar() {
    const tab = (view, label) => h("button", { class: `tab${this.view === view ? " on" : ""}`, type: "button",
      onclick: () => { if (this.view !== view) this._setView(view); } }, label);
    setKids(this.barEl,
      this._narrow ? h("button", { title: "Menu", onclick: () => this.dispatchEvent(
        new Event("hass-toggle-menu", { bubbles: true, composed: true })) }, "☰") : null,
      h("h1", {}, "System One Assist"),
      h("div", { class: "tabs" }, tab("requests", "Requests"), tab("benchmark", "Benchmark")));
  }

  async _setView(view) {
    this.view = view;
    this._renderBar();
    if (view === "benchmark" && this.bench === null) {
      this.listEl.replaceChildren(h("div", { class: "empty" }, "Loading..."));
      try {
        this.bench = (await this._hass.callWS({ type: "systemone_assist/benchmark" })).benchmark || false;
      } catch (err) {
        this.bench = false;
      }
    }
    this._renderSide();
    this._renderList();
    this._renderDetail();
  }

  _renderSide() {
    if (this.view === "requests") { this._renderAsk(); return; }
    const records = this.bench ? this.bench.records : [];
    const count = (f) => records.filter((r) => f === "all" || outcomeOf(r) === f).length;
    const btn = (f, label) => h("button", { class: `fbtn${this.filter === f ? " on" : ""}`, type: "button",
      onclick: () => { this.filter = f; this._renderSide(); this._renderList(); } }, `${label} ${count(f)}`);
    setKids(this.askEl, h("div", { class: "filters" }, btn("all", "All"),
      Object.entries(OUTCOMES).map(([k, o]) => btn(k, o.label))));
  }

  _records() {
    if (this.view === "requests") return this.records;
    if (!this.bench) return [];
    return this.bench.records.filter((r) => this.filter === "all" || outcomeOf(r) === this.filter);
  }
  _sel() { return this.view === "requests" ? this.selected : this.benchSelected; }
  _select(id) {
    if (this.view === "requests") { this.selected = id; this.following = id === this.records[0].id; } else this.benchSelected = id;
    this._renderList();
    this._renderDetail();
  }

  _renderAsk() {
    const input = h("input", { type: "text", placeholder: "Type a request, e.g. turn off the lights", maxlength: "2000" });
    const area = h("select", { title: "Where the request comes from" },
      h("option", { value: "" }, "No specified room"),
      this.areas.map((name) => h("option", { value: name }, `From ${name}`)));
    const send = h("button", { class: "send", type: "button" }, "Send");
    const go = async () => {
      const text = input.value.trim();
      if (!text) return;
      input.value = "";
      this.askError = null;
      this.pending += 1;
      this._renderList();
      try {
        const reply = await this._hass.callWS({ type: "systemone_assist/ask", text, area: area.value || null });
        if (reply.record) { this.following = true; this._onRecord(reply.record); }
      } catch (err) {
        this.askError = err.message || err.code || String(err);
      } finally {
        this.pending -= 1;
        this._renderList();
      }
    };
    send.addEventListener("click", go);
    input.addEventListener("keydown", (ev) => { if (ev.key === "Enter") go(); });
    this.askEl.replaceChildren(
      h("div", { class: "line" }, input, send), area,
      h("div", { class: "note" }, "A request runs for real: the devices it picks will change."));
  }

  _renderList() {
    const bench = this.view === "benchmark";
    const items = this._records().map((r) => h("div", {
      class: `item${r.id === this._sel() ? " sel" : ""}`,
      onclick: () => this._select(r.id),
    }, h("div", { class: "text" }, r.request),
    bench ? h("div", { class: "meta" },
      h("span", { class: `chip ${OUTCOMES[outcomeOf(r)].chip}` }, OUTCOMES[outcomeOf(r)].label),
      fmtMs(r.ms))
      : h("div", { class: "meta" }, fmtTime(r.time), h("span", { class: `chip ${r.plan}` }, r.plan), fmtMs(r.ms))));
    if (bench) {
      const overview = h("div", { class: `item${this.benchSelected === null ? " sel" : ""}`, onclick: () => this._select(null) },
        h("div", { class: "text" }, this.bench ? this.bench.name : "Benchmark"), h("div", { class: "meta" }, "Overview"));
      setKids(this.listEl, overview, items);
      return;
    }
    const running = this.pending
      ? h("div", { class: "item" }, h("div", { class: "text" }, "Running..."),
          h("div", { class: "meta" }, `${this.pending} request${this.pending > 1 ? "s" : ""} in progress`)) : null;
    const askErr = this.askError ? h("div", { class: "item error-text" }, this.askError) : null;
    setKids(this.listEl, running, askErr,
      items.length || running ? items : h("div", { class: "empty" }, "No requests yet. Type one above, or speak to the assistant."));
  }

  _renderDetail() {
    if (this.view === "benchmark") {
      if (!this.bench) {
        this.detailEl.replaceChildren(h("div", { class: "empty" }, "No benchmark results here yet. Run tests/eval_http.py with --records, "
          + "and put the file in the Home Assistant config folder as systemone_assist_benchmark.json (or start tests/dev_ha.py with --benchmark FILE)."));
        return;
      }
      const picked = this.bench.records.find((r) => r.id === this.benchSelected);
      if (!picked) { this.detailEl.replaceChildren(this._overview(this.bench)); this.detailEl.scrollTop = 0; return; }
      this.detailEl.replaceChildren(this._summary(picked), this._benchCard(picked), ...picked.steps.map((s, i) => this._step(s, i + 1)));
      this.detailEl.scrollTop = 0;
      return;
    }
    const record = this.records.find((r) => r.id === this.selected);
    if (!record) { this.detailEl.replaceChildren(h("div", { class: "empty" }, "Select a request.")); return; }
    this.detailEl.replaceChildren(this._summary(record), ...record.steps.map((s, i) => this._step(s, i + 1)));
    this.detailEl.scrollTop = 0;
  }

  // ---- one request
  _summary(r) {
    return h("div", { class: "card summary" },
      h("div", { class: "head" }, h("span", { class: "tag" }, "Request"), h("span", { class: "ms" }, `${fmtMs(r.ms)} in total`)),
      h("div", { class: "req" }, r.request),
      h("div", { class: "chips" },
        h("span", { class: `chip ${r.plan}` }, r.plan),
        r.satellite_area ? h("span", {}, `from ${r.satellite_area}`) : h("span", {}, "no room known"),
        h("span", {}, `${r.decision_calls} decision-model call${r.decision_calls === 1 ? "" : "s"}`),
        r.decision_server ? h("span", {}, `via ${r.decision_server}`) : null,
        h("span", {}, fmtTime(r.time))),
      r.benchmark ? null : h("div", { class: "reply" }, r.reply),
      r.error ? h("div", { class: "banner" }, r.error) : null,
      h("details", {}, h("summary", {}, "State sent to the decision model and the pipeline's own trace"),
        h("pre", {}, `${r.state}\n\n${(r.trace || []).join("\n")}`)));
  }

  // ---- benchmark
  _barRow(label, value, total, cls) {
    const p = total ? value / total : 0;
    return h("div", { class: "row" }, h("div", { class: "label" }, label),
      h("div", { class: "track" }, h("div", { class: `fill ${cls || ""}`, style: `width:${p * 100}%` })),
      h("div", { class: "val" }, `${value}/${total}`));
  }

  _overview(b) {
    const s = b.summary;
    const names = { home_llm: "Device requests (home-llm)", massive: "Out-of-scope and other (MASSIVE)", cases: "Cases" };
    const stages = { category: "Type of device", device: "Which device", action: "Which action", settings: "Settings" };
    const failed = s.total - s.passed;
    return h("div", { class: "card summary" },
      h("div", { class: "head" }, h("span", { class: "tag" }, "Benchmark"), h("span", { class: "ms" }, fmtTime(b.date))),
      h("div", { class: "req" }, b.name),
      h("div", { class: "chips" }, h("span", {}, `model ${b.model}`), h("span", {}, `via ${(b.servers || []).join(", ")}`)),
      h("div", { class: "sub" }, "Whole requests correct"),
      h("div", { class: "big" }, `${s.passed} / ${s.total}  (${(100 * s.passed / s.total).toFixed(1)}%)`),
      Object.entries(s.by_source || {}).map(([k, v]) => this._barRow(names[k] || k, v.passed, v.total, "good")),
      h("div", { class: "sub" }, "Outcomes"),
      Object.entries(OUTCOMES).map(([k, o]) => this._barRow(o.label, (s.outcomes || {})[k] ?? (k === "correct" ? s.passed : 0), s.total, k === "correct" ? "good" : "bad")),
      h("div", { class: "note" }, Object.values(OUTCOMES).slice(1).map((o) => `${o.label}: ${o.note}.`).join(" ")),
      h("div", { class: "sub" }, `Where the ${failed} not-fully-correct requests first went wrong`),
      Object.entries(stages).map(([k, label]) => this._barRow(label, (s.failed_at || {})[k] || 0, failed, "bad")),
      h("div", { class: "sub" }, "Speed"),
      h("div", {}, `${fmtMs(s.median_ms)} median per request, ${fmtMs(s.max_ms)} slowest, ${s.median_calls} decision-model calls (median)`),
      h("div", { class: "note", style: "margin-top:10px" }, "Correct means every device, action and setting is right and every question was answered as expected. Pick a case on the left to see its questions."));
  }

  _benchCard(r) {
    const b = r.benchmark;
    const show = (x) => {
      if (typeof x === "string") return x;
      const lines = Object.entries(x || {}).map(([label, acts]) => `${label}:\n` + Object.entries(acts).map(
        ([a, f]) => `   ${a}${f.length ? ` (${f.join(", ")})` : ""}`).join("\n"));
      return lines.length ? lines.join("\n") : "no actions";
    };
    return h("div", { class: "card" },
      h("div", { class: "head" }, h("span", { class: "tag" }, "Benchmark"),
        h("span", { class: `chip ${OUTCOMES[outcomeOf(r)].chip}` }, OUTCOMES[outcomeOf(r)].label),
        b.stage ? h("span", { class: "chip" }, `first wrong step: ${b.stage}`) : null),
      h("div", { class: "cols" },
        h("div", {}, h("div", { class: "answer-label" }, "Expected"), h("div", { class: "answer" }, h("pre", {}, show(b.expected)))),
        h("div", {}, h("div", { class: "answer-label" }, "Got"), h("div", { class: "answer" }, h("pre", {}, show(b.got))))),
      h("div", { class: "note", style: "margin-top:8px" }, `${b.devices} devices in this home`));
  }

  _step(step, n) {
    const head = h("div", { class: "head" },
      h("span", { class: "tag" }, `${n}. ${KINDS[step.kind] || step.kind}`),
      h("span", { class: "ms" }, fmtMs(step.ms)));
    let body;
    switch (step.kind) {
      case "decision": body = this._decision(step); break;
      case "llm_value":
        body = [h("div", { class: "prompt" }, step.instruction),
          this._answer(step), this._more("Request and schema sent", `${step.request || ""}\n\n${fmtValue(step.schema)}`)];
        break;
      case "llm_reply":
        body = [h("div", { class: "prompt" }, step.prompt),
          this._answer(step), step.history ? h("div", { class: "note" }, `${step.history} earlier messages sent too`) : null];
        break;
      case "service":
        body = [h("div", { class: "prompt" }, `${step.service} on ${step.entity_id}`),
          step.data && Object.keys(step.data).length ? h("div", { class: "detail" }, h("pre", {}, fmtValue(step.data))) : null,
          h("div", { class: "note" }, `For: ${(step.for || []).join(", ")}`),
          h("div", { class: "answer-label" }, "Result"), h("div", { class: "answer" }, h("pre", {}, String(step.result ?? "?")))];
        break;
      case "state":
        body = [h("div", { class: "prompt" }, `Read ${step.entity_id}`), h("div", { class: "answer" }, h("pre", {}, step.fact))];
        break;
      case "rewrite":
        body = [h("div", { class: "answer-label" }, "Request"), h("div", { class: "answer" }, h("pre", {}, step.request)),
          h("div", { class: "answer-label" }, "Sent to the decision model"), h("div", { class: "answer" }, h("pre", {}, step.rewritten)),
          ...(step.notes || []).map((a) => h("div", { class: "note" },
            a.name ? `${a.kind} alias "${a.alias}" is ${a.name}` : `${a.kind} alias "${a.alias}" left alone: ${a.skipped}`))];
        break;
      case "skipped":
        body = [h("div", { class: "prompt" }, `Skipped '${step.action}' on ${step.entity_id}`), h("div", { class: "answer" }, h("pre", {}, step.reason))];
        break;
      default: body = [h("pre", {}, fmtValue(step))];
    }
    return h("div", { class: "card" }, head, body);
  }

  _answer(step) {
    if (step.error) return [h("div", { class: "answer-label" }, "Error"), h("div", { class: "answer error-text" }, h("pre", {}, step.error))];
    return [h("div", { class: "answer-label" }, "Answer"),
      h("div", { class: "answer" }, h("pre", {}, "output" in step ? fmtValue(step.output) : "(no answer)"))];
  }

  _more(label, text) {
    return text.trim() ? h("details", {}, h("summary", {}, label), h("pre", {}, text)) : null;
  }

  // ---- a decision-model question: the prompt, then a bar per option
  _decision(step) {
    const answer = step.answer || {};
    let rows;
    let picked;
    if (!step.options && "noul" in answer) {   // a yes/no check: one probability
      rows = [["Yes", Number(answer.noul)]];
      picked = new Set(step.picked === true ? ["Yes"] : []);
    } else {
      const probs = new Map((step.options || []).map((o) => [o, 0]));
      for (const [k, v] of Object.entries(answer)) probs.set(k, Number(v));
      rows = [...probs.entries()].sort((a, b) => b[1] - a[1]);
      picked = new Set(Array.isArray(step.picked) ? step.picked : []);
    }
    const bar = ([label, p]) => h("div", { class: `row${picked.has(label) ? " picked" : ""}` },
      h("div", { class: "label" }, label),
      h("div", { class: "track" }, h("div", { class: "fill", style: `width:${Math.max(0, Math.min(1, p)) * 100}%` })),
      h("div", { class: "val" }, fmtPercent(p)));
    const box = h("div", {}, rows.slice(0, SHOW_OPTIONS).map(bar));
    if (rows.length > SHOW_OPTIONS) {
      const button = h("button", { class: "more", type: "button", onclick: () => {
        box.append(...rows.slice(SHOW_OPTIONS).map(bar));
        button.remove();
      } }, `Show ${rows.length - SHOW_OPTIONS} more option${rows.length - SHOW_OPTIONS > 1 ? "s" : ""}`);
      box.append(button);
    }
    return [h("div", { class: "prompt" }, step.question), "answer" in step ? box : h("div", { class: "note" }, "(no answer)")];
  }
}

customElements.define("systemone-assist-panel", SystemOnePanel);
