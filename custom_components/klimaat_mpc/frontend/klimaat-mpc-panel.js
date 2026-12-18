/* Klimaat MPC dashboard panel — vanilla web component, no build step, no external deps. */
const DOMAIN = "klimaat_mpc";
const MODE_LABEL = { auto: "Automatisch", heat: "Verwarmen", cool: "Koelen", off: "Uit" };
const MODE_SHORT = [["auto", "Auto", "⟳"], ["heat", "Warm", "🔥"], ["cool", "Koel", "❄"], ["off", "Uit", "⏻"]];
const SETBACK_LABEL = { auto: "Airco blijft aan (verwarmen of koelen)", optimal: "MPC mag airco uitzetten", regime: "Airco blijft aan (seizoen)" };
const CV_LABEL = { off: "Uit", assist: "Bijspringen als airco het niet trekt", assist_primary: "Bijspringen + primair onder drempel" };
const ACT_LABEL = { heating: "verwarmt", cooling: "koelt", idle: "stand-by", off: "uit", fan: "ventileert", drying: "droogt" };
const AIRCO_MODE = { heat_cool: "auto", auto: "auto", heat: "verwarmen", cool: "koelen", off: "uit", dry: "drogen", fan_only: "ventilator" };
const COLORS = {
  T: "#ff7043", target: "#43a047", sp: "#1e88e5", out: "#9e9e9e", pred: "#ff7043", base: "#ab47bc",
  teff: "#26a69a", band: "rgba(67,160,71,0.13)", pv: "#f9a825", elec: "#1e88e5", price: "#e53935", hum: "#29b6f6", cv: "#d84315",
};
const FINDING_ICON = [["Warmteverlies", "🏠"], ["Zon", "☀️"], ["offset", "🎯"], ["capaciteit", "⚡"], ["CV", "🔥"],
  ["Regel", "⏱"], ["Voorspel", "📈"], ["Komende", "📅"]];

const fmt = (v, d = 1, u = "") => (v === null || v === undefined || Number.isNaN(v) ? "–" : `${Number(v).toFixed(d).replace(".", ",")}${u}`);
const hhmm = (ts) => new Date(ts * 1000).toLocaleTimeString("nl-NL", { hour: "2-digit", minute: "2-digit" });
const dayhhmm = (ts) => new Date(ts * 1000).toLocaleString("nl-NL", { weekday: "short", hour: "2-digit", minute: "2-digit" });
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const info = (text) => `<span class="info" tabindex="0" title="${esc(text)}">i</span>`;

class KlimaatMpcPanel extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._data = null;
    this._tab = "overview";
    this._room = null;
    this._hours = 48;
    this._offset = 0; // hours looked back from now (0 = live incl. forecast)
    this._view = null; // {t0,t1} after a drag selection (shared by all analysis charts)
    this._pin = null; // time of the pinned tooltip on the analysis charts (shared)
    this._fcView = {}; // zoom per forecast card
    this._fcPin = {}; // pinned tooltip per forecast card
    this._drag = 0; // number of charts with an active pointer (no full re-render meanwhile)
    this._fc = null; // forecast popup data
    this._fcOpen = null; // "out" | "pv" | "price"
    this._detail = null;
    this._detailTs = 0;
    this._showHidden = false;
    this._editing = false;
    this._charts = {};
    this._open = new Set();
    this._introHidden = false;
    this.shadowRoot.addEventListener("focusin", (e) => { if (e.target.matches("input,select")) this._editing = true; });
    this.shadowRoot.addEventListener("focusout", () => { this._editing = false; });
    this.shadowRoot.addEventListener("click", (e) => this._onClick(e));
    // a tap outside an explanation window closes it
    this.shadowRoot.addEventListener("pointerdown", (e) => {
      if (!this._tip || e.composedPath().some((n) => n.classList && (n.classList.contains("info") || n.classList.contains("tippop")))) return;
      this._tip = null;
      this.shadowRoot.querySelectorAll(".tippop").forEach((x) => x.remove());
      this.shadowRoot.querySelectorAll(".info.on").forEach((x) => { x.classList.remove("on"); x.setAttribute("aria-expanded", "false"); });
    });
    this.shadowRoot.addEventListener("change", (e) => this._onChange(e));
    // clickable cards/rows (div role=button) also work with the keyboard
    this.shadowRoot.addEventListener("keydown", (e) => {
      if ((e.key === "Enter" || e.key === " ") && e.target.matches?.("[role=button][data-act]")) { e.preventDefault(); e.target.click(); }
    });
    this._resize = () => this._render();
    try {
      const t = localStorage.getItem("klimaat_mpc_tab"); if (t) this._tab = t;
      this._introHidden = localStorage.getItem("klimaat_mpc_intro") === "hidden";
    } catch (e) { /* ignore */ }
  }

  set hass(h) {
    const first = !this._hass;
    this._hass = h;
    if (first) this._subscribe();
    const mb = this.shadowRoot.querySelector("ha-menu-button");
    if (mb) mb.hass = h;
  }
  set narrow(n) { this._narrow = n; const mb = this.shadowRoot.querySelector("ha-menu-button"); if (mb) mb.narrow = n; }
  set panel(p) { this._panel = p; }

  connectedCallback() {
    window.addEventListener("resize", this._resize);
    if (this._hass && !this._unsub) this._subscribe();
    this._timer = setInterval(() => { if (this._tab === "analysis") this._loadDetail(); }, 60000);
    this._render();
  }
  disconnectedCallback() {
    window.removeEventListener("resize", this._resize);
    clearInterval(this._timer);
    if (this._unsub) { this._unsub.then((u) => u && u()).catch(() => {}); this._unsub = null; }
  }

  _subscribe() {
    if (!this._hass || this._unsub) return;
    this._unsub = this._hass.connection.subscribeMessage((msg) => {
      this._data = msg;
      if (!this._room) {
        const r = (msg.rooms || []).find((x) => x.controllable && !x.hidden) || (msg.rooms || [])[0];
        if (r) this._room = r.area_id;
      }
      if (this._tab === "analysis" && Date.now() - this._detailTs > 60000) this._loadDetail();
      if (!this._editing && !this._drag) this._render();
    }, { type: `${DOMAIN}/subscribe` });
    this._unsub.catch((err) => { this._error = err.message || String(err); this._render(); });
  }

  async _loadDetail() {
    if (!this._hass || !this._room) return;
    try {
      this._detail = await this._hass.callWS({ type: `${DOMAIN}/detail`, area_id: this._room, hours: 168 });
      this._detailTs = Date.now();
      if (!this._editing && !this._drag) this._render();
    } catch (err) {
      this._error = err.message || String(err);
      this._render();
    }
  }

  async _ws(msg) {
    try { await this._hass.callWS(msg); this._error = null; }
    catch (err) { this._error = err.message || String(err); this._render(); }
  }
  _setRoom(area_id, key, value) { return this._ws({ type: `${DOMAIN}/set_room`, area_id, key, value }); }
  _setGlobal(key, value) { return this._ws({ type: `${DOMAIN}/set_global`, key, value }); }

  // ------------------------------------------------------------------ events
  _goto(tab) {
    this._tab = tab;
    this._tip = null;
    try { localStorage.setItem("klimaat_mpc_tab", tab); } catch (err) { /* ignore */ }
    if (tab === "analysis") this._loadDetail();
    const c = this.shadowRoot.querySelector(".content");
    this._render();
    if (c) this.shadowRoot.querySelector(".content").scrollTop = 0;
  }

  _onClick(e) {
    const el = e.target.closest("[data-act]");
    if (!el) return;
    const a = el.dataset.act;
    const room = el.dataset.room;
    if (a === "tab") {
      this._goto(el.dataset.tab);
    } else if (a === "analyse") {
      this._room = room; this._detail = null; this._goto("analysis");
    } else if (a === "step") {
      const r = this._roomById(room);
      const key = el.dataset.key;
      const v = Math.round((Number(r.settings[key]) + Number(el.dataset.delta)) * 10) / 10;
      r.settings[key] = v;
      this._setRoom(room, key, v);
      this._render();
    } else if (a === "control-mode") {
      const nv = el.dataset.v === "active";
      if (nv === !!this._data.settings.active_control) return;
      if (nv && !confirm("Klimaat MPC gaat je airco('s) en CV nu echt aansturen.\n\nJe kunt altijd terug naar 'Observeren'. Doorgaan?")) return;
      this._data.settings.active_control = nv;
      this._setGlobal("active_control", nv);
      this._render();
    } else if (a === "toggle-global") {
      const key = el.dataset.key;
      const nv = !this._data.settings[key];
      this._data.settings[key] = nv;
      this._setGlobal(key, nv);
      this._render();
    } else if (a === "room-mode") {
      const r = this._roomById(room);
      if (r) r.settings.room_mode = el.dataset.v;
      this._setRoom(room, "room_mode", el.dataset.v);
      this._render();
    } else if (a === "hours") {
      this._hours = Number(el.dataset.h); this._offset = 0; this._view = null; this._render();
    } else if (a === "nav") {
      if (this._view && (el.dataset.dir === "zl" || el.dataset.dir === "zr")) {
        const sp = this._view.t1 - this._view.t0;
        const dt = (el.dataset.dir === "zl" ? -0.5 : 0.5) * sp;
        this._setView(this._view.t0 + dt, this._view.t1 + dt);
        return;
      }
      if (this._view) { this._view = null; this._render(); return; }
      const step = el.dataset.dir === "now" ? -Infinity : Number(el.dataset.dir) * this._hours;
      this._offset = Math.max(0, Math.min(168 - this._hours, this._offset + step));
      this._render();
    } else if (a === "fc-reset") {
      delete this._fcView["fc-" + el.dataset.k];
      this._render();
    } else if (a === "fc") {
      this._fcOpen = this._fcOpen === el.dataset.k ? null : el.dataset.k;
      this._render();
    } else if (a === "show-hidden") {
      this._showHidden = !this._showHidden; this._render();
    } else if (a === "intro") {
      this._introHidden = !this._introHidden;
      try { localStorage.setItem("klimaat_mpc_intro", this._introHidden ? "hidden" : "shown"); } catch (err) { /* ignore */ }
      this._render();
    } else if (a === "steady-off") {
      this._ws({ type: `${DOMAIN}/set_room`, area_id: room, key: "steady_mode", value: false });
      const r = this._roomById(room);
      if (r) { r.steady = null; if (r.settings) r.settings.steady_mode = false; }
      this._render();
    } else if (a === "cancel-override") {
      this._ws({ type: `${DOMAIN}/cancel_override`, area_id: room });
      const r = this._roomById(room);
      if (r) { r.override = null; r.manual_until = null; r.fan_until = null; }
      this._render();
    } else if (a === "reset") {
      if (confirm("Het geleerde model van deze kamer wissen? Het leren begint dan opnieuw.")) this._ws({ type: `${DOMAIN}/reset_model`, area_id: room });
    } else if (a === "tip") {
      this._tip = this._tip === el.dataset.tip ? null : el.dataset.tip;
      this._render();
    } else if (a === "details") {
      const id = el.dataset.id;
      if (this._open.has(id)) this._open.delete(id); else this._open.add(id);
    }
  }

  _onChange(e) {
    const el = e.target;
    const scope = el.dataset.scope;
    if (!scope) {
      if (el.dataset.act === "room-select") { this._room = el.value; this._detail = null; this._loadDetail(); this._render(); }
      return;
    }
    const key = el.dataset.key;
    let v;
    if (el.type === "checkbox") v = el.checked;
    else if (el.type === "number") { if (el.value === "") return; v = Number(el.value); if (Number.isNaN(v)) return; if (el.dataset.scale) v = Math.round(v / Number(el.dataset.scale) * 10000) / 10000; }
    else v = el.value;
    if (scope === "room") {
      const r = this._roomById(el.dataset.room);
      if (r) { r.settings[key] = v; if (key === "hidden") { r.hidden = v; r.settings.hidden_set = true; } }
      this._setRoom(el.dataset.room, key, v);
    } else {
      if (key === "active_control" && v && !confirm("Klimaat MPC gaat je airco('s) en CV nu echt aansturen. Doorgaan?")) { el.checked = false; return; }
      this._data.settings[key] = v;
      this._setGlobal(key, v);
    }
    this._editing = false;
    setTimeout(() => this._render(), 50);
  }

  _roomById(id) { return (this._data?.rooms || []).find((r) => r.area_id === id); }

  // ------------------------------------------------------------------ render
  _render() {
    const root = this.shadowRoot;
    const d = this._data;
    const scrollY = root.querySelector(".content")?.scrollTop || 0;
    let body;
    if (this._error && !d) body = `<div class="card err">${esc(this._error)}</div>`;
    else if (!d) body = `<div class="card loading"><div class="spinner"></div>Klimaat MPC laden…</div>`;
    else if (this._tab === "analysis") body = this._analysis(d);
    else if (this._tab === "settings") body = this._settings(d);
    else if (this._tab === "help") body = this._help(d);
    else body = this._overview(d);
    const tabs = [["overview", "Overzicht"], ["analysis", "Analyse"], ["settings", "Instellingen"], ["help", "Uitleg"]];
    root.innerHTML = `<style>${CSS}</style>
      <div class="toolbar">
        <ha-menu-button></ha-menu-button>
        <div class="title">Klimaat</div>
        <nav class="tabs">${tabs.map(([k, l]) =>
          `<button class="tab ${this._tab === k ? "sel" : ""}" data-act="tab" data-tab="${k}">${l}</button>`).join("")}</nav>
      </div>
      <div class="content"><div class="wrap">${this._error && d ? `<div class="card err">${esc(this._error)}</div>` : ""}${body}</div></div>`;
    const mb = root.querySelector("ha-menu-button");
    if (mb) { mb.hass = this._hass; mb.narrow = this._narrow; }
    root.querySelectorAll("details[data-id]").forEach((el) => { if (this._open.has(el.dataset.id)) el.open = true; });
    this._bindCharts();
    // restore the scroll position only now: before the charts are drawn the page is shorter and
    // the browser would clamp it (the "jumping" screen while working with the charts)
    const c = root.querySelector(".content");
    if (c) {
      c.scrollTop = scrollY;
      if (c.scrollTop !== scrollY) requestAnimationFrame(() => { c.scrollTop = scrollY; });
    }
  }

  // group rooms (already sorted by floor level) under their floor; name "" = no heading needed
  _byFloor(rooms) {
    const floors = [];
    for (const r of rooms) {
      const key = r.floor?.id || "none";
      let f = floors.find((x) => x.key === key);
      if (!f) { f = { key, name: r.floor?.name || "Zonder verdieping", rooms: [] }; floors.push(f); }
      f.rooms.push(r);
    }
    if (floors.length === 1 && floors[0].key === "none") floors[0].name = "";
    return floors;
  }

  // ------------------------------------------------------------------ overview
  _controlCard(d) {
    const s = d.settings;
    const active = !!s.active_control;
    const n = d.rooms.filter((r) => r.controllable).length;
    return `<div class="card hero ${active ? "is-active" : "is-observe"}">
      <div class="hero-top">
        <div>
          <div class="eyebrow"><span class="live ${active ? "on" : ""}"></span>Regelmodus</div>
          <div class="hero-title">${active ? "MPC regelt je klimaat" : "MPC kijkt alleen mee"}</div>
          <div class="muted">${active
            ? `De airco wordt alleen bij een schemawissel, thuiskomst/vertrek of een echte afwijking bijgesteld. ${n} kamer(s).`
            : `Er wordt niets aangestuurd. In het logboek per kamer zie je wat MPC <i>zou</i> doen. ${n} kamer(s) gekoppeld.`}</div>
        </div>
        <div class="seg big" role="group">
          <button class="${active ? "" : "sel"}" data-act="control-mode" data-v="observe">👁 Observeren</button>
          <button class="${active ? "sel" : ""}" data-act="control-mode" data-v="active">⚡ Actief regelen</button>
        </div>
      </div>
      <div class="hero-row">
        <button class="switch-row" data-act="toggle-global" data-key="vacation">
          <span class="sw ${s.vacation ? "on" : ""}"><span></span></span>
          <span><b>Vakantiemodus</b><small>${s.vacation
            ? `Aan — minimaal ${fmt(s.vacation_temp, 1, "°")}, ${s.vacation_cool ? `koelen pas boven ${fmt(s.vacation_cool_max, 0, "°")}` : "niet koelen"}${s.vacation_until ? ` · tot ${dayhhmm(Date.parse(s.vacation_until) / 1000)}` : ""}`
            : "Uit — tik om alle kamers zuinig te laten wachten"}</small></span>
        </button>
        <label class="vac-until" title="Vul in wanneer jullie thuiskomen: MPC zorgt dat het huis dan weer op temperatuur is en zet vakantie daarna zelf uit">
          <span>Thuis op</span><input type="datetime-local" data-scope="global" data-key="vacation_until" value="${esc(s.vacation_until || "")}"></label>
        <button class="status-pill" data-act="tab" data-tab="analysis" title="Naar analyse en logboek">${esc(d.status)} ›</button>
      </div>
    </div>`;
  }

  _introCard(d) {
    if (this._introHidden) return "";
    return `<div class="card intro">
      <div class="intro-head"><b>Zo werkt Klimaat MPC</b><button class="link" data-act="intro">verbergen</button></div>
      <div class="steps">
        <div class="stepc"><span>1</span><b>Meten</b><small>Kamer-, buitentemperatuur, zon, prijs en wat de airco doet.</small></div>
        <div class="stepc"><span>2</span><b>Leren</b><small>Hoe snel je kamer afkoelt, opwarmt door zon, en welke airco-stand welke kamertemperatuur geeft.</small></div>
        <div class="stepc"><span>3</span><b>Plannen</b><small>Kijkt 30 uur vooruit en kiest het goedkoopste plan dat op tijd warm/koel is.</small></div>
        <div class="stepc"><span>4</span><b>Aansturen</b><small>Zo min mogelijk wijzigingen (geen gepiep). Eerst alleen observeren.</small></div>
      </div>
      <button class="link" data-act="tab" data-tab="help">Meer uitleg →</button>
    </div>`;
  }

  _tiles(d) {
    const tile = (icon, label, value, sub, tip, fc, go) => {
      const more = fc ? (this._fcOpen === fc ? "verberg verwachting ▴" : "bekijk verwachting ▾") : go ? "instellingen ›" : "";
      const inner = `<div class="ti">${icon}</div><div><div class="tl">${label}</div><div class="tv">${value}</div><div class="ts">${sub}</div>${more ? `<div class="more">${more}</div>` : ""}</div>`;
      return fc
        ? `<button class="tile click ${this._fcOpen === fc ? "sel" : ""}" title="${esc(tip)}" data-act="fc" data-k="${fc}">${inner}</button>`
        : go ? `<button class="tile click" title="${esc(tip)}" data-act="tab" data-tab="${go}">${inner}</button>`
        : `<div class="tile" title="${esc(tip)}">${inner}</div>`;
    };
    const pv = d.has.pv
      ? tile("☀️", "Zonnepanelen", fmt(d.pv_now, 2, " kW"), `verwacht 24 u: ${fmt(d.pv_forecast_24h, 1, " kWh")}`, "Opgewekt vermogen nu en verwachte opbrengst op basis van de weersverwachting", "pv")
      : tile("☀️", "Zonnestraling", fmt(d.ghi, 0, " W/m²"), "berekend uit weer", "Geschatte zonnestraling: bepaalt hoeveel de zon je kamers opwarmt");
    return `<div class="tiles">
      ${tile("🌡", "Buiten", fmt(d.outdoor, 1, " °C"), d.has.forecast ? `verwachting: ${d.has.forecast} uur` : "geen weerverwachting", "Buitentemperatuur; de verwachting wordt gebruikt om vooruit te plannen", "out")}
      ${pv}
      ${tile("€", "Stroomprijs", fmt(d.price_now, 3, ""), d.price_live ? (d.has.price_forecast ? "per kWh · verwachting ✓" : "per kWh · geen verwachting") : "per kWh · vaste prijs", "Met een prijsverwachting verschuift MPC verwarmen/koelen naar goedkope uren", "price")}
      ${tile(d.home ? "🏠" : "🚶", "Aanwezigheid", d.home ? "Thuis" : "Afwezig", d.home ? "schema wordt gevolgd" : (d.expected_return ? `verwacht thuis ${new Date(d.expected_return * 1000).toLocaleTimeString("nl-NL", { hour: "2-digit", minute: "2-digit" })}` : "nacht-/afwezigtemperatuur"), "Bepaald door de aanwezigheidssensor (optioneel) — tik voor de schema's en temperaturen", null, "settings")}
    </div>${this._forecastCard(d)}`;
  }

  async _loadForecast() {
    try {
      this._fc = await this._hass.callWS({ type: `${DOMAIN}/forecast` });
      this._fcTs = Date.now();
      if (!this._editing && !this._drag) this._render();
    } catch (err) { this._error = err.message || String(err); this._render(); }
  }

  _forecastCard(d) {
    const k = this._fcOpen;
    this._fcCharts = {};
    if (!k) return "";
    if (!this._fc || Date.now() - (this._fcTs || 0) > 300000) { if (!this._fcLoading) { this._fcLoading = true; this._loadForecast().finally(() => { this._fcLoading = false; }); } }
    const f = this._fc;
    const title = { out: "🌡 Buitentemperatuur", pv: "☀️ Zonnepanelen", price: "€ Stroomprijs" }[k];
    if (!f) return `<div class="card fc-card"><div class="fc-head"><h3>${title}</h3></div><div class="loading"><div class="spinner"></div>Verwachting laden…</div></div>`;
    const now = Date.now() / 1000;
    const h = f.history || [], p = f.plan;
    const col = (i) => h.filter((r) => r[i] != null).map((r) => [r[0], r[i]]);
    const fut = (key) => (p ? p.t.map((t, i) => [t, p[key][i]]) : []);
    let series, sum = [], unit, dec;
    const nxt = (pts, hrs) => pts.filter((q) => q[0] >= now && q[0] < now + hrs * 3600);
    if (k === "out") {
      unit = "°C"; dec = 1;
      const wx = (f.weather || []).filter((w) => w[1] != null && w[0] >= now - 3600).map((w) => [w[0], w[1]]);
      series = [
        { name: "Gemeten", color: COLORS.out, width: 1.8, pts: col(1), unit },
        { name: "Verwachting (gebruikt door MPC)", color: COLORS.out, width: 1.8, dash: "6 4", pts: fut("tout"), unit },
        { name: "Weerbericht", color: COLORS.base, width: 1.2, dash: "2 4", pts: wx, unit },
      ];
      const n24 = nxt(fut("tout").concat(wx), 24).map((q) => q[1]);
      if (n24.length) sum = [["Laagste komende 24 u", fmt(Math.min(...n24), 1, " °C")], ["Hoogste komende 24 u", fmt(Math.max(...n24), 1, " °C")]];
      const coldest = nxt(fut("tout"), 30).reduce((a, q) => (!a || q[1] < a[1] ? q : a), null);
      if (coldest) sum.push(["Koudst om", dayhhmm(coldest[0])]);
    } else if (k === "pv") {
      unit = "kW"; dec = 2;
      series = [
        { name: "Gemeten", color: COLORS.pv, width: 1.8, pts: col(2), unit },
        { name: "Verwachting", color: COLORS.pv, width: 1.8, dash: "6 4", pts: fut("pv"), unit },
      ];
      const midnight = new Date(); midnight.setHours(24, 0, 0, 0);
      const m = midnight.getTime() / 1000;
      const kwh = (a, b) => fut("pv").filter((q) => q[0] >= a && q[0] < b).reduce((s, q) => s + q[1] * 0.25, 0);
      sum = [["Rest van vandaag", fmt(kwh(now, m), 1, " kWh")], ["Morgen (deels)", fmt(kwh(m, m + 86400), 1, " kWh")]];
      const peak = fut("pv").reduce((a, q) => (!a || q[1] > a[1] ? q : a), null);
      if (peak && peak[1] > 0.05) sum.push(["Piek", `${fmt(peak[1], 2, " kW")} om ${dayhhmm(peak[0])}`]);
    } else {
      unit = "€/kWh"; dec = 3;
      series = [
        { name: "Afgelopen", color: COLORS.price, width: 1.6, step: true, pts: col(3), unit },
        { name: "Verwachting", color: COLORS.price, width: 1.6, step: true, dash: "6 4", pts: fut("price"), unit },
      ];
      const fp = fut("price");
      if (fp.length) {
        const lo = fp.reduce((a, q) => (q[1] < a[1] ? q : a)), hi = fp.reduce((a, q) => (q[1] > a[1] ? q : a));
        sum = lo[1] === hi[1] ? [["Prijs", `€ ${fmt(lo[1], 3)} (vast, geen verwachting)`]]
          : [["Goedkoopst", `€ ${fmt(lo[1], 3)} om ${dayhhmm(lo[0])}`], ["Duurst", `€ ${fmt(hi[1], 3)} om ${dayhhmm(hi[0])}`]];
      }
    }
    series = series.filter((s) => s.pts.length);
    const all = series.flatMap((s) => s.pts.map((q) => q[0]));
    const c = { series, t0: all.length ? Math.min(...all) : now - 3600, t1: all.length ? Math.max(...all) : now, height: 200, ticks: 4 };
    c.bounds = { min: c.t0, max: c.t1 };
    c.bar = true;
    const zv = this._fcView["fc-" + k];
    if (zv) { c.t0 = zv.t0; c.t1 = zv.t1; }
    this._fcCharts["fc-" + k] = c;
    return `<div class="card fc-card"><div class="fc-head"><h3>${title}</h3><span>${zv ? `<button class="link" data-act="fc-reset" data-k="${k}">zoom terug</button>` : ""}<button class="link" data-act="fc" data-k="${k}">sluiten ✕</button></span></div>
      <div class="fc-sum">${sum.map(([a, b]) => `<span>${a}: <b>${b}</b></span>`).join("")}</div>
      <div class="chart" data-chart="fc-${k}"></div>${this._legend(c)}</div>`;
  }

  _overview(d) {
    const rooms = d.rooms.filter((r) => this._showHidden || !r.hidden);
    const floors = this._byFloor(rooms);
    const hiddenCount = d.rooms.filter((r) => r.hidden).length;
    let html = this._controlCard(d) + this._introCard(d) + this._tiles(d);
    if (!rooms.length) {
      html += `<div class="card empty"><b>Nog geen kamers met een airco of CV</b><div class="muted">Koppel een klimaat-entiteit via Instellingen → Apparaten & diensten → Klimaat MPC → Configureren → Kamer koppelen.</div></div>`;
    }
    // floors flow next to each other on wide screens (each takes room for its own cards)
    html += `<div class="floors">${floors.map((f) => `<section class="floor-sec" style="--n:${f.rooms.length}">
      ${f.name ? `<h2 class="floor">${esc(f.name)}</h2>` : ""}
      <div class="grid">${f.rooms.map((r) => this._roomCard(r, d)).join("")}</div></section>`).join("")}</div>`;
    if (hiddenCount) {
      html += `<div class="center"><button class="ghost" data-act="show-hidden">${this._showHidden ? "Verberg" : "Toon"} ${hiddenCount} verborgen kamer(s)</button>
        <div class="muted small">Kamers zonder airco/CV zijn standaard verborgen. Aanpassen kan bij Instellingen.</div></div>`;
    }
    return html;
  }

  _roomState(r, d) {
    if (r.T == null) return ["unknown", "Geen temperatuur"];
    const act = r.airco?.action;
    const diff = r.target != null ? r.T - r.target : 0;
    if (r.cv && r.cv.on) return ["heat", "CV verwarmt"];
    if (diff < -0.4) return ["heat", act === "heating" ? `Opwarmen naar ${fmt(r.target, 1, "°")}` : `Onder doel (${fmt(r.target, 1, "°")})`];
    if (diff > 0.8) return ["cool", act === "cooling" ? `Afkoelen naar ${fmt(r.target, 1, "°")}` : `Boven doel (${fmt(r.target, 1, "°")})`];
    return ["ok", "Op temperatuur"];
  }

  _roomCard(r, d) {
    if (!r.controllable) {
      return `<div class="card room mon ${r.hidden ? "dim" : ""}">
        <div class="rt"><span class="name">${esc(r.name)}</span><span class="badge">alleen uitlezen</span></div>
        <div class="big hit" data-act="analyse" data-room="${r.area_id}" role="button" tabindex="0" title="Bekijk het verloop">${fmt(r.T, 1, "°")}<span class="hum">${r.H != null ? "💧" + fmt(r.H, 0, "%") : ""}</span></div>
        <div class="muted small">Geen airco of CV gekoppeld.</div>
        <div class="rt foot"><span></span><button class="link" data-act="analyse" data-room="${r.area_id}">analyse →</button></div></div>`;
    }
    const s = r.settings;
    const a = r.airco;
    const lk = r.locked || {};
    const gs = d.settings;
    let badge = ["ok", "MPC regelt"];
    if (gs.vacation) badge = ["info", "Vakantie"];
    if (!gs.active_control) badge = ["muted", "Observeert"];
    if (s.control === false) badge = ["muted", "Niet meeregelen"];
    if (r.manual_until) badge = ["warn", `Handmatig tot ${hhmm(r.manual_until)}`];
    if (r.fan_until && !r.override && !r.manual_until) badge = ["warn", `Ventilator tot ${hhmm(r.fan_until)}`];
    if (r.override) badge = ["warn", `Override tot ${hhmm(r.override.until)}`];
    let ovr = "";
    if (!r.steady && r.steady_wait && !r.override && !r.manual_until && !r.fan_until) {
      ovr = `<div class="ovr steady"><span>🌀 Constant draaien – ${esc(r.steady_wait)}</span></div>`;
    }
    if (r.locked?.float && !r.override && !r.manual_until && !r.fan_until) {
      ovr = `<div class="ovr steady"><span>🍃 Airco uit: het huis blijft vanzelf op temperatuur (buiten + zon). Hij gaat weer aan als de kamer bij de grens komt.</span></div>`;
    }
    if (r.steady && !r.override && !r.manual_until && !r.fan_until) {
      ovr = `<div class="ovr steady"><span>🌀 Constant draaien: airco ${r.steady.mode === "cool" ? "koelen" : "verwarmen"} ${fmt(r.steady.sp, 1, "°")}, ventilator ${esc(r.steady.fan || "")}${r.steady_learned ? ` · ${r.steady_learned} weersituaties geleerd` : ""}</span><button class="ovr-btn" data-act="steady-off" data-room="${r.area_id}" title="Constant draaien uitzetten: terug naar normaal, ventilator auto">Uit</button></div>`;
    }
    if (r.override || r.manual_until || r.fan_until) {
      const o = r.override;
      const what = o ? `Override ${fmt(o.target, 1, "°")}${o.high != null ? "–" + fmt(o.high, 1, "°") : ""} tot ${hhmm(o.until)}`
        : r.manual_until ? `Airco handmatig bediend: MPC pauzeert tot ${hhmm(r.manual_until)}`
        : `Ventilator handmatig tot ${hhmm(r.fan_until)}`;
      ovr = `<div class="ovr"><span>✋ ${esc(what)}</span><button class="ovr-btn" data-act="cancel-override" data-room="${r.area_id}" title="Terug naar het schema; ventilator weer op automatisch">Stoppen</button></div>`;
    }
    const [st, stText] = this._roomState(r, d);
    // temperature bar
    const vals = [s.night_temp, s.day_temp, r.T, r.target].filter((v) => v != null).map(Number);
    const lo = Math.floor(Math.min(...vals) - 1), hi = Math.ceil(Math.max(...vals) + 1);
    const pos = (v) => Math.max(0, Math.min(100, ((v - lo) / (hi - lo)) * 100));
    const bar = r.T == null ? "" : `<div class="tbar" title="Huidige temperatuur (bolletje) t.o.v. het doel (streepje)">
      <div class="track"><div class="fill ${st}" style="width:${pos(r.T)}%"></div>
        ${r.target != null ? `<div class="tgt" style="left:${pos(r.target)}%"></div>` : ""}
        <div class="cur ${st}" style="left:${pos(r.T)}%"></div></div>
      <div class="scale"><span>${lo}°</span><span>${hi}°</span></div></div>`;
    const tags = [];
    if (r.window) tags.push(`<span class="tag">🪟 raam open</span>`);
    if (r.cv && (r.cv.on || r.cv.commanded)) tags.push(`<span class="tag cv">🔥 CV ${r.cv.on ? "brandt" : "aan"}</span>`);
    if (!r.planning_ok) tags.push(`<span class="tag warn">${esc(r.plan_reason || "nog geen plan")}</span>`);
    const step = (key, label, tip) => `<div class="stepper" title="${esc(tip)}"><span class="lbl">${label}</span>
      <button data-act="step" data-room="${r.area_id}" data-key="${key}" data-delta="-0.5" aria-label="lager">−</button>
      <span class="val">${fmt(s[key], 1, "°")}</span>
      <button data-act="step" data-room="${r.area_id}" data-key="${key}" data-delta="0.5" aria-label="hoger">+</button></div>`;
    const conf = Math.round((r.confidence || 0) * 100);
    const aircoTxt = a ? `${esc(AIRCO_MODE[a.mode] || a.mode || "?")} ${fmt(a.sp, 1, "°")}` : "–";
    const nxt = r.next;
    const go = `data-act="analyse" data-room="${r.area_id}" role="button" tabindex="0"`;
    return `<div class="card room st-${st} ${r.hidden ? "dim" : ""}">
      <div class="rt"><span class="name">${esc(r.name)}</span><span class="badge ${badge[0]}">${esc(badge[1])}</span></div>
      <div class="hit temp-row" ${go} title="Bekijk het verloop en het plan van ${esc(r.name)}">
        <div class="big">${fmt(r.T, 1, "°")}${r.H != null ? `<span class="hum">💧${fmt(r.H, 0, "%")}</span>` : ""}</div>
        <div class="state ${st}">${esc(stText)}${a?.action ? `<small>airco ${esc(ACT_LABEL[a.action] || a.action)}</small>` : ""}</div>
      </div>
      ${bar}
      ${ovr}
      <div class="stats">
        <div class="hit" ${go} title="${s.room_mode === "auto" && r.high != null ? "Verwarmt tot de ondergrens, koelt pas boven de bovengrens" : "Doeltemperatuur volgens het schema"}"><span>Doel nu</span><b>${fmt(r.target, 1, "°")}${s.room_mode === "auto" && r.high != null ? `–${fmt(r.high, 1, "°")}` : ""}</b></div>
        <div class="hit" ${go} title="Voorspelling van het model — tik voor de grafiek"><span>Over 1 uur</span><b>${fmt(r.pred_1h, 1, "°")}</b></div>
        ${a ? `<div class="hit" ${go} title="Huidige stand van de airco. MPC ${lk.sp != null ? "adviseert " + fmt(lk.sp, 1, "°") : "heeft nog geen advies"}"><span>Airco staat op</span><b>${aircoTxt}</b></div>` : `<div class="hit" ${go}><span>CV</span><b>${r.cv?.on ? "aan" : "uit"}</b></div>`}
      </div>
      ${nxt ? `<div class="next hit" ${go} title="Het plan in de grafiek bekijken"><span class="nt">${hhmm(nxt.ts)}</span><div><b>Volgende stap:</b> ${esc(nxt.reason)}<small>${nxt.sp != null ? `kamer → ${fmt(nxt.teff, 1, "°")} · airco op ${fmt(nxt.sp, 1, "°")}` : "airco uit"}</small></div><span class="chev-r">›</span></div>` : ""}
      ${tags.length ? `<div class="tags">${tags.join("")}</div>` : ""}
      <div class="controls">
        <div class="seg small" role="group" title="Wat mag deze kamer: automatisch verwarmen én koelen, alleen verwarmen, alleen koelen of uit">
          ${MODE_SHORT.map(([k, l, ic]) => `<button class="${s.room_mode === k ? "sel" : ""}" data-act="room-mode" data-room="${r.area_id}" data-v="${k}">${ic} ${l}</button>`).join("")}
        </div>
        <div class="steppers">${s.room_mode === "cool"
          ? step("day_temp", "Koelen tot", `Koelgrens in de comfortperiode (${s.weekday_start}–${s.weekday_end})`) + step("cool_max", "Anders max", "Buiten de comfortperiode, afwezig of op vakantie mag het warm worden tot hier")
          : step("day_temp", "Dag", "Gewenste temperatuur overdag (volgens schema)") + (s.room_mode === "auto" && r.airco ? step("day_cool", "Koelen boven", "Overdag: wordt het warmer dan dit (bezoek, zon), dan gaat de airco koelen") : "") + step("night_temp", "Nacht/weg", "Temperatuur 's nachts en als niemand thuis is")}</div>
      </div>
      <div class="rt foot">
        <div class="learn hit" ${go} title="Tik voor wat er geleerd is. Hoe zeker het model is over deze kamer. Groeit vanzelf als de airco een tijdje uit/stand-by staat (bijv. 's nachts).">
          <span class="muted small">Leervoortgang ${conf}%</span><div class="lbar"><div style="width:${conf}%"></div></div></div>
        <button class="link" data-act="analyse" data-room="${r.area_id}">analyse →</button></div>
    </div>`;
  }

  // ------------------------------------------------------------------ analysis
  _analysis(d) {
    const rooms = d.rooms.filter((r) => !r.hidden || r.area_id === this._room);
    const opt = (r) => `<option value="${r.area_id}" ${r.area_id === this._room ? "selected" : ""}>${esc(r.name)}</option>`;
    const sel = `<select class="room-sel" data-act="room-select">${this._byFloor(rooms).map((f) => f.name
      ? `<optgroup label="${esc(f.name)}">${f.rooms.map(opt).join("")}</optgroup>`
      : f.rooms.map(opt).join("")).join("")}</select>`;
    const hrs = `<div class="seg small">${[24, 48, 168].map((h) => `<button class="${this._hours === h ? "sel" : ""}" data-act="hours" data-h="${h}">${h === 168 ? "7 dagen" : h + " uur"}</button>`).join("")}</div>`;
    const det = this._detail && this._detail.area_id === this._room ? this._detail : null;
    const room = this._roomById(this._room);
    let html = `<div class="card toolbar-card">${sel}${hrs}</div>`;
    if (!det) return html + `<div class="card loading"><div class="spinner"></div>Gegevens laden…</div>`;
    this._charts = this._buildCharts(det, room);
    const w = this._charts.win;
    const first = det.history && det.history.length ? det.history[0][0] : null;
    const canBack = !this._view && this._offset + this._hours < 168 && first != null && first < w.start - 1800;
    const fmtD = (t) => new Date(t * 1000).toLocaleString("nl-NL", { weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
    const label = this._view ? `Ingezoomd: ${fmtD(this._view.t0)} – ${fmtD(this._view.t1)}`
      : this._offset ? `${fmtD(w.start)} – ${fmtD(w.end)}`
      : `Afgelopen ${this._hours === 168 ? "7 dagen" : this._hours + " uur"} + komende 30 uur`;
    html += `<div class="card navbar">
      <button class="navb" data-act="nav" data-dir="1" ${canBack ? "" : "disabled"}>◀ Eerder</button>
      <div class="navlbl"><b>${label}</b>
        <small>${first == null ? "Nog geen geschiedenis opgeslagen." : `Geschiedenis vanaf ${fmtD(first)} (max. 7 dagen) · computer: sleep over een stuk = inzoomen, muis erboven = waarden, dubbelklik = terug · telefoon: knijpen = zoomen, tik = waarden (blijven staan), dubbeltik = terug`}</small></div>
      ${this._view ? `<button class="navb" data-act="nav" data-dir="zl">◀</button><button class="navb" data-act="nav" data-dir="zr">▶</button><button class="navb" data-act="nav" data-dir="now">Zoom terug</button>`
        : this._offset ? `<button class="navb" data-act="nav" data-dir="-1">Later ▶</button><button class="navb" data-act="nav" data-dir="now">Nu</button>` : `<button class="navb" disabled>Later ▶</button>`}
    </div>`;
    const p = det.plan;
    if (p) {
      const save = p.naive.energy - p.cost.energy;
      html += `<div class="kpis">
        <div class="kpi"><span>Verwacht verbruik</span><b>${fmt(p.cost.kwh, 1)} kWh</b><small>komende 30 uur</small></div>
        <div class="kpi"><span>Eigen zonnestroom</span><b>${fmt(p.cost.self_kwh, 1)} kWh</b><small>${fmt(p.cost.gas_m3, 2)} m³ gas</small></div>
        <div class="kpi"><span>Kosten</span><b>€ ${fmt(p.cost.energy + p.cost.gas, 2)}</b><small>${save >= 0.005 ? `€ ${fmt(save, 2)} goedkoper dan schema` : "≈ schema letterlijk volgen"}</small></div>
        <div class="kpi"><span>Airco-wijzigingen</span><b>${p.cost.changes}</b><small>comfort ${p.cost.comfort < 0.5 ? "goed" : p.cost.comfort < 3 ? "redelijk" : "krap"} (schema: ${p.naive.comfort < 0.5 ? "goed" : p.naive.comfort < 3 ? "redelijk" : "krap"})</small></div>
      </div>`;
    }
    html += `<div class="card"><h3>Temperatuur & voorspelling</h3>
      <p class="explain">${this._offset ? "Je kijkt terug: dit is wat er gemeten is (kamer, doel en airco-instelling)." : "Links van de stippellijn “nu” zie je wat er gebeurd is, rechts wat het model verwacht. Het groene vlak is waar de temperatuur hoort te liggen. Oranje stippel = verwachting met het plan van MPC, paars = als je niets verandert."}</p>
      <div class="chart" data-chart="temp"></div>${this._legend(this._charts.temp)}
      <div class="subchart"><span class="sublbl">Buiten °C</span><div class="chart thin" data-chart="out"></div></div></div>`;
    html += `<div class="card"><h3>Zon, verbruik & prijs</h3>
      <p class="explain">MPC probeert te verwarmen/koelen als de zon schijnt of stroom goedkoop is. Stippellijnen zijn verwachtingen.</p>
      <div class="chart" data-chart="energy"></div>${this._legend(this._charts.energy)}</div>`;
    if (this._charts.hum) html += `<div class="card"><h3>Luchtvochtigheid</h3><div class="chart" data-chart="hum"></div></div>`;
    if (p) {
      const now = Date.now() / 1000;
      const evs = p.events.filter((e) => e.ts > now - 60).slice(0, 12);
      html += `<div class="card"><h3>Plan voor de komende 30 uur</h3>
        <p class="explain">Alleen op deze momenten wordt de airco aangepast${d.settings.active_control ? "" : " (nu in observeermodus: alleen advies)"}.</p>
        <div class="timeline">${evs.length ? evs.map((e) => `<div class="ev">
          <div class="evt">${dayhhmm(e.ts)}</div><div class="dot"></div>
          <div class="evb"><b>${e.sp != null ? `Kamer → ${fmt(e.teff, 1, "°")}` : "Airco uit"}</b>
            <span class="tag">${esc(e.reason)}</span>${e.cv ? `<span class="tag cv">CV ${e.cv === 2 ? "primair" : "stand-by"}</span>` : ""}
            <small>${e.sp != null ? `airco ${esc(MODE_LABEL[e.mode] || e.mode)} op ${fmt(Math.round(e.sp * 2) / 2, 1, "°")}` : ""}</small></div></div>`).join("") : `<div class="muted">Geen wijzigingen gepland.</div>`}</div></div>`;
    }
    html += `<div class="card"><h3>Wat het model heeft geleerd</h3><div class="findings">${det.findings.map((f) => {
      const ic = (FINDING_ICON.find(([k]) => f.title.includes(k)) || [0, "💡"])[1];
      return `<div class="finding"><div class="fi">${ic}</div><div><b>${esc(f.title)}</b><div>${esc(f.text)}</div></div></div>`;
    }).join("")}</div></div>`;
    html += `<div class="card"><h3>Logboek</h3>
      <p class="explain">${d.settings.active_control ? "✔ = uitgevoerd." : "Observeermodus: “Zou instellen” laat zien wat MPC gedaan zou hebben."}</p>
      <div class="log">${det.log.length ? det.log.map((l) => `<div class="logline ${esc(l.kind)}"><span class="ld"></span><span class="lt">${dayhhmm(l.ts)}</span><span>${l.applied ? "✔ " : ""}${esc(l.text)}</span></div>`).join("") : `<div class="muted">Nog niets.</div>`}</div></div>`;
    html += `<details class="card" data-id="params-${this._room}"><summary data-act="details" data-id="params-${this._room}">Geleerde parameters (technisch)</summary><pre>${esc(JSON.stringify(det.params, (k, v) => (typeof v === "number" ? Math.round(v * 1000) / 1000 : v), 1))}</pre></details>`;
    return html;
  }

  _buildCharts(det, room) {
    const h = det.history || [];
    const p = det.plan;
    const col = (i) => h.filter((r) => r[i] !== null && r[i] !== undefined).map((r) => [r[0], r[i]]);
    const temp = [];
    if (p) {
      temp.push({ name: "Comfortband", band: true, color: COLORS.band,
        lo: p.t.map((t, i) => [t, p.lo[i]]).filter((x) => x[1] != null), hi: p.t.map((t, i) => [t, p.hi[i]]).filter((x) => x[1] != null) });
    }
    temp.push({ name: "Kamer", color: COLORS.T, width: 2.4, pts: col(1), unit: "°C" });
    temp.push({ name: "Doel", color: COLORS.target, width: 1.6, step: true, pts: col(5), unit: "°C" });
    temp.push({ name: "Airco-instelling", color: COLORS.sp, width: 1.4, step: true, pts: col(4), unit: "°C" });
    const out = [{ name: "Buiten", color: COLORS.out, width: 1.4, pts: col(3), unit: "°C" }];
    if (p) out.push({ name: "Buiten (verwachting)", color: COLORS.out, width: 1.4, dash: "5 4", pts: p.t.map((t, i) => [t, p.tout[i]]), unit: "°C" });
    if (p) {
      temp.push({ name: "Verwachting met plan", color: COLORS.pred, width: 2, dash: "6 4", pts: p.t.map((t, i) => [t, p.T[i]]), unit: "°C" });
      temp.push({ name: "Verwachting zonder ingrijpen", color: COLORS.base, width: 1.4, dash: "2 4", pts: p.t.map((t, i) => [t, p.baseline[i]]), unit: "°C" });
      temp.push({ name: "Gepland kamerdoel", color: COLORS.teff, width: 1.4, dash: "4 3", step: true, pts: p.t.map((t, i) => [t, p.teff[i]]).filter((x) => x[1] != null), unit: "°C" });
    }
    const energy = [
      { name: "Zon (gemeten)", color: COLORS.pv, width: 1.8, pts: col(9), unit: "kW" },
      { name: "Airco (gemeten)", color: COLORS.elec, width: 1.4, pts: col(11), unit: "kW" },
      { name: "Stroomprijs", color: COLORS.price, width: 1.4, step: true, pts: col(10).concat(p ? p.t.map((t, i) => [t, p.price[i]]) : []), unit: "€/kWh", axis: "right" },
    ];
    if (p) {
      energy.push({ name: "Zon (verwachting)", color: COLORS.pv, width: 1.8, dash: "6 4", pts: p.t.map((t, i) => [t, p.pv[i]]), unit: "kW" });
      energy.push({ name: "Airco (gepland)", color: COLORS.elec, width: 1.6, dash: "6 4", pts: p.t.map((t, i) => [t, p.elec[i]]), unit: "kW" });
      if (p.cv.some((v) => v > 0)) energy.push({ name: "CV (gepland, °C/u)", color: COLORS.cv, width: 1.4, dash: "3 3", pts: p.t.map((t, i) => [t, p.cv[i]]), unit: "°C/u" });
    }
    const hum = col(2).length ? [{ name: "Vochtigheid", color: COLORS.hum, width: 1.8, pts: col(2), unit: "%" }] : null;
    // visible window: the chosen period ending "now - offset" (live: plus the forecast), or the zoomed view.
    // All data stays in the series; drawChart clips to the plot, so dragging reveals more.
    const now = Date.now() / 1000;
    const end = now - this._offset * 3600;
    let t0 = end - this._hours * 3600;
    let t1 = this._offset === 0 && p ? Math.max(end, p.t[p.t.length - 1]) : end;
    if (this._view) ({ t0, t1 } = this._view);
    const bounds = { min: Math.min(h.length ? h[0][0] : now - 3600, now - 3600), max: p ? p.t[p.t.length - 1] : now };
    const keep = (series) => series.filter((s) => (s.band ? s.lo.length : s.pts.length));
    return {
      win: { start: t0, end },
      bounds,
      temp: { series: keep(temp), t0, t1, bounds, bar: true },
      out: { series: keep(out), t0, t1, bounds, height: 110, ticks: 3 },
      energy: { series: keep(energy), t0, t1, bounds },
      hum: hum ? { series: hum, t0, t1, bounds } : null,
    };
  }

  _legend(c) {
    const vis = c.series.filter((s) => (s.band ? s.lo : s.pts).some((q) => q[0] >= c.t0 && q[0] <= c.t1));
    return `<div class="legend">${vis.map((s) => `<span><i style="background:${s.band ? s.color : "transparent"};border-top:2px ${s.dash ? "dashed" : "solid"} ${s.band ? "transparent" : s.color}"></i>${esc(s.name)}${s.axis === "right" ? " (rechter as)" : ""}</span>`).join("")}</div>`;
  }

  // Every chart works like the energy dashboard's power profile. Mouse: drag a stretch = zoom in,
  // hover = values, double click = zoom out. Touch: pinch = zoom, one finger = pan, tap = values
  // (they stay until you tap somewhere else), double tap = zoom out. Scrollbar under the chart:
  // drag the window to pan, the handles to zoom, ↺ = zoom out.
  _bindCharts() {
    this.shadowRoot.querySelectorAll("[data-chart]").forEach((el) => {
      const key = el.dataset.chart;
      const fc = key.startsWith("fc-");
      const c = fc ? this._fcCharts?.[key] : this._charts[key];
      if (!c) return;
      c.onDrag = (n) => { this._drag = Math.max(0, this._drag + n); };
      if (fc) {
        c.pin = this._fcPin[key] ?? null;
        c.onView = (a, b, final) => {
          const v = clampView(a, b, c.bounds);
          this._fcView[key] = v;
          c.t0 = v.t0; c.t1 = v.t1;
          drawChart(el, c);
          if (final) this._renderSoon();
        };
        c.onReset = () => { delete this._fcView[key]; this._render(); };
        c.onPin = (t) => { this._fcPin[key] = t; c.pin = t; drawChart(el, c); };
      } else {
        c.pin = this._pin;
        c.onView = (a, b, final) => this._setView(a, b, final);
        c.onReset = () => { this._view = null; this._render(); };
        c.onPin = (t) => this._pinAll(t);
      }
      drawChart(el, c);
    });
    if (!this._outsideTap) {
      // a tap outside the charts hides pinned values
      this._outsideTap = true;
      this.shadowRoot.addEventListener("pointerdown", (ev) => {
        if (ev.composedPath().some((n) => n.classList && n.classList.contains("chart"))) return;
        if (this._pin == null && !Object.values(this._fcPin).some((v) => v != null)) return;
        this._fcPin = {};
        this._pinAll(null);
      });
    }
  }

  // one moment for all analysis charts: compare temperature, airco and price at a glance
  _pinAll(t) {
    this._pin = t;
    this.shadowRoot.querySelectorAll("[data-chart]").forEach((el) => {
      const key = el.dataset.chart;
      const c = key.startsWith("fc-") ? this._fcCharts?.[key] : this._charts[key];
      if (!c) return;
      c.pin = key.startsWith("fc-") ? (this._fcPin[key] ?? null) : t;
      drawChart(el, c);
    });
  }

  _renderSoon() {
    clearTimeout(this._viewTimer);
    this._viewTimer = setTimeout(() => { if (!this._drag) this._render(); }, 350);
  }

  // shared zoom of all analysis charts (clamped to the stored history .. end of the forecast);
  // while dragging/pinching only the charts are redrawn, the page once it is done
  _setView(t0, t1, final = true) {
    this._view = clampView(t0, t1, this._charts.bounds);
    this.shadowRoot.querySelectorAll("[data-chart]").forEach((el) => {
      const c = this._charts[el.dataset.chart];
      if (c && !el.dataset.chart.startsWith("fc-")) { c.t0 = this._view.t0; c.t1 = this._view.t1; drawChart(el, c); }
    });
    if (final) this._renderSoon();
  }

  // ------------------------------------------------------------------ settings
  _settings(d) {
    const s = d.settings;
    const C = "°C";
    // inputs: every setting is saved immediately on change
    const num = (scope, key, val, opts = {}, room = "") => {
      const sc = opts.scale || 1;
      const shown = val == null || val === "" ? "" : Math.round(Number(val) * sc * 1000) / 1000;
      return `<span class="numw"><input type="number" data-scope="${scope}" data-key="${key}" ${room ? `data-room="${room}"` : ""} ${sc !== 1 ? `data-scale="${sc}"` : ""} value="${shown}" step="${opts.step || 0.5}" ${opts.min != null ? `min="${opts.min}"` : ""} ${opts.max != null ? `max="${opts.max}"` : ""}><em>${opts.unit || ""}</em></span>`;
    };
    const chk = (scope, key, val, room = "") => `<label class="sw-in"><input type="checkbox" data-scope="${scope}" data-key="${key}" ${room ? `data-room="${room}"` : ""} ${val ? "checked" : ""}><span class="sw"><span></span></span></label>`;
    const selx = (key, val, labels, room) => `<select data-scope="room" data-key="${key}" data-room="${room}">${Object.entries(labels).map(([k, l]) => `<option value="${k}" ${val === k ? "selected" : ""}>${l}</option>`).join("")}</select>`;
    const tim = (key, val, room) => `<input type="time" data-scope="room" data-key="${key}" data-room="${room}" value="${esc(val)}">`;
    const span = (a, b) => `<span class="range">${a}<i>–</i>${b}</span>`;
    // row: label + ⓘ (tap = small explanation window), optional live note below the label
    let n = 0;
    const row = (label, input, tip = "", o = {}) => {
      const id = `tip${n++}`;
      const open = tip && this._tip === id;
      return `<div class="srow${o.sub ? " sub" : ""}"><span class="slab"><span class="sl">${label}${tip ? `<button class="info${open ? " on" : ""}" data-act="tip" data-tip="${id}" aria-label="Uitleg" aria-expanded="${open}">i</button>` : ""}</span>${o.note ? `<small>${o.note}</small>` : ""}${open ? `<span class="tippop" role="note">${tip}</span>` : ""}</span><span class="sctl">${input}</span></div>`;
    };
    const sect = (icon, title, intro, rows) => `<div class="card"><h3>${icon} ${title}</h3>${intro ? `<p class="explain">${intro}</p>` : ""}${rows}</div>`;
    const grp = (title) => `<h4>${title}</h4>`;
    const kw = (v) => `${Math.round(v * 1000)} W`;
    const b = d.base_load;
    const baseNote = !b || b.source === "instelling"
      ? (b && b.standby_hours ? `Leren bezig: ${b.standby_hours} van 24 uur` : "")
      : `Nu gebruikt: ${kw(b.now_kw)} (${b.source === "geleerd" ? "geleerd gemiddelde" : "geleerd rustverbruik"}) · geleerd ${b.learned_hours}/24 uur${b.standby_min_kw != null ? ` · laagste ${kw(b.standby_min_kw)}` : ""}`;

    let html = `<p class="explain pad">Wijzigingen worden direct opgeslagen. Tik op <span class="info demo">i</span> voor uitleg bij een instelling.</p><div class="sgrid">`;
    html += sect("⚡", "Regelen", "", `
      ${row("Actief regelen", chk("global", "active_control", s.active_control), "Aan: MPC stuurt de airco's en CV echt aan.<br>Uit: alleen observeren. Er wordt niets aangestuurd; in het logboek staat wat MPC zou doen (“Zou instellen: …”).")}
      ${row("Handmatige wijziging geldt", num("global", "override_minutes", s.override_minutes, { step: 15, min: 15, unit: "min" }), "Stel je een temperatuur in via HomeKit, of bedien je de airco zelf met de afstandsbediening, dan krijgt dat zo lang voorrang. Daarna gaat MPC weer verder met het schema.")}`);
    html += sect("✈", "Vakantie", "", `
      ${row("Vakantie", chk("global", "vacation", s.vacation), "Alle kamers houden alleen een minimum (en eventueel maximum) aan in plaats van het schema.")}
      ${row("Thuiskomst", `<input type="datetime-local" data-scope="global" data-key="vacation_until" value="${esc(s.vacation_until || "")}">`, "Wanneer jullie terug zijn. MPC zorgt dat het huis dan weer op temperatuur is (warmt of koelt alleen voor als het weer dat nodig maakt) en zet vakantie daarna vanzelf uit.<br>Leeg = vakantie blijft aan tot je hem zelf uitzet.")}
      ${row("Minimumtemperatuur", num("global", "vacation_temp", s.vacation_temp, { unit: C }), "Tijdens vakantie wordt pas verwarmd als een kamer onder deze temperatuur zakt.")}
      ${row("Koelen tijdens vakantie", chk("global", "vacation_cool", s.vacation_cool), "Uit: tijdens vakantie wordt er helemaal niet gekoeld, ook niet als het warm wordt.<br>Aan: koelen boven de maximumtemperatuur.")}
      ${s.vacation_cool ? row("Maximumtemperatuur", num("global", "vacation_cool_max", s.vacation_cool_max, { unit: C }), "Tijdens vakantie wordt pas gekoeld als een kamer warmer wordt dan dit.", { sub: true }) : ""}`);
    html += sect("☀️", "Zonnestroom als buffer", "", `
      ${row("Zonnebuffer", chk("global", "solar_boost", s.solar_boost), "Bij zonne-overschot mag MPC een kamer iets extra verwarmen of koelen, zodat je later minder stroom hoeft te kopen. Ook als jullie overdag weg zijn: dan wordt het huis met eigen zonnestroom alvast richting de dagtemperatuur gebracht. Alleen als dat goedkoper is dan terugleveren.")}
      ${row("Maximaal boven/onder het doel", num("global", "max_boost", s.max_boost, { step: 0.5, min: 0.5, max: 2, unit: C }), "Zo veel warmer (of bij koelen kouder) dan het doel mag de zonnebuffer een kamer maken.<br>Bij afwezigheid: 1 °C = tot de dagtemperatuur, meer = iets erboven.")}
      ${row("Thuiskomst voorspellen", chk("global", "expect_return", s.expect_return), "Leert uit de aanwezigheidssensor hoe laat jullie per weekdag meestal thuiskomen. De zonnebuffer gebruikt dit om het huis vóór thuiskomst op te warmen met eigen zonnestroom. Er wordt nooit met gekochte stroom voorverwarmd voor een verwachte thuiskomst.", { note: d.arrivals_learned ? `${d.arrivals_learned} thuiskomsten geleerd` : "Nog geen thuiskomsten geleerd" })}`);
    html += sect("€", "Prijzen en verbruik", "", `
      ${grp("Stroom")}
      ${row("Stroomprijs", num("global", "fixed_price", s.fixed_price, { step: 0.01, unit: "€/kWh" }), "Vaste prijs per kWh, inclusief belastingen. Wordt alleen gebruikt als er geen prijssensor (dynamisch contract) is gekoppeld.")}
      ${row("Teruglevering, nu", num("global", "feed_in_price", s.feed_in_price, { step: 0.001, unit: "€/kWh" }), "Wat een teruggeleverde kWh nu netto oplevert. Met saldering is dat gewoon de stroomprijs. Hiermee bepaalt MPC of zonnestroom zelf gebruiken loont.")}
      ${row("Teruglevering, wijzigt op", `<input type="date" data-scope="global" data-key="feed_in_next_date" value="${esc(s.feed_in_next_date || "")}">`, "Datum waarop de waarde van teruglevering verandert, bijvoorbeeld het einde van de salderingsregeling op 1-1-2027. Vanaf dan geldt de waarde hieronder vanzelf.")}
      ${row("Teruglevering, vanaf die datum", num("global", "feed_in_price_next", s.feed_in_price_next, { step: 0.001, unit: "€/kWh" }), "Terugleververgoeding min eventuele terugleverkosten van je energieleverancier.")}
      ${row("Basisverbruik huis", num("global", "base_load_kw", s.base_load_kw, { step: 0.05, unit: "kW" }), "Wat het huis zonder airco gemiddeld verbruikt. Nodig om te bepalen hoeveel zonnestroom er over is. MPC leert dit per uur van de dag uit de netsensor; deze waarde geldt alleen voor uren waarvoor nog niets geleerd is.", { note: baseNote })}
      ${grp("Gas")}
      ${row("Gasprijs", num("global", "gas_price", s.gas_price, { step: 0.01, unit: "€/m³" }), "Prijs per m³ inclusief belastingen. Gebruikt om de CV met de airco te vergelijken.")}
      ${row("Rendement CV", num("global", "cv_efficiency", s.cv_efficiency, { step: 1, min: 50, max: 110, unit: "%" , scale: 100 }), "Welk deel van de energie in het gas als warmte in huis komt. Een moderne HR-ketel haalt ongeveer 90–95%.")}`);
    html += sect("⚖", "Comfort of kosten", "", `
      ${row("Weging comfort", num("global", "comfort_weight", s.comfort_weight, { step: 0.5, unit: "€/°C²·u" }), "Hoe zwaar een afwijking van de gewenste temperatuur telt, in euro's. Hoger = MPC houdt de temperatuur strakker vast, ook als dat meer kost. Lager = zuiniger, maar soms iets kouder.")}
      ${row("Kosten per airco-wijziging", num("global", "switch_penalty", s.switch_penalty, { step: 0.05, unit: "€" }), "Een denkbeeldig bedrag per keer dat de airco wordt bijgesteld. Hoger = minder vaak bijstellen (minder gepiep), maar iets minder nauwkeurig.")}`);
    html += `</div><h2 class="floor">Kamers</h2><p class="explain pad">Tik op een kamer om de instellingen te openen. Welke airco, CV en sensoren bij een kamer horen stel je in via Instellingen → Apparaten & diensten → Klimaat MPC → Configureren.</p>`;

    const floorOf = {};
    for (const f of this._byFloor(d.rooms)) floorOf[f.rooms[0].area_id] = f.name;
    for (const r of d.rooms) {
      const rs = r.settings;
      const id = `room-${r.area_id}`;
      const coolOnly = rs.room_mode === "cool";
      const summary = r.controllable
        ? (rs.control === false ? "niet geregeld" : coolOnly ? `koelen tot ${fmt(rs.day_temp, 1, "°")}` : `dag ${fmt(rs.day_temp, 1, "°")} · nacht ${fmt(rs.night_temp, 1, "°")}`)
        : "";
      if (floorOf[r.area_id]) html += `<h3 class="floor-sub">${esc(floorOf[r.area_id])}</h3>`;
      html += `<details class="card acc" data-id="${id}"><summary data-act="details" data-id="${id}"><span class="chev">›</span><b>${esc(r.name)}</b>
        ${r.controllable ? `<span class="badge ok">${r.airco ? "airco" : ""}${r.airco && r.cv ? " + " : ""}${r.cv ? "CV" : ""}</span>` : `<span class="badge muted">geen airco/CV</span>`}
        ${r.hidden ? `<span class="badge muted">verborgen</span>` : ""}
        ${summary ? `<span class="ssum">${summary}</span>` : ""}</summary>
        <div class="acc-body">
        ${grp("Kamer")}
        ${r.controllable ? row("Regelen", chk("room", "control", rs.control, r.area_id), "Uit: MPC stuurt deze kamer niet aan. Metingen en leren gaan wel door.") : ""}
        ${row("Verbergen in overzicht", chk("room", "hidden", r.hidden, r.area_id), "Verbergt de kamer op het tabblad Overzicht. Handig voor kamers zonder airco of CV.", { note: rs.hidden_set ? "" : "Nu automatisch: verborgen zolang er geen airco of CV gekoppeld is" })}`;
      if (r.controllable) {
        html += `${grp("Temperaturen")}
        ${coolOnly
          ? row("Koelen tot (comfortperiode)", num("room", "day_temp", rs.day_temp, { unit: C }, r.area_id), "Deze kamer staat op alleen koelen. Tijdens de comfortperiode van het schema (bijv. slaaptijd) koelt MPC tot deze temperatuur.")
          : row("Dag", num("room", "day_temp", rs.day_temp, { unit: C }, r.area_id), "Gewenste temperatuur tijdens de dagperiode van het schema (hieronder bij Schema).")
            + (r.airco ? row("Dag, koelen boven", num("room", "day_cool", rs.day_cool, { unit: C }, r.area_id), "Voor een kamer op Auto: de airco verwarmt tot de dagtemperatuur en gaat pas koelen als het warmer wordt dan dit. Daartussen doet de airco niets.") : "")
            + row("Nacht en afwezig", num("room", "night_temp", rs.night_temp, { unit: C }, r.area_id), "Buiten de dagperiode, en als niemand thuis is, wordt pas verwarmd onder deze temperatuur.")}
        ${r.airco ? row(coolOnly ? "Buiten comfortperiode, koelen boven" : "Nacht en afwezig, koelen boven", num("room", "cool_max", rs.cool_max, { unit: C }, r.area_id), coolOnly ? "Overdag, bij afwezigheid of op vakantie mag het warm worden tot deze temperatuur; daarboven wordt gekoeld." : "'s Nachts en bij afwezigheid wordt pas gekoeld als het warmer wordt dan dit.") : ""}
        ${row("Toegestane afwijking", num("room", "comfort_tol", rs.comfort_tol, { step: 0.1, unit: C }, r.area_id), coolOnly ? "Zo veel warmer dan de koelgrens vind je nog acceptabel. Binnen deze marge kiest MPC het goedkoopste moment." : "Zo veel kouder dan het doel vind je nog acceptabel. Binnen deze marge kiest MPC het goedkoopste moment.")}
        ${grp("Schema")}
        ${row(coolOnly ? "Werkdagen, comfort" : "Werkdagen, dagperiode", span(tim("weekday_start", rs.weekday_start, r.area_id), tim("weekday_end", rs.weekday_end, r.area_id)), coolOnly ? "Van – tot wanneer op maandag t/m vrijdag gekoeld wordt tot de comforttemperatuur. Mag over middernacht lopen (bijv. 22:00 – 07:00)." : "Van – tot wanneer op maandag t/m vrijdag de dagtemperatuur geldt. Daarbuiten geldt nacht/afwezig.")}
        ${row(coolOnly ? "Weekend, comfort" : "Weekend, dagperiode", span(tim("weekend_start", rs.weekend_start, r.area_id), tim("weekend_end", rs.weekend_end, r.area_id)), "Hetzelfde voor zaterdag en zondag.")}
        ${row("Vrijdagavond = weekend, zondagavond = werkdag", chk("room", "evening_weekend", rs.evening_weekend !== false, r.area_id), "De avond hoort bij de volgende dag: op vrijdagavond geldt de eindtijd van het weekend (later naar bed), op zondagavond die van de werkdagen (maandag weer werken). De ochtend volgt gewoon de dag zelf.<br>Uit: vrijdag is een gewone werkdag en zondag een gewone weekenddag.")}
        ${row("Voorverwarmen, maximaal", num("room", "preheat_max", rs.preheat_max, { step: 15, unit: "min" }, r.area_id), "Zo lang vóór het begin van de dagperiode mag MPC al beginnen, zodat het dan warm is. MPC kiest zelf het goedkoopste moment binnen deze tijd.")}`;
        if (r.airco) {
          html += `${grp("Airco · overdag (verwarmen en koelen)")}
        ${row("Uit als het huis vanzelf op temperatuur blijft", chk("room", "free_float", rs.free_float !== false, r.area_id), "MPC voorspelt hoe de kamer zich zonder airco ontwikkelt, alleen door de buitentemperatuur en de zon. Blijft de kamer de komende uren (tot max. 3 uur, of tot het eind van de dagperiode) vanzelf binnen de grenzen, dan gaat de airco uit. Nadert de kamer een grens, dan gaat hij weer aan: verwarmen bij de ondergrens, koelen bij de bovengrens. Dit telt niet mee als wijziging. Vooral in de lente en herfst, op zonnige winterdagen en milde zomeravonden.<br>Daarna minstens een uur geen nieuwe poging, zodat hij niet aan/uit blijft springen.")}
        ${row("Constant draaien", chk("room", "steady_mode", !!rs.steady_mode, r.area_id), "Zodra de kamer rond de gewenste temperatuur is, zet MPC de airco op een vaste stand met een vaste, zo laag mogelijke ventilator. Dan draait hij rustig door in plaats van steeds aan/uit te gaan (zuiniger en stiller). Werkt bij verwarmen en bij koelen. MPC onthoudt per weer welke stand goed werkte (apart voor verwarmen en koelen) en stuurt hooguit 1× per uur bij.<br>Uit: normaal regelen met ventilator automatisch.")}
        ${rs.steady_mode ? row("Ventilator", selx("steady_fan", rs.steady_fan || "low", { silent: "Stil", low: "Laag", medium: "Middel" }, r.area_id), "Ventilatorstand waarmee constant draaien begint. Is het niet genoeg, dan gaat eerst de airco-stand verder en pas daarna de ventilator een stand hoger (nooit boven middel).", { sub: true })
            + row("Hoogste stand bij verwarmen", num("room", "steady_sp", rs.steady_sp ?? 23, { unit: C }, r.area_id), "De hoogste temperatuur die MPC bij verwarmen op de airco zet, ook tijdens het opwarmen. Hoger dan de kamer, zodat de airco blijft draaien; de ventilator bepaalt hoeveel warmte erin gaat.", { sub: true })
            + row("Laagste stand bij koelen", num("room", "steady_sp_cool", rs.steady_sp_cool ?? 20, { unit: C }, r.area_id), "Het spiegelbeeld bij koelen: de laagste temperatuur die MPC bij koelen op de airco zet, ook tijdens het afkoelen. Lager dan de kamer, zodat de airco blijft koelen.", { sub: true }) : ""}
        ${grp("Airco · nacht en afwezig")}
        ${row("Gedrag", selx("setback_mode", rs.setback_mode, SETBACK_LABEL, r.area_id), "Airco blijft aan: de airco blijft op een lage stand (rond de nachttemperatuur) verwarmen, of in de zomer koelen. De kamer koelt dan niet ver af en 's ochtends opwarmen gaat sneller. Beide 'blijft aan'-keuzes werken zo.<br>MPC mag airco uitzetten: MPC zet de airco helemaal uit als dat volgens het plan goedkoper is.")}
        ${row("Ventilator", selx("night_fan", rs.night_fan || "low", { auto: "Automatisch", low: "Laag", silent: "Stil" }, r.area_id), "Ventilatorstand 's nachts en bij afwezigheid, voor rust en minder geluid. Voorverwarmen gaat altijd op automatisch. Zakt de kamer 's nachts toch onder de nachttemperatuur, dan gaat eerst de airco-stand omhoog en daarna de ventilator op automatisch.")}
        ${grp("Airco · koelen op hete dagen")}
        ${row("Koelgrens volgt buitentemperatuur", chk("room", "cool_adaptive", rs.cool_adaptive !== false, r.area_id), "Op hete dagen gaat de koelgrens omhoog: +0,5 °C per graad dat het buiten warmer is dan de buitentemperatuur hieronder, tot het maximum. Terugkoelen naar 23 °C bij 34 °C buiten is niet prettig en kost veel stroom.<br>Voorbeeld (26 / 26): 28 °C buiten → 24 °C, 30 °C → 25 °C, 34 °C → 26 °C.")}
        ${rs.cool_adaptive !== false ? row("Vanaf buitentemperatuur", num("room", "cool_adapt_start", rs.cool_adapt_start ?? 26, { unit: C }, r.area_id), "Is het buiten warmer dan dit, dan gaat de koelgrens binnen omhoog. Daaronder koelt de airco gewoon tot de normale grens.", { sub: true })
            + row("Koelgrens hooguit", num("room", "cool_adapt_max", rs.cool_adapt_max ?? 26, { unit: C }, r.area_id), "Hoger dan dit gaat de koelgrens nooit, hoe warm het buiten ook is.", { sub: true }) : ""}
        ${grp("Airco · bijsturen")}
        ${row("Wijzigingen per dag, maximaal", num("room", "max_changes", rs.max_changes, { step: 1, min: 2 }, r.area_id), "Zo vaak per dag mag MPC de airco hooguit bijstellen, inclusief de wissels van het schema. Elke wijziging geeft een piepje.")}
        ${row("Extra bijstellen bij afwijking", num("room", "emergency_hyst", rs.emergency_hyst, { step: 0.1, unit: C }, r.area_id), "Wijkt de kamer zo veel af van wat MPC verwachtte (bijv. door een open raam of veel zon), dan stelt MPC tussendoor één keer extra bij.")}
        ${row("… hooguit eens per", num("room", "emergency_interval", rs.emergency_interval, { step: 15, unit: "min" }, r.area_id), "Minimale tijd tussen twee van deze extra bijstellingen.", { sub: true })}
        ${grp("Airco · meten en leren")}
        ${row("Airco meldt eerlijk of hij verwarmt", chk("room", "action_reliable", rs.action_reliable !== false, r.area_id), "Sommige airco's (bijv. AC Freedom/AUX) melden altijd 'verwarmt', ook als de compressor stilstaat. Zet dit dan uit: MPC leert dan alleen uit de kamertemperatuur en het stroomverbruik.")}
        ${row("Geleerde COP gebruiken", chk("room", "use_cop", !!rs.use_cop, r.area_id), "COP = hoeveel warmte de airco maakt (of bij koelen: afvoert) per kWh stroom. MPC leert dit altijd, apart voor verwarmen en koelen, per ventilatorstand en buitentemperatuur. Aan: het plan rekent met die geleerde COP (voor verwarmen én koelen). Uit: een standaardformule (verwarmen ca. 3,3 bij 7 °C buiten, koelen ca. 4,2 bij 25 °C). Het geleerde rendement staat altijd bij Analyse → bevindingen.")}`;
        }
        if (r.cv) {
          const strat = rs.cv_strategy || "assist";
          html += `${grp("CV")}
        ${r.airco ? row("Wanneer de CV gebruiken", selx("cv_strategy", strat, CV_LABEL, r.area_id), "De airco is de hoofdverwarming.<br>Uit: de CV wordt nooit gebruikt.<br>Bijspringen: de CV helpt alleen als de airco het niet op tijd redt.<br>Bijspringen + primair: bovendien is de CV de hoofdverwarming bij strenge vorst.") : ""}
        ${r.airco && strat === "assist_primary" ? row("CV als hoofdverwarming onder", num("room", "cv_primary_below", rs.cv_primary_below, { unit: C }, r.area_id), "Is het buiten kouder dan dit, dan wordt de CV de hoofdverwarming.", { sub: true }) : ""}
        ${r.airco && strat !== "off" ? row("Bijspringen als de airco langer nodig heeft dan", num("room", "cv_max_eta", rs.cv_max_eta ?? 120, { step: 15, min: 30, unit: "min" }, r.area_id), "MPC schat hoe lang de kamer met alleen de airco nodig heeft om op temperatuur te komen (ontdooien meegerekend). Duurt dat langer dan dit, dan springt de CV bij. Eén ontdooicyclus is nooit een reden.", { sub: true })
            + row("… en dat al minstens", num("room", "cv_assist_delay", rs.cv_assist_delay, { step: 5, unit: "min" }, r.area_id), "Zo lang moet die situatie al aanhouden voordat de CV aangaat. De CV stopt 0,3 °C onder het doel; de airco doet de rest.", { sub: true }) : ""}
        ${row("CV-thermostaat in rust", num("room", "cv_off_temp", rs.cv_off_temp, { unit: C }, r.area_id), "Op deze temperatuur wordt de CV-thermostaat gezet als de CV niet nodig is. Laag houden, zodat de ketel niet ongemerkt aanslaat.")}`;
        }
        html += `<div class="rt foot"><span></span><button class="link danger" data-act="reset" data-room="${r.area_id}">Geleerd model wissen</button></div>`;
      } else {
        html += `<p class="explain">Koppel een airco of CV via Instellingen → Apparaten & diensten → Klimaat MPC → Configureren → Kamer koppelen.
          Automatisch gevonden: ${esc(r.auto?.temperature_sensor || "geen temperatuursensor")}${r.auto?.climate ? ", " + esc(r.auto.climate) : ""}.</p>`;
      }
      html += `</div></details>`;
    }
    return html;
  }

  // ------------------------------------------------------------------ help
  _help(d) {
    const s = d.settings;
    const card = (icon, title, body) => `<div class="card help"><h3>${icon} ${title}</h3>${body}</div>`;
    return `<div class="card hero is-observe"><div class="eyebrow">Uitleg</div><div class="hero-title">Hoe Klimaat MPC werkt</div>
      <div class="muted">MPC staat voor <i>Model Predictive Control</i>: een regelaar die een model van je huis leert, vooruitkijkt en dan het slimste plan kiest.</div></div>
      <div class="sgrid">
      ${card("🧭", "In het kort", `<ol>
        <li><b>Meten</b> — elke minuut kamer- en buitentemperatuur, vochtigheid, zon, stroomprijs en wat de airco/CV doet.</li>
        <li><b>Leren</b> — als de airco stilstaat (bijv. 's nachts) leert het model hoe snel de kamer afkoelt en hoeveel de zon opwarmt. Daarnaast leert het welke airco-stand welke kamertemperatuur oplevert.</li>
        <li><b>Plannen</b> — elk kwartier rekent het 30 uur vooruit en kiest het goedkoopste plan dat op tijd op temperatuur is.</li>
        <li><b>Aansturen</b> — alleen als je “Actief regelen” aanzet, en dan met zo min mogelijk wijzigingen.</li></ol>`)}
      ${card("👁", "Observeren of actief regelen", `<p>Standaard <b>observeert</b> MPC alleen: het stuurt niets aan, maar schrijft in het logboek wat het <i>zou</i> doen (“Zou instellen: …”). Zo kun je eerst zien of je het eens bent met de keuzes.</p>
        <p>Tevreden? Zet bovenaan het overzicht de schakelaar op <b>⚡ Actief regelen</b>. Je kunt altijd terug.</p>`)}
      ${card("🔕", "Waarom zo weinig wijzigingen", `<p>Elke wijziging laat de airco piepen. Daarom past MPC de airco alleen aan bij:</p>
        <ul><li>een wissel in het schema (dag ↔ nacht, eventueel iets eerder om voor te verwarmen);</li><li>thuiskomen of vertrekken, en vakantie;</li>
        <li>één tussentijdse correctie als de kamer onverwacht flink afwijkt (ruime marge, instelbaar per kamer).</li></ul>
        <p>De airco blijft op <b>auto</b>, zodat hij zelf tussen verwarmen en koelen kiest. De CV mag wel vrij schakelen.</p>`)}
      ${card("🎯", "Airco-stand ≠ kamertemperatuur", `<p>Zet je de airco op 20°, dan wordt de kamer vaak niet precies 20° (bijvoorbeeld 21°, omdat de sensor in de airco anders meet). MPC leert dit verschil per kamer, per seizoen en bij verschillende buitentemperaturen, en kiest dan de stand die écht de gewenste kamertemperatuur geeft.</p>
        <p>Bij “Wat het model heeft geleerd” (tab Analyse) zie je deze tabel, bijv. “ingesteld 16 → werkelijk 18,5”.</p>`)}
      ${card("☀️", "Zon, weer en prijs", `<p>Met de weersverwachting weet MPC wanneer het kouder wordt en wanneer de zon de kamer gratis opwarmt; dan hoeft de airco minder. Met zonnepanelen en/of een dynamische stroomprijs schuift het verwarmen of koelen naar momenten met eigen zonnestroom of goedkope stroom.</p>`)}
      ${card("🔥", "CV", `<p>De CV wordt alleen gebruikt als de airco het niet redt: bij strenge vorst, of als de airco al op vol vermogen draait en het toch niet warmer wordt. Met de strategie “primair” neemt de CV het onder een instelbare buitentemperatuur helemaal over.</p>`)}
      ${card("📱", "HomeKit en zelf bedienen", `<p>Per kamer is er een klimaat-entiteit (<i>Klimaat &lt;kamer&gt;</i>) die je via de HomeKit-bridge kunt delen, met Uit / Verwarmen / Koelen / Automatisch, ventilatorsnelheid en swing.</p>
        <ul><li>Temperatuur instellen in HomeKit = <b>override</b> voor ${fmt(s.override_minutes, 0)} minuten, daarna weer het schema.</li>
        <li>Bedien je de airco met de afstandsbediening of app, dan pauzeert MPC die kamer ${fmt(s.override_minutes, 0)} minuten.</li>
        <li>Een override of pauze stop je met <b>✕ annuleren</b> op de kamerkaart, of met de schakelaar <i>Override</i> van de kamer (ook in HomeKit). Daarna gaat de ventilator weer op automatisch.</li>
        <li>Kamer op <b>Auto</b>: MPC doet niets met de ventilator (die blijft op automatisch); wijzig je hem via HomeKit, dan gaat hij na de override-tijd terug naar automatisch. De airco staat altijd op <i>verwarmen</i> of <i>koelen</i>, nooit op de eigen auto-stand. Hij verwarmt tot de dagtemperatuur en schakelt pas naar koelen als het warmer wordt dan de bovengrens (en terug als het onder de dagtemperatuur zakt).</li>
        <li>In observeermodus geeft de entiteit alles gewoon door aan de airco.</li></ul>`)}
      ${card("✈", "Vakantie en afwezig", `<p><b>Vakantiemodus</b> houdt alle kamers op minimaal ${fmt(s.vacation_temp, 1, "°")}${s.vacation_cool ? ` en koelt pas boven ${fmt(s.vacation_cool_max, 0, "°")}` : "; koelen gebeurt dan niet"}. Vul bij <b>Thuis op</b> in wanneer jullie terugkomen: MPC kijkt vooruit en zorgt dat het huis dan op temperatuur is. Wordt het buiten vanzelf koeler, dan wordt er niet onnodig voorgekoeld. Daarna gaat vakantie vanzelf uit.</p>
        <p>Met een aanwezigheidssensor gaat het huis bij vertrek automatisch naar de nacht-/afwezigtemperatuur.</p>`)}
      ${card("🛏", "Kamer die alleen koelt (slaapkamer)", `<p>Staat een kamer op <b>❄ Koelen</b>, dan is het schema de <b>comfortperiode</b> (bijv. slaaptijd 22:30–07:00) en de temperatuur de <b>koelgrens</b> in die periode. Daarbuiten, als niemand thuis is of op vakantie mag het warm worden tot de maximumtemperatuur. Verwarmd wordt er nooit, dus in de winter doet zo'n kamer niets.</p>`)}
      ${card("🏢", "Kamers en verdiepingen", `<p>Alle ruimtes uit Home Assistant worden ingelezen en gegroepeerd per verdieping. Ruimtes zonder airco of CV zijn standaard verborgen; je kunt ze per kamer zichtbaar maken bij Instellingen.</p>`)}
      ${card("📈", "Grafieken lezen", `<ul><li><b>Oranje lijn</b>: gemeten kamertemperatuur; <b>oranje stippel</b>: verwachting met het plan.</li>
        <li><b>Paarse stippel</b>: verwachting als je niets verandert.</li><li><b>Groen vlak</b>: gewenste bandbreedte; <b>blauwe trap</b>: airco-stand.</li>
        <li>Grijs gearceerd = toekomst. Beweeg over de grafiek voor exacte waarden.</li>
        <li><b>Computer</b>: sleep over het stuk dat je wilt zien om in te zoomen (alle grafieken zoomen mee), houd de muis boven de grafiek voor de waarden, dubbelklik = terug.</li>
        <li><b>Telefoon</b>: knijp om te zoomen, veeg met één vinger opzij om te schuiven, tik voor de waarden (ze blijven staan tot je ergens anders tikt), dubbeltik = terug.</li>
        <li><b>Schuifbalk</b> onder de grafiek: sleep het venster om te schuiven, de randjes om de periode langer of korter te maken, ↺ = terug.</li></ul>`)}
      </div>`;
  }
}

// ---------------------------------------------------------------------- chart
function drawChart(el, c) {
  const W = Math.max(300, el.clientWidth || 600);
  const H = c.height || (W < 500 ? 220 : 280);
  const pad = { l: 40, r: 44, t: 10, b: 26 };
  el._c = c; el._W = W; el._pad = pad;
  bindChartGestures(el);
  const t0 = c.t0, t1 = c.t1;
  if (!isFinite(t0) || !isFinite(t1) || t1 <= t0) { el.innerHTML = `<div class="muted">Nog geen gegevens.</div>`; return; }
  const range = (axis) => {
    // y-range from what is visible (plus a little margin), so zooming in also zooms vertically
    const m = (t1 - t0) * 0.02;
    let lo = Infinity, hi = -Infinity;
    for (const s of c.series) {
      if ((s.axis || "left") !== axis) continue;
      const pts = s.band ? s.lo.concat(s.hi) : s.pts;
      for (const p of pts) { if (p[1] == null || p[0] < t0 - m || p[0] > t1 + m) continue; lo = Math.min(lo, p[1]); hi = Math.max(hi, p[1]); }
    }
    if (!isFinite(lo)) return null;
    const minSpan = Math.min(1, Math.max(0.02, Math.max(Math.abs(hi), Math.abs(lo)) * 0.2));
    if (hi - lo < minSpan) { const m = (hi + lo) / 2; lo = m - minSpan / 2; hi = m + minSpan / 2; }
    const padv = (hi - lo) * 0.08;
    return [lo - padv, hi + padv];
  };
  const yl = range("left"), yr = range("right");
  const X = (t) => pad.l + ((t - t0) / (t1 - t0)) * (W - pad.l - pad.r);
  const Y = (v, ax) => { const r = (ax === "right" ? yr : yl) || [0, 1]; return pad.t + (1 - (v - r[0]) / (r[1] - r[0])) * (H - pad.t - pad.b); };
  const path = (pts, ax, step) => {
    let d = "", prev = null;
    for (const p of pts) {
      if (p[1] == null) { prev = null; continue; }
      const x = X(p[0]).toFixed(1), y = Y(p[1], ax).toFixed(1);
      if (prev && p[0] - prev[0] > 3600 * 1.5 && !step) { d += `M${x},${y}`; }
      else if (!prev) d += `M${x},${y}`;
      else d += step ? `H${x}V${y}` : `L${x},${y}`;
      prev = p;
    }
    return d;
  };
  let svg = `<svg viewBox="0 0 ${W} ${H}" width="${W}" height="${H}">`;
  const ticks = (r, n) => { const out = []; const st = niceStep((r[1] - r[0]) / n); for (let v = Math.ceil(r[0] / st) * st; v <= r[1]; v += st) out.push(+v.toFixed(4)); return out; };
  if (yl) for (const v of ticks(yl, c.ticks || 5)) svg += `<line class="grid" x1="${pad.l}" x2="${W - pad.r}" y1="${Y(v)}" y2="${Y(v)}"/><text class="ax" x="${pad.l - 4}" y="${Y(v) + 4}" text-anchor="end">${+v.toFixed(2)}</text>`;
  if (yr) for (const v of ticks(yr, c.ticks || 5)) svg += `<text class="ax" x="${W - pad.r + 4}" y="${Y(v, "right") + 4}">${+v.toFixed(2)}</text>`;
  const span = t1 - t0;
  const tstep = span > 4 * 86400 ? 86400 : span > 36 * 3600 ? 6 * 3600 : 3 * 3600;
  const first = Math.ceil(t0 / tstep) * tstep;
  for (let t = first; t <= t1; t += tstep) {
    const x = X(t);
    const lbl = tstep >= 86400 ? new Date(t * 1000).toLocaleDateString("nl-NL", { weekday: "short", day: "numeric" }) : (new Date(t * 1000).getHours() === 0 ? new Date(t * 1000).toLocaleDateString("nl-NL", { weekday: "short" }) : hhmm(t));
    svg += `<line class="grid" x1="${x}" x2="${x}" y1="${pad.t}" y2="${H - pad.b}"/><text class="ax" x="${x}" y="${H - 8}" text-anchor="middle">${lbl}</text>`;
  }
  const nowX = X(Date.now() / 1000);
  if (nowX > pad.l && nowX < W - pad.r) svg += `<rect class="future" x="${nowX}" y="${pad.t}" width="${W - pad.r - nowX}" height="${H - pad.t - pad.b}"/><line class="now" x1="${nowX}" x2="${nowX}" y1="${pad.t}" y2="${H - pad.b}"/><text class="ax" x="${nowX + 4}" y="${pad.t + 10}">nu</text>`;
  // nested svg = clip the data to the plot area (data outside the window is kept for dragging)
  svg += `<svg x="${pad.l}" y="0" width="${W - pad.l - pad.r}" height="${H}" viewBox="${pad.l} 0 ${W - pad.l - pad.r} ${H}" overflow="hidden">`;
  for (const s of c.series) {
    if (s.band) {
      if (!s.lo.length) continue;
      const top = s.hi.map((p) => `${X(p[0]).toFixed(1)},${Y(p[1]).toFixed(1)}`);
      const bot = s.lo.slice().reverse().map((p) => `${X(p[0]).toFixed(1)},${Y(p[1]).toFixed(1)}`);
      svg += `<polygon points="${top.concat(bot).join(" ")}" fill="${s.color}" stroke="none"/>`;
      continue;
    }
    svg += `<path d="${path(s.pts, s.axis, s.step)}" fill="none" stroke="${s.color}" stroke-width="${s.width || 1.5}" ${s.dash ? `stroke-dasharray="${s.dash}"` : ""} stroke-linejoin="round" stroke-linecap="round"/>`;
  }
  svg += `</svg>`;
  svg += `<line class="pinline" x1="0" x2="0" y1="${pad.t}" y2="${H - pad.b}" style="display:none"/><line class="hover" x1="0" x2="0" y1="${pad.t}" y2="${H - pad.b}" style="display:none"/><rect class="capture" x="${pad.l}" y="${pad.t}" width="${W - pad.l - pad.r}" height="${H - pad.t - pad.b}" fill="transparent"/></svg><div class="tip" style="display:none"></div><div class="selbox" style="display:none"></div>`;
  // scrollbar like the energy dashboard: whole period, the visible window with two handles, ↺
  el._zb = null;
  if (c.bar && c.bounds && c.bounds.max > c.bounds.min) {
    const bw = W - pad.l - pad.r, b = c.bounds, bs = b.max - b.min;
    const zx = (t) => Math.max(0, Math.min(bw, ((t - b.min) / bs) * bw));
    const a = zx(t0), z = zx(t1);
    // faint outline of the first line series (where the data is)
    const ser = c.series.find((x) => !x.band && x.pts.length > 1);
    let shade = "";
    if (ser) {
      let lo = Infinity, hi = -Infinity;
      for (const q of ser.pts) if (q[1] != null) { lo = Math.min(lo, q[1]); hi = Math.max(hi, q[1]); }
      if (hi > lo) {
        const step = Math.max(1, Math.floor(ser.pts.length / 300));
        const d = ser.pts.filter((q, i) => q[1] != null && i % step === 0).map((q, i) => `${i ? "L" : "M"}${zx(q[0]).toFixed(1)},${(22 - ((q[1] - lo) / (hi - lo)) * 18).toFixed(1)}`).join("");
        shade = `<path d="${d}" fill="none" stroke="currentColor" stroke-width="1" opacity=".35"/>`;
      }
    }
    const full = z - a >= bw - 1;
    svg += `<div class="zbar" style="margin-left:${pad.l}px;width:${bw}px">
      <button class="zreset" title="Zoom terug" ${full ? "disabled" : ""}>↺</button>
      <svg class="zshade" width="${bw}" height="26">${shade}</svg>
      <div class="zwin" style="left:${a}px;width:${Math.max(6, z - a)}px"><span class="zh l"></span><span class="zh r"></span></div>
    </div>`;
    el._zb = { bw, min: b.min, max: b.max };
  }
  el.innerHTML = svg;
  const hl = el.querySelector(".hover"), pl = el.querySelector(".pinline"), tip = el.querySelector(".tip");
  const nearest = (pts, t) => {
    let best = null, bd = Infinity;
    for (const p of pts) { const dd = Math.abs(p[0] - t); if (dd < bd) { bd = dd; best = p; } }
    return best && bd < 3600 ? best : null;
  };
  const showTip = (t, pinned) => {
    const cx = X(t);
    const rows = c.series.filter((s) => !s.band).map((s) => { const p = nearest(s.pts, t); return p && p[1] != null ? `<div><i style="background:${s.color}"></i>${esc(s.name)}: <b>${(+p[1]).toFixed(s.unit === "€/kWh" ? 3 : s.unit === "%" ? 0 : 2)}</b> ${s.unit || ""}</div>` : ""; }).join("");
    tip.innerHTML = `<div class="muted">${dayhhmm(t)}</div>${rows}`;
    tip.classList.toggle("pinned", !!pinned);
    tip.style.display = "";
    const tw = tip.offsetWidth || 200;
    // right of the line, or left of it near the right edge
    const left = cx + 12 + tw > W ? cx - 12 - tw : cx + 12;
    tip.style.left = `${Math.max(0, Math.min(W - tw, left))}px`;
  };
  const pinOn = c.pin != null && c.pin >= t0 && c.pin <= t1;
  const showPin = () => {
    if (pinOn) { pl.setAttribute("x1", X(c.pin)); pl.setAttribute("x2", X(c.pin)); pl.style.display = ""; showTip(c.pin, true); }
    else { tip.style.display = "none"; }
  };
  showPin();
  el._tAt = (clientX) => t0 + ((clientX - el.querySelector("svg").getBoundingClientRect().left - pad.l) / (W - pad.l - pad.r)) * (t1 - t0);
  el._hover = (clientX) => {
    const t = el._tAt(clientX);
    if (t < t0 || t > t1) return el._unhover();
    hl.setAttribute("x1", X(t)); hl.setAttribute("x2", X(t)); hl.style.display = "";
    showTip(t, false);
  };
  el._unhover = () => { hl.style.display = "none"; showPin(); };
  el._tSpan = (dx) => (dx / (W - pad.l - pad.r)) * (t1 - t0);
}

function clampView(t0, t1, b) {
  b = b || { min: t0, max: t1 };
  if (t1 < t0) [t0, t1] = [t1, t0];
  const span = Math.min(Math.max(1800, t1 - t0), b.max - b.min);
  const mid = (t0 + t1) / 2;
  const a = Math.min(Math.max(mid - span / 2, b.min), b.max - span);
  return { t0: a, t1: a + span };
}

// Gestures, bound once per chart element (it survives redraws: the chart is redrawn while panning).
// Mouse: drag = select a stretch -> zoom in, hover = values, double click = zoom out.
// Touch: one finger = pan, two = pinch zoom, tap = values (stay until a tap elsewhere), double tap = zoom out.
// Scrollbar: drag the window = pan, a handle = zoom, ↺ = zoom out.
function bindChartGestures(el) {
  if (el._gestures) return;
  el._gestures = true;
  const ptrs = new Map(); // pointerId -> {x, y, type}
  let g = null; // current gesture
  let lastTap = null;
  const plot = () => {
    const r = el.querySelector("svg").getBoundingClientRect();
    return { r, l: r.left + el._pad.l, w: el._W - el._pad.l - el._pad.r };
  };
  const clampX = (x) => { const p = plot(); return Math.min(p.l + p.w, Math.max(p.l, x)); };
  const view = (a, b, final) => el._c && el._c.onView && el._c.onView(a, b, final);
  const startDrag = () => { if (!g.dragging) { g.dragging = true; el._c.onDrag && el._c.onDrag(1); } };
  const endDrag = () => { if (g && g.dragging) { g.dragging = false; el._c.onDrag && el._c.onDrag(-1); } };

  el.addEventListener("pointerdown", (ev) => {
    const c = el._c;
    if (!c || (ev.pointerType === "mouse" && ev.button !== 0)) return;
    const zr = ev.target.closest && ev.target.closest(".zreset");
    if (zr) { ev.preventDefault(); if (!zr.disabled) c.onReset && c.onReset(); return; }
    ptrs.set(ev.pointerId, { x: ev.clientX, y: ev.clientY, type: ev.pointerType });
    try { el.setPointerCapture(ev.pointerId); } catch (err) { /* ignore */ }
    const zb = ev.target.closest && ev.target.closest(".zbar");
    if (zb && el._zb) {
      const part = ev.target.classList.contains("zh") ? (ev.target.classList.contains("l") ? "l" : "r")
        : ev.target.closest(".zwin") ? "win" : "track";
      g = { kind: "bar", part, x0: ev.clientX, t0: c.t0, t1: c.t1, id: ev.pointerId };
      if (part === "track") {
        // click beside the window: centre it there
        const zr2 = zb.getBoundingClientRect();
        const t = el._zb.min + ((ev.clientX - zr2.left) / el._zb.bw) * (el._zb.max - el._zb.min);
        const sp = c.t1 - c.t0;
        view(t - sp / 2, t + sp / 2, false);
        g.t0 = el._c.t0; g.t1 = el._c.t1; g.part = "win";
      }
      startDrag();
      return;
    }
    const p = plot();
    if (ev.clientX < p.l || ev.clientX > p.l + p.w) return;
    if (ptrs.size === 2 && ev.pointerType !== "mouse") {
      // second finger: pinch
      const [a, b] = [...ptrs.values()];
      g = { kind: "pinch", t0: c.t0, t1: c.t1, a0: a.x, b0: b.x, dragging: g && g.dragging };
      if (!g.dragging) startDrag();
      return;
    }
    if (ptrs.size > 1) return;
    g = { kind: ev.pointerType === "mouse" ? "select" : "touch", id: ev.pointerId, x0: ev.clientX, y0: ev.clientY,
      ts: Date.now(), t0: c.t0, t1: c.t1, moved: false };
  });

  el.addEventListener("pointermove", (ev) => {
    const c = el._c;
    if (!c) return;
    if (!ptrs.has(ev.pointerId)) {
      if (ev.pointerType === "mouse" && !g) el._hover && el._hover(ev.clientX);
      return;
    }
    ptrs.get(ev.pointerId).x = ev.clientX;
    if (!g) return;
    if (g.kind === "bar" && el._zb) {
      const dt = ((ev.clientX - g.x0) / el._zb.bw) * (el._zb.max - el._zb.min);
      if (g.part === "win") view(g.t0 + dt, g.t1 + dt, false);
      else if (g.part === "l") view(Math.min(g.t0 + dt, g.t1 - 1800), g.t1, false);
      else view(g.t0, Math.max(g.t1 + dt, g.t0 + 1800), false);
      return;
    }
    if (g.kind === "pinch") {
      const [a, b] = [...ptrs.values()];
      const p = plot();
      const d0 = Math.abs(g.b0 - g.a0), d1 = Math.abs(b.x - a.x);
      if (d0 < 20 || d1 < 20) return;
      // the moments under both fingers stay under the fingers
      const span = g.t1 - g.t0;
      const ta = g.t0 + ((g.a0 - p.l) / p.w) * span, tb = g.t0 + ((g.b0 - p.l) / p.w) * span;
      const sp = (tb - ta) / ((b.x - a.x) || 1);
      const nt0 = ta - (a.x - p.l) * sp;
      if (sp > 0) view(nt0, nt0 + p.w * sp, false);
      return;
    }
    const dx = ev.clientX - g.x0, dy = ev.clientY - (g.y0 || 0);
    if (!g.moved && Math.hypot(dx, dy) > 8) {
      g.moved = true;
      if (g.kind === "select") { el.classList.add("selecting"); startDrag(); }
      else if (Math.abs(dx) > Math.abs(dy)) { g.kind = "pan"; startDrag(); el.classList.add("selecting"); }
    }
    if (!g.moved) return;
    if (g.kind === "select") {
      const p = plot(), bx = el.querySelector(".selbox");
      const a = clampX(g.x0) - p.r.left, z = clampX(ev.clientX) - p.r.left;
      bx.style.left = `${Math.min(a, z)}px`; bx.style.width = `${Math.abs(z - a)}px`;
      bx.style.top = `${el._pad.t}px`; bx.style.height = `${p.r.height - el._pad.t - el._pad.b}px`;
      bx.style.display = "";
    } else if (g.kind === "pan") {
      const dt = el._tSpan ? (dx / plot().w) * (g.t1 - g.t0) : 0;
      view(g.t0 - dt, g.t1 - dt, false);
    }
  });

  const end = (ev, cancel) => {
    if (!ptrs.has(ev.pointerId)) return;
    ptrs.delete(ev.pointerId);
    const c = el._c;
    if (!g || !c) { if (!ptrs.size) g = null; return; }
    if (g.kind === "pinch") {
      if (ptrs.size) {
        // one finger left: continue as a pan from here
        const [rest] = [...ptrs.values()];
        g = { kind: "pan", x0: rest.x, y0: 0, t0: c.t0, t1: c.t1, moved: true, dragging: true };
        return;
      }
      endDrag(); el.classList.remove("selecting"); view(c.t0, c.t1, true); g = null;
      return;
    }
    if (ptrs.size) return;
    const cur = g;
    g = null;
    el.classList.remove("selecting");
    if (cur.kind === "bar" || cur.kind === "pan") { const was = cur.dragging; if (was) { cur.dragging = false; c.onDrag && c.onDrag(-1); } view(c.t0, c.t1, true); return; }
    if (cur.kind === "select") {
      el.querySelector(".selbox").style.display = "none";
      if (cur.moved) {
        c.onDrag && c.onDrag(-1);
        if (!cancel) {
          const a = el._tAt(clampX(cur.x0)), b = el._tAt(clampX(ev.clientX));
          if (Math.abs(b - a) > 60) view(Math.min(a, b), Math.max(a, b), true);
        }
      }
      return; // a mouse click does nothing (hover shows the values)
    }
    if (cur.kind === "touch" && !cur.moved && !cancel) {
      const now = Date.now();
      if (lastTap && now - lastTap.ts < 320 && Math.abs(ev.clientX - lastTap.x) < 30) {
        lastTap = null;
        c.onPin && c.onPin(null);
        c.onReset && c.onReset();
        return;
      }
      lastTap = { ts: now, x: ev.clientX };
      c.onPin && c.onPin(el._tAt(ev.clientX)); // stays until a tap elsewhere
    }
  };
  el.addEventListener("pointerup", (ev) => end(ev, false));
  el.addEventListener("pointercancel", (ev) => end(ev, true));
  el.addEventListener("pointerleave", (ev) => { if (ev.pointerType === "mouse" && !g && el._unhover) el._unhover(); });
  el.addEventListener("dblclick", (ev) => {
    if (ev.target.closest && ev.target.closest(".zbar")) return;
    el._c && el._c.onReset && el._c.onReset();
  });
}

function niceStep(raw) {
  const p = Math.pow(10, Math.floor(Math.log10(raw)));
  const n = raw / p;
  return (n < 1.5 ? 1 : n < 3 ? 2 : n < 7 ? 5 : 10) * p;
}

const CSS = `
:host { display:block; height:100%; color: var(--primary-text-color);
  font-family: var(--ha-font-family-body, Inter, "Segoe UI", Roboto, system-ui, sans-serif);
  --acc: var(--primary-color, #3b82f6); --ok:#22c55e; --warn:#f59e0b; --heat:#ff6a3d; --cool:#3b9eff; --radius:22px;
  --card: var(--card-background-color, #fff);
  --soft: color-mix(in srgb, var(--primary-text-color) 5%, transparent);
  --soft2: color-mix(in srgb, var(--primary-text-color) 10%, transparent);
  --line: color-mix(in srgb, var(--primary-text-color) 9%, transparent);
  --shadow: 0 1px 2px rgba(0,0,0,.06), 0 8px 24px -12px rgba(0,0,0,.18);
  --shadow-hi: 0 2px 4px rgba(0,0,0,.08), 0 18px 40px -16px rgba(0,0,0,.32);
  background:
    radial-gradient(1200px 500px at 0% -10%, color-mix(in srgb, var(--acc) 10%, transparent), transparent 60%),
    radial-gradient(900px 400px at 100% 0%, color-mix(in srgb, var(--heat) 7%, transparent), transparent 60%),
    var(--primary-background-color);
  font-feature-settings: "tnum" 1, "cv11" 1; -webkit-font-smoothing: antialiased; }
* { box-sizing:border-box; }
button { font-family:inherit; }
:focus-visible { outline:2px solid var(--acc); outline-offset:2px; border-radius:12px; }
/* header: frosted bar with a segmented tab switcher */
.toolbar { display:flex; align-items:center; gap:10px; height:60px; padding:0 14px; position:sticky; top:0; z-index:3;
  background: color-mix(in srgb, var(--primary-background-color) 72%, transparent);
  backdrop-filter: saturate(1.6) blur(16px); -webkit-backdrop-filter: saturate(1.6) blur(16px);
  border-bottom:1px solid var(--line); color: var(--primary-text-color); }
.toolbar .title { font-size:19px; font-weight:650; letter-spacing:-.01em; margin-right:6px; display:flex; align-items:center; gap:8px; }
.toolbar .title::before { content:""; width:22px; height:22px; border-radius:7px; background: linear-gradient(135deg, var(--heat), var(--acc)); box-shadow: 0 4px 12px -4px var(--acc); }
.tabs { display:flex; gap:2px; overflow-x:auto; scrollbar-width:none; background: var(--soft); padding:4px; border-radius:999px; }
.tab { background:transparent; border:0; color:inherit; opacity:.65; padding:7px 16px; font-size:13.5px; font-weight:500; cursor:pointer; border-radius:999px; white-space:nowrap; transition: background .2s, opacity .2s, box-shadow .2s; }
.tab:hover { opacity:1; }
.tab.sel { opacity:1; background: var(--card); box-shadow: 0 1px 3px rgba(0,0,0,.14); font-weight:650; }
.content { height: calc(100% - 60px); overflow-y:auto; padding:24px 18px 48px; }
.wrap { max-width:1320px; margin:0 auto; }
.card { background: var(--card); border-radius: var(--radius); box-shadow: var(--shadow); padding:20px 22px; margin-bottom:16px; border:1px solid var(--line); }
.card.err { color: var(--error-color, #dc2626); }
.loading { display:flex; align-items:center; gap:12px; color: var(--secondary-text-color); }
.spinner { width:18px; height:18px; border-radius:50%; border:2px solid var(--soft2); border-top-color: var(--acc); animation: spin 1s linear infinite; }
@keyframes spin { to { transform: rotate(360deg); } }
@keyframes rise { from { opacity:0; transform: translateY(6px); } to { opacity:1; transform:none; } }
@keyframes pulse { 0% { box-shadow:0 0 0 0 color-mix(in srgb, var(--ok) 60%, transparent); } 70% { box-shadow:0 0 0 8px transparent; } 100% { box-shadow:0 0 0 0 transparent; } }
h2.floor { font-size:12px; font-weight:700; margin:30px 6px 12px; color: var(--secondary-text-color); text-transform:uppercase; letter-spacing:.12em; display:flex; align-items:center; gap:12px; }
h2.floor::after { content:""; flex:1; height:1px; background: linear-gradient(90deg, var(--line), transparent); }
h3 { font-size:16px; font-weight:650; margin:0 0 10px; letter-spacing:-.01em; }
h3.floor-sub { font-size:11.5px; font-weight:700; margin:18px 4px 8px; color: var(--secondary-text-color); text-transform:uppercase; letter-spacing:.1em; }
h4 { font-size:11.5px; text-transform:uppercase; letter-spacing:.08em; color: var(--secondary-text-color); margin:18px 0 6px; font-weight:700; }
.muted { color: var(--secondary-text-color); }
.small { font-size:12px; }
.explain { font-size:13px; color: var(--secondary-text-color); margin:-4px 0 12px; line-height:1.55; }
.explain.pad { margin:0 4px 8px; }
.center { text-align:center; margin:20px 0; }
.empty { text-align:center; padding:32px; }
/* clickable areas inside cards */
.hit { cursor:pointer; border-radius:14px; transition: background .15s, transform .15s; }
.hit:hover { background: var(--soft); }
.hit:active { transform: scale(.985); }
.chev-r { margin-left:auto; font-size:20px; color: var(--secondary-text-color); opacity:.6; }
/* hero */
.hero { position:relative; overflow:hidden; padding:24px 24px 18px; }
.hero::before { content:""; position:absolute; inset:-40% -10% auto auto; width:70%; height:180%; opacity:.22; pointer-events:none; filter: blur(40px); border-radius:50%; }
.hero.is-active::before { background: radial-gradient(circle, var(--ok), transparent 65%); }
.hero.is-observe::before { background: radial-gradient(circle, var(--acc), transparent 65%); }
.hero > * { position:relative; }
.hero-top { display:flex; justify-content:space-between; gap:18px; align-items:center; flex-wrap:wrap; }
.hero-top > div:first-child { flex:1 1 320px; }
.eyebrow { font-size:11px; text-transform:uppercase; letter-spacing:.14em; color: var(--secondary-text-color); font-weight:700; display:flex; align-items:center; gap:8px; }
.live { width:8px; height:8px; border-radius:50%; background: var(--acc); }
.live.on { background: var(--ok); animation: pulse 2s infinite; }
.hero-title { font-size:28px; font-weight:700; letter-spacing:-.025em; margin:6px 0 6px; }
.hero-row { display:flex; justify-content:space-between; align-items:center; gap:12px; flex-wrap:wrap; margin-top:18px; padding-top:16px; border-top:1px solid var(--line); }
.status-pill { font:inherit; font-size:12px; color: var(--secondary-text-color); background: var(--soft); padding:6px 14px; border-radius:999px; border:1px solid var(--line); cursor:pointer; transition: background .15s, color .15s; }
.status-pill:hover { background: var(--soft2); color: var(--primary-text-color); }
/* segmented */
.seg { display:inline-flex; background: var(--soft); border-radius:999px; padding:4px; gap:2px; flex-wrap:wrap; }
.seg button { border:0; background:transparent; color: var(--primary-text-color); font-size:13px; font-weight:500; padding:7px 13px; border-radius:999px; cursor:pointer; white-space:nowrap; transition: background .2s, box-shadow .2s, color .2s; opacity:.8; }
.seg button:hover { opacity:1; background: var(--soft2); }
.seg button.sel { background: var(--card); box-shadow: 0 1px 3px rgba(0,0,0,.16); font-weight:650; opacity:1; }
.seg.big button { font-size:14px; padding:11px 20px; }
.seg.small button { font-size:12px; padding:6px 11px; }
.hero.is-active .seg.big button.sel { background: var(--ok); color:#fff; box-shadow: 0 6px 16px -6px var(--ok); }
.hero.is-observe .seg.big button.sel { background: var(--acc); color:#fff; box-shadow: 0 6px 16px -6px var(--acc); }
/* switch */
.switch-row { display:flex; align-items:center; gap:12px; background:none; border:0; color:inherit; font:inherit; cursor:pointer; text-align:left; padding:6px 10px 6px 6px; border-radius:14px; transition: background .15s; }
.switch-row:hover { background: var(--soft); }
.switch-row small { display:block; color: var(--secondary-text-color); font-size:12px; }
.sw { width:44px; height:26px; border-radius:999px; background: var(--soft2); position:relative; flex:none; transition: background .25s; display:inline-block; }
.sw span { position:absolute; top:3px; left:3px; width:20px; height:20px; border-radius:50%; background:#fff; box-shadow:0 1px 4px rgba(0,0,0,.3); transition: transform .25s cubic-bezier(.3,1.4,.5,1); }
.sw.on, .sw-in input:checked + .sw { background: var(--acc); }
.sw.on span, .sw-in input:checked + .sw span { transform: translateX(18px); }
.sw-in { display:inline-flex; cursor:pointer; }
.sw-in input { position:absolute; opacity:0; width:0; height:0; }
.sw-in input:focus-visible + .sw { outline:2px solid var(--acc); outline-offset:2px; }
/* intro */
.intro-head { display:flex; justify-content:space-between; align-items:center; margin-bottom:12px; }
.steps { display:grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap:10px; margin-bottom:6px; }
.stepc { background: var(--soft); border-radius:16px; padding:14px 16px; }
.stepc span { display:inline-grid; place-items:center; width:24px; height:24px; border-radius:8px; background: linear-gradient(135deg, var(--acc), color-mix(in srgb, var(--acc) 60%, var(--heat))); color:#fff; font-size:12px; font-weight:700; margin-right:8px; }
.stepc small { display:block; color: var(--secondary-text-color); margin-top:6px; line-height:1.5; font-size:12.5px; }
/* tiles */
.tiles { display:grid; grid-template-columns: repeat(auto-fit, minmax(210px, 1fr)); gap:12px; margin-bottom:8px; }
.tile { display:flex; gap:14px; align-items:center; background: var(--card); border:1px solid var(--line); border-radius: var(--radius); padding:16px 18px; box-shadow: var(--shadow); }
.ti { width:46px; height:46px; border-radius:15px; display:grid; place-items:center; font-size:21px; background: var(--soft); flex:none; font-weight:700; }
.tiles > :nth-child(1) .ti { background: color-mix(in srgb, var(--cool) 16%, transparent); }
.tiles > :nth-child(2) .ti { background: color-mix(in srgb, #fbbf24 20%, transparent); }
.tiles > :nth-child(3) .ti { background: color-mix(in srgb, var(--ok) 16%, transparent); color: var(--ok); }
.tiles > :nth-child(4) .ti { background: color-mix(in srgb, var(--acc) 15%, transparent); }
.tl { font-size:12px; color: var(--secondary-text-color); font-weight:500; }
.tv { font-size:22px; font-weight:650; letter-spacing:-.02em; }
.ts { font-size:11.5px; color: var(--secondary-text-color); }
/* rooms */
.floors { display:flex; flex-wrap:wrap; gap:0 16px; align-items:flex-start; }
.floor-sec { flex: var(--n) 1 calc(var(--n) * 356px - 16px); min-width:0; }
.grid { display:grid; grid-template-columns: repeat(auto-fill, minmax(340px, 1fr)); gap:16px; }
.grid .card { margin:0; }
.room { display:flex; flex-direction:column; gap:12px; position:relative; overflow:hidden; transition: box-shadow .25s, transform .25s; }
.room::before { content:""; position:absolute; left:0; right:0; top:0; height:120px; pointer-events:none; opacity:.14;
  background: linear-gradient(180deg, var(--room-tint, var(--ok)), transparent); }
.room > * { position:relative; }
.room.st-heat { --room-tint: var(--heat); } .room.st-cool { --room-tint: var(--cool); } .room.st-ok { --room-tint: var(--ok); } .room.st-unknown { --room-tint: transparent; }
.room:hover { box-shadow: var(--shadow-hi); transform: translateY(-2px); }
.room.dim { opacity:.55; }
.room.mon { --room-tint: var(--secondary-text-color); }
.room.mon .big { align-self:flex-start; padding:4px 8px; margin:-4px -8px; }
.rt { display:flex; justify-content:space-between; align-items:center; gap:8px; }
.name { font-size:19px; font-weight:700; letter-spacing:-.015em; }
.badge { font-size:11.5px; padding:4px 11px; border-radius:999px; background: var(--soft); color: var(--secondary-text-color); white-space:nowrap; font-weight:600; }
.badge.ok { background: color-mix(in srgb, var(--ok) 16%, transparent); color: var(--ok); }
.badge.warn { background: color-mix(in srgb, var(--warn) 18%, transparent); color: var(--warn); }
.badge.info { background: color-mix(in srgb, var(--acc) 16%, transparent); color: var(--acc); }
.temp-row { display:flex; justify-content:space-between; align-items:flex-end; gap:10px; padding:6px 8px; margin:-6px -8px; }
.big { font-size:58px; font-weight:250; line-height:.95; white-space:nowrap; letter-spacing:-.045em; }
.hum { font-size:13px; color: var(--secondary-text-color); margin-left:10px; letter-spacing:0; font-weight:500; }
.state { text-align:right; font-size:14px; font-weight:650; }
.state small { display:block; font-weight:500; font-size:12px; color: var(--secondary-text-color); }
.state.heat { color: var(--heat); } .state.cool { color: var(--cool); } .state.ok { color: var(--ok); }
.tbar .track { position:relative; height:10px; border-radius:999px; background: var(--soft2); }
.tbar .fill { position:absolute; left:0; top:0; bottom:0; border-radius:999px; background: linear-gradient(90deg, var(--cool), color-mix(in srgb, var(--cool) 40%, var(--heat)), var(--heat)); opacity:.55; }
.tbar .tgt { position:absolute; top:-5px; width:4px; height:20px; margin-left:-2px; border-radius:3px; background: var(--primary-text-color); opacity:.75; }
.tbar .cur { position:absolute; top:50%; width:18px; height:18px; margin:-9px 0 0 -9px; border-radius:50%; background: var(--ok); border:3px solid var(--card); box-shadow:0 2px 6px rgba(0,0,0,.3); }
.tbar .cur.heat { background: var(--heat); } .tbar .cur.cool { background: var(--cool); }
.tbar .scale { display:flex; justify-content:space-between; font-size:11px; color: var(--secondary-text-color); margin-top:5px; }
.stats { display:grid; grid-template-columns: repeat(3, 1fr); gap:8px; }
.stats > div { background: var(--soft); border-radius:14px; padding:9px 12px; }
.stats > div.hit:hover { background: var(--soft2); }
.stats span { display:block; font-size:11px; color: var(--secondary-text-color); font-weight:500; }
.stats b { font-size:16px; font-weight:650; letter-spacing:-.01em; }
.next { display:flex; gap:12px; align-items:center; font-size:13px; padding:11px 14px; border-radius:14px; background: color-mix(in srgb, var(--acc) 7%, transparent); border:1px solid color-mix(in srgb, var(--acc) 18%, transparent); }
.next .nt { font-weight:750; font-size:16px; color: var(--acc); font-variant-numeric: tabular-nums; }
.next small { display:block; color: var(--secondary-text-color); }
.next.hit:hover { background: color-mix(in srgb, var(--acc) 12%, transparent); }
.tags { display:flex; flex-wrap:wrap; gap:6px; }
.tag { font-size:11.5px; padding:3px 10px; border-radius:999px; background: var(--soft); margin-right:4px; font-weight:500; }
.tag.cv { background: color-mix(in srgb, var(--heat) 16%, transparent); color: var(--heat); }
.tag.warn { background: color-mix(in srgb, var(--warn) 18%, transparent); color: var(--warn); }
.controls { display:flex; flex-direction:column; gap:12px; }
.steppers { display:flex; gap:10px; flex-wrap:wrap; }
.stepper { display:flex; align-items:center; gap:4px; font-size:13px; background: var(--soft); border-radius:999px; padding:3px 4px 3px 12px; }
.stepper .lbl { color: var(--secondary-text-color); margin-right:4px; font-weight:500; }
.stepper button { width:30px; height:30px; border-radius:50%; border:0; background: var(--card); color:inherit; cursor:pointer; font-size:17px; line-height:1; transition: background .15s, transform .1s; box-shadow: 0 1px 2px rgba(0,0,0,.12); }
.stepper button:hover { background: color-mix(in srgb, var(--acc) 20%, var(--card)); }
.stepper button:active { transform: scale(.9); }
.stepper .val { min-width:46px; text-align:center; font-weight:700; font-size:15px; }
.foot { padding-top:12px; border-top:1px solid var(--line); }
.learn { flex:1; max-width:240px; padding:4px 8px; margin:-4px -8px; }
.lbar { height:6px; border-radius:999px; background: var(--soft2); margin-top:5px; overflow:hidden; }
.lbar div { height:100%; background: linear-gradient(90deg, var(--acc), var(--ok)); border-radius:999px; }
.link { background:none; border:0; color: var(--acc); cursor:pointer; font-size:13px; font-weight:600; padding:6px 10px; border-radius:999px; transition: background .15s; }
.link:hover { background: color-mix(in srgb, var(--acc) 10%, transparent); }
.ovr { display:flex; align-items:center; justify-content:space-between; gap:10px; margin:2px 0; padding:9px 9px 9px 14px; border-radius:14px; background: color-mix(in srgb, var(--warning-color, #f59e0b) 14%, transparent); font-size:13px; }
.ovr-btn { border:0; border-radius:999px; padding:8px 16px; background: var(--warning-color, #f59e0b); color:#fff; font-size:13px; font-weight:650; cursor:pointer; white-space:nowrap; box-shadow: 0 4px 12px -6px var(--warning-color, #f59e0b); }
.ovr-btn:hover { filter: brightness(1.08); }
.ovr.steady { background: color-mix(in srgb, var(--acc) 10%, transparent); }
.ovr.steady .ovr-btn { background: var(--acc); box-shadow: 0 4px 12px -6px var(--acc); }
.link.danger { color: var(--error-color, #dc2626); }
.ghost { background: var(--soft); border:1px solid var(--line); color: inherit; font-size:13px; font-weight:500; padding:9px 18px; border-radius:999px; cursor:pointer; margin-bottom:6px; transition: background .15s; }
.ghost:hover { background: var(--soft2); }
.info { display:inline-grid; place-items:center; width:18px; height:18px; padding:0; border:0; border-radius:50%; background: var(--soft2); color: var(--secondary-text-color); font:italic 700 11px/1 Georgia, serif; margin-left:6px; cursor:pointer; vertical-align:1px; flex:none; transition: background .15s, color .15s; position:relative; }
.info::after { content:""; position:absolute; inset:-10px; }
.info:hover, .info.on { background: var(--acc); color:#fff; }
.info.demo { cursor:default; margin:0 2px; }
.slab { min-width:0; }
.sl { display:inline; }
.tippop { display:block; margin:8px 0 2px; padding:10px 12px; border-radius:12px; background:#2a2e35; color:#f4f5f7; border:1px solid rgba(255,255,255,.08); box-shadow: 0 4px 14px rgba(0,0,0,.18); font-size:12.5px; line-height:1.5; position:relative; animation: tipin .15s ease-out; max-width:520px; }
.tippop::before { content:""; position:absolute; top:-5px; left:14px; width:10px; height:10px; background: inherit; transform: rotate(45deg); }
@keyframes tipin { from { opacity:0; transform: translateY(-3px); } }
/* analysis */
.toolbar-card { display:flex; gap:12px; align-items:center; flex-wrap:wrap; justify-content:space-between; }
.navbar { display:flex; gap:8px; align-items:center; padding:10px 12px; }
.navlbl { flex:1; text-align:center; display:flex; flex-direction:column; gap:2px; min-width:0; }
.navlbl b { font-size:13px; font-weight:650; }
.navlbl small { font-size:11px; color: var(--secondary-text-color); }
.navb { border:1px solid var(--line); background: var(--soft); color: var(--primary-text-color); font-size:12px; font-weight:500; padding:7px 12px; border-radius:999px; cursor:pointer; white-space:nowrap; transition: background .15s; }
.navb:hover:not([disabled]) { background: var(--soft2); }
.navb[disabled] { opacity:.4; cursor:default; }
.room-sel { font-size:15px; padding:9px 14px; min-width:220px; font-weight:600; }
.kpis { display:grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap:12px; margin-bottom:16px; }
.kpi { background: var(--card); border:1px solid var(--line); border-radius: var(--radius); padding:16px 18px; box-shadow: var(--shadow); }
.kpi span { display:block; font-size:12px; color: var(--secondary-text-color); font-weight:500; }
.kpi b { display:block; font-size:26px; font-weight:650; margin:4px 0 2px; letter-spacing:-.025em; }
.kpi small { font-size:11.5px; color: var(--secondary-text-color); }
.timeline { position:relative; padding-left:4px; }
.ev { display:grid; grid-template-columns: 92px 16px 1fr; gap:8px; align-items:start; padding:7px 0; position:relative; }
.ev::before { content:""; position:absolute; left:99px; top:0; bottom:0; width:2px; background: var(--line); }
.ev:first-child::before { top:14px; } .ev:last-child::before { bottom:calc(100% - 14px); }
.evt { font-size:12.5px; color: var(--secondary-text-color); padding-top:2px; text-align:right; font-variant-numeric: tabular-nums; }
.ev .dot { width:12px; height:12px; border-radius:50%; background: var(--acc); margin-top:4px; position:relative; z-index:1; border:2px solid var(--card); box-shadow: 0 0 0 3px color-mix(in srgb, var(--acc) 18%, transparent); }
.evb { font-size:13.5px; }
.evb small { display:block; color: var(--secondary-text-color); margin-top:2px; }
.evb .tag { margin-left:6px; }
.findings { display:grid; grid-template-columns: repeat(auto-fill, minmax(280px, 1fr)); gap:10px; }
.finding { display:flex; gap:12px; font-size:13px; line-height:1.5; padding:14px; border-radius:16px; background: var(--soft); }
.finding .fi { font-size:20px; width:38px; height:38px; flex:none; display:grid; place-items:center; border-radius:12px; background: var(--card); box-shadow: 0 1px 2px rgba(0,0,0,.08); }
.finding b { display:block; margin-bottom:3px; }
.log { max-height:380px; overflow-y:auto; font-size:13px; }
.logline { display:grid; grid-template-columns: 10px 96px 1fr; gap:8px; align-items:baseline; padding:8px 4px; border-bottom:1px solid var(--line); border-radius:8px; }
.logline:hover { background: var(--soft); }
.logline .ld { width:8px; height:8px; border-radius:50%; background: var(--secondary-text-color); opacity:.5; }
.logline.plan .ld { background: var(--ok); opacity:1; } .logline.advice .ld { background: var(--acc); opacity:1; }
.logline.user .ld { background: var(--warn); opacity:1; } .logline.emergency .ld { background: var(--heat); opacity:1; }
.logline.mode .ld { background: var(--primary-text-color); opacity:1; }
.logline.error { color: var(--error-color, #dc2626); }
.lt { color: var(--secondary-text-color); font-size:12px; font-variant-numeric: tabular-nums; }
pre { font-size:11px; overflow-x:auto; background: var(--soft); padding:12px; border-radius:12px; }
/* settings */
.sgrid { display:grid; grid-template-columns: repeat(auto-fit, minmax(360px, 1fr)); gap:16px; align-items:start; }
.sgrid .card { margin:0; }
select, input[type=number], input[type=time], input[type=date], input[type=datetime-local] { font: inherit; font-size:14px; padding:7px 10px; border-radius:12px; border:1px solid var(--line); background: var(--soft); color: var(--primary-text-color); transition: border-color .15s, background .15s; }
select:hover, input:hover { border-color: var(--soft2); }
select:focus, input:focus { outline:none; border-color: var(--acc); box-shadow: 0 0 0 3px color-mix(in srgb, var(--acc) 22%, transparent); background: var(--card); }
input[type=number] { width:80px; text-align:right; }
.numw { display:inline-flex; align-items:center; gap:6px; }
.numw em { font-style:normal; font-size:12px; color: var(--secondary-text-color); min-width:34px; }
.srow { display:flex; justify-content:space-between; align-items:center; gap:14px; padding:12px 8px; margin:0 -8px; border-bottom:1px solid var(--line); font-size:14px; border-radius:10px; transition: background .15s; }
.srow:hover { background: var(--soft); }
.srow:last-child { border-bottom:0; }
.srow small { display:block; color: var(--secondary-text-color); font-size:12px; margin-top:2px; line-height:1.45; }
.sctl { flex:none; display:flex; gap:6px; align-items:center; }
.srow.sub { padding-left:22px; }
.srow.sub > span:first-child::before { content:"↳"; display:inline-block; width:16px; margin-left:-16px; color: var(--secondary-text-color); }
.range { display:inline-flex; align-items:center; gap:6px; } .range i { font-style:normal; color: var(--secondary-text-color); }
.ssum { margin-left:auto; font-size:12.5px; color: var(--secondary-text-color); font-variant-numeric: tabular-nums; }
.acc-body h4:first-child { margin-top:4px; }
.acc { padding:0; overflow:hidden; }
.acc summary { list-style:none; cursor:pointer; font-size:15px; padding:18px 22px; display:flex; gap:10px; align-items:center; flex-wrap:wrap; transition: background .15s; }
.acc summary:hover { background: var(--soft); }
.acc summary::-webkit-details-marker { display:none; }
.chev { display:inline-grid; place-items:center; width:26px; height:26px; border-radius:50%; background: var(--soft); transition: transform .25s; font-size:18px; line-height:1; color: var(--secondary-text-color); }
.acc[open] .chev { transform: rotate(90deg); }
.acc-body { padding:0 22px 16px; }
details:not(.acc) summary { cursor:pointer; font-weight:600; }
/* help */
.help ol, .help ul { padding-left:20px; margin:6px 0; line-height:1.6; font-size:14px; }
.help p { font-size:14px; line-height:1.6; margin:6px 0; }
.help li { margin:4px 0; }
/* charts */
.chart { position:relative; width:100%; min-height:200px; overflow:hidden; overflow-anchor:none; touch-action: pan-y; user-select:none; -webkit-user-select:none; cursor: crosshair; }
.chart.selecting .tip, .chart.selecting .hover { display:none !important; }
.zbar { position:relative; height:26px; margin-top:4px; margin-bottom:4px; border-radius:8px; background: var(--soft); color: var(--secondary-text-color); touch-action:none; cursor:pointer; }
.zbar .zshade { position:absolute; left:0; top:0; pointer-events:none; }
.zbar .zwin { position:absolute; top:0; bottom:0; background: color-mix(in srgb, var(--acc) 22%, transparent); border:1px solid color-mix(in srgb, var(--acc) 60%, transparent); border-radius:8px; cursor:grab; }
.zbar .zh { position:absolute; top:3px; bottom:3px; width:8px; border-radius:4px; background: var(--card); border:1px solid color-mix(in srgb, var(--acc) 70%, transparent); cursor:ew-resize; }
.zbar .zh.l { left:-5px; } .zbar .zh.r { right:-5px; }
.zbar .zreset { position:absolute; left:-34px; top:0; width:26px; height:26px; border:0; border-radius:50%; background:transparent; color: var(--secondary-text-color); font-size:17px; cursor:pointer; padding:0; }
.zbar .zreset:disabled { opacity:.3; cursor:default; }
.chart .selbox { position:absolute; background: color-mix(in srgb, var(--acc) 18%, transparent); border-left:1px solid var(--acc); border-right:1px solid var(--acc); pointer-events:none; }
.chart .pinline { stroke: var(--acc); stroke-width:1.5; }
.tip.pinned { border-color: color-mix(in srgb, var(--acc) 60%, var(--line)); }
.tip .pinx { opacity:.7; }
.subchart { margin-top:6px; border-top:1px dashed var(--line); padding-top:4px; position:relative; }
.sublbl { position:absolute; left:44px; top:6px; font-size:11px; color: var(--secondary-text-color); z-index:1; pointer-events:none; }
.fc-card { border-color: color-mix(in srgb, var(--acc) 45%, transparent); }
.fc-head { display:flex; justify-content:space-between; align-items:center; gap:8px; }
.fc-sum { display:flex; gap:8px; flex-wrap:wrap; font-size:12.5px; margin:6px 0 10px; color: var(--secondary-text-color); }
.fc-sum span { background: var(--soft); padding:5px 11px; border-radius:999px; }
.fc-sum b { color: var(--primary-text-color); }
.tile.click { cursor:pointer; font:inherit; color:inherit; text-align:left; width:100%; transition: border-color .2s, transform .2s, box-shadow .2s; }
.tile.click:hover { border-color: color-mix(in srgb, var(--acc) 50%, transparent); transform: translateY(-2px); box-shadow: var(--shadow-hi); }
.tile.click:active { transform: scale(.98); }
.tile.click.sel { border-color: var(--acc); box-shadow: 0 0 0 1px var(--acc) inset, var(--shadow); }
.tile .more { font-size:11px; color: var(--acc); font-weight:600; margin-top:2px; }
.vac-until { display:flex; align-items:center; gap:8px; font-size:12px; color: var(--secondary-text-color); }
.vac-until input { font:inherit; color: var(--primary-text-color); background: var(--soft); border:1px solid var(--line); border-radius:12px; padding:6px 10px; }
.chart svg { display:block; }
.chart .grid { stroke: var(--line); stroke-width:1; }
.chart .ax { fill: var(--secondary-text-color); font-size:11px; }
.chart .now { stroke: var(--primary-text-color); stroke-dasharray: 3 3; opacity:.6; }
.chart .future { fill: var(--soft); }
.chart .hover { stroke: var(--primary-text-color); opacity:.4; }
.tip { position:absolute; top:8px; background: color-mix(in srgb, var(--card) 88%, transparent); backdrop-filter: blur(10px); -webkit-backdrop-filter: blur(10px); border:1px solid var(--line); border-radius:14px; padding:9px 12px; font-size:12px; pointer-events:none; box-shadow:0 12px 32px -8px rgba(0,0,0,.35); min-width:190px; }
.tip i, .legend i { display:inline-block; width:14px; height:8px; margin-right:5px; vertical-align:middle; border-radius:3px; }
.legend { display:flex; flex-wrap:wrap; gap:6px 14px; font-size:12px; color: var(--secondary-text-color); margin-top:10px; }
@media (prefers-reduced-motion: reduce) { * { animation:none !important; transition:none !important; } }
@media (max-width: 600px) {
  .toolbar { padding:0 8px; gap:6px; } .content { padding:14px 10px 36px; } .toolbar .title { display:none; } .grid, .sgrid { grid-template-columns: 1fr; }
  .tab { padding:7px 12px; font-size:13px; }
  .big { font-size:48px; } .hero-title { font-size:22px; } .seg.big { width:100%; } .seg.big button { flex:1; }
  .tiles { grid-template-columns: 1fr 1fr; gap:10px; } .tile { padding:12px; gap:10px; } .ti { width:38px; height:38px; font-size:17px; border-radius:12px; } .tv { font-size:18px; }
  .ev { grid-template-columns: 74px 16px 1fr; } .ev::before { left:81px; } .logline { grid-template-columns: 10px 76px 1fr; }
  .srow { flex-wrap:wrap; } .srow > span:first-child { flex:1 1 170px; min-width:0; } .sctl { margin-left:auto; }
  .room:hover { transform:none; }
}
`;

if (!customElements.get("klimaat-mpc-panel")) customElements.define("klimaat-mpc-panel", KlimaatMpcPanel);
