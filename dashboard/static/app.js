// DataLoader. BASE = préfixe du proxy tools-portal (vide en direct) ; UI = préfixe des liens de pages (égal à BASE).
const api = async (method, path, body) => {
  // X-Consumer : le dashboard s'identifie, ses propres lectures ne comptent pas comme des lecteurs (écran Lecteurs)
  const r = await fetch(`${BASE}/api${path}`, {method, headers: {"X-Consumer": "dashboard", ...(body ? {"Content-Type": "application/json"} : {})},
                                               body: body ? JSON.stringify(body) : undefined});
  const text = await r.text();
  let data; try { data = text ? JSON.parse(text) : null; } catch { data = {detail: text.slice(0, 200)}; }
  if (!r.ok) { const e = new Error((data && (data.detail || data.message)) || `HTTP ${r.status}`); e.status = r.status; throw e; }
  return data;
};
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
const REDUCED = matchMedia("(prefers-reduced-motion: reduce)").matches;
const store = {get: (k, d) => { try { const v = localStorage.getItem("dataloader." + k); return v == null ? d : JSON.parse(v); } catch { return d; } },
               set: (k, v) => { try { localStorage.setItem("dataloader." + k, JSON.stringify(v)); } catch {} }};

// -- Formats ----------------------------------------------------------------
const nf = (v, d = 0) => v == null || Number.isNaN(v) ? "—" : Number(v).toLocaleString("fr-FR", {maximumFractionDigits: d, minimumFractionDigits: d});
const pctf = (v, d = 1) => v == null ? "—" : `${nf(v, d)} %`;
const plural = (n, one, many) => `${nf(n)} ${Math.abs(n) >= 2 ? (many || one + "s") : one}`;
const fixPlurals = s => String(s ?? "").replace(/(\d+) ([\wéèàù]+)\(s\)/g, (m, n, w) => `${n} ${+n > 1 ? w + "s" : w}`);
const toDate = s => { if (!s) return null; const t = String(s); return new Date(t.length <= 10 ? t + "T12:00:00" : t); };
const thisYear = new Date().getFullYear();
const fmtDay = s => { const d = toDate(s); if (!d) return "—";
  return d.toLocaleDateString("fr-FR", d.getFullYear() === thisYear ? {day: "numeric", month: "short"} : {day: "numeric", month: "short", year: "numeric"}); };
const fmtDayY = s => { const d = toDate(s); return d ? d.toLocaleDateString("fr-FR", {day: "numeric", month: "short", year: "numeric"}) : "—"; };
const fmtDT = s => { const d = toDate(s); return d ? `${fmtDay(s)} ${d.toLocaleTimeString("fr-FR", {hour: "2-digit", minute: "2-digit"})}` : "—"; };
const monthName = m => new Date(m + "-15T12:00:00").toLocaleDateString("fr-FR", {month: "long", year: "numeric"});
const mode = arr => { const c = {}; let best = null; arr.filter(Boolean).forEach(x => { c[x] = (c[x] || 0) + 1; if (best == null || c[x] > c[best]) best = x; }); return best; };

// -- Etats : un badge n'existe que pour un problème ---------------------------
const tag = (cls, label, title) => `<span class="tag ${cls}"${title ? ` title="${esc(title)}"` : ""}>${esc(label)}</span>`;
const ageText = bd => bd == null ? "" : bd === 0 ? "aujourd'hui" : plural(bd, "j ouvré", "j ouvrés");
// Âge : texte gris tant que c'est dans les seuils, teinte au-delà.
const ageCell = (bd, warn, crit) => bd == null ? "" : bd > crit ? tag("crit", ageText(bd)) : bd > warn ? tag("warn", ageText(bd)) : `<span class="muted">${ageText(bd)}</span>`;
// État du soir d'un univers (dl.freshness) : teinte du point, libellé.
const FRESH = {pret: ["good", "prêt"], partiel: ["warn", "prêt, partiel"], en_cours: ["info", "en cours"],
  attendu: ["off", "attendu"], en_retard: ["crit", "en retard"], echec: ["crit", "en échec"],
  hors_cadence: ["off", "hors cadence"], sans_historique: ["off", "sans historique"]};
const freshCell = f => { if (!f) return `<span class="muted">—</span>`; const [c, l] = FRESH[f.state] || ["off", f.state];
  const extra = f.state === "en_cours" && f.current ? `, ${Math.round(100 * f.current.fields_done / Math.max(1, f.current.fields_total))} %`
    : (f.state === "attendu" || f.state === "en_retard") && f.expected ? ` ${f.expected}` : "";
  return `<span class="dot ${c}"></span>${esc(l + extra)}`; };
const RUN = {ok: ["", "réussie"], partial: ["warn", "partielle"], failed: ["crit", "en échec"], running: ["info", "en cours"]};
const runState = r => { if (!r || !r.status) return `<span class="muted">jamais</span>`;
  const [cls, lab] = RUN[r.status] || ["warn", r.status]; return cls ? tag(cls, lab) : `<span class="muted">${lab}</span>`; };
const CONS = {actif: ["", "actif", "actifs"], donnees_figees: ["warn", "données figées", "données figées"], en_echec: ["crit", "en échec", "en échec"],
              ponctuel: ["", "ponctuel", "ponctuels"], dormant: ["", "dormant", "dormants"], mort: ["", "mort", "morts"]};

// -- Toast ------------------------------------------------------------------
const toast = (msg, err) => { const t = $("#toast"); t.textContent = msg; t.className = err ? "err" : "";
  void t.offsetWidth; t.classList.add("show"); clearTimeout(toast.t); toast.t = setTimeout(() => t.classList.remove("show"), err ? 7000 : 3000); };
const fail = e => toast(e.status === 409 ? `Conflit : ${e.message}. La page a été rechargée.` : e.message, true);

// -- Pulsation d'une ligne après succès ---------------------------------------
function pulse(el) { if (!el) return; el.classList.remove("pulse"); void el.offsetWidth; el.classList.add("pulse");
  setTimeout(() => el.classList.remove("pulse"), 1000); }

// -- Entrée des blocs asynchrones -------------------------------------------
function enter(els) { if (REDUCED) return; [].concat(els).forEach((el, i) => { if (!el) return; el.style.setProperty("--i", i); el.classList.remove("enter"); void el.offsetWidth; el.classList.add("enter"); }); }
const skTiles = n => Array.from({length: n}, () => `<div class="tile skel"><div class="sk line" style="width:40%"></div><div class="sk big"></div>
  <div class="sk line" style="width:90%"></div><div class="sk line" style="width:75%"></div><div class="sk line" style="width:82%"></div></div>`).join("");
const skRows = (cols, n) => Array.from({length: n}, () => `<tr>${Array.from({length: cols}, (_, i) => `<td><div class="sk line" style="width:${i ? 60 : 80}%"></div></td>`).join("")}</tr>`).join("");

// -- Contrôle segmenté --------------------------------------------------------
// <div class="seg" data-value="x"><button data-v="x">…</button></div> ; seg(el).value, onchange via callback.
function seg(el, onChange) {
  const set = (v, fire) => { el.dataset.value = v; $$("button", el).forEach(b => { b.classList.toggle("on", b.dataset.v === v); b.setAttribute("aria-pressed", b.dataset.v === v); });
    if (fire && onChange) onChange(v); };
  el.setAttribute("role", "group");
  $$("button", el).forEach(b => { b.type = "button"; b.onclick = () => { if (el.dataset.value !== b.dataset.v) set(b.dataset.v, true); }; });
  set(el.dataset.value || $("button", el).dataset.v, false);
  return {get value() { return el.dataset.value; }, set: v => set(v, false)};
}
const switchHTML = (id, label, checked, attrs = "", cls = "") => `<label class="switch ${cls}"><input type="checkbox" ${id ? `id="${id}"` : ""} ${checked ? "checked" : ""} ${attrs}><span class="track"><span class="knob"></span></span>${label ? `<span>${label}</span>` : ""}</label>`;

// -- Modale : part du déclencheur, y retourne, quitte le DOM ---------------------
function modal({title, lede, body = "", ok = "Valider", okClass = "primary", wide = false, trigger, onOk}) {
  return new Promise(resolve => {
    const back = document.createElement("div"); back.className = "backdrop";
    back.innerHTML = `<div class="modal${wide ? " wide" : ""}" role="dialog" aria-modal="true" aria-label="${esc(title)}"><h3>${esc(title)}</h3>
      ${lede ? `<p class="lede">${lede}</p>` : ""}<form>${body}<div class="err"></div><div class="actions"><button type="button" data-x>Annuler</button>
      <button type="submit" class="${okClass}">${esc(ok)}</button></div></form></div>`;
    const box = $(".modal", back), form = $("form", back), prevFocus = document.activeElement;
    document.body.appendChild(back);
    const origin = () => { const src = trigger && trigger.isConnected ? trigger : prevFocus; if (!src || !src.getBoundingClientRect) return;
      const r = src.getBoundingClientRect(), m = box.getBoundingClientRect();
      box.style.transformOrigin = `${r.left + r.width / 2 - m.left}px ${r.top + r.height / 2 - m.top}px`; };
    origin();
    requestAnimationFrame(() => back.classList.add("in"));
    const first = $("input,textarea,select", form); (first || $("button[type=submit]", form)).focus();
    const close = val => { origin(); back.classList.remove("in"); back.classList.add("out");
      const done = () => { back.remove(); document.removeEventListener("keydown", onKey); if (prevFocus && prevFocus.focus) prevFocus.focus(); resolve(val); };
      if (REDUCED) done(); else setTimeout(done, 170); };
    const onKey = e => { if (e.key === "Escape") close(null); };
    document.addEventListener("keydown", onKey);
    back.addEventListener("mousedown", e => { if (e.target === back) close(null); });
    $("[data-x]", form).onclick = () => close(null);
    form.onsubmit = async e => { e.preventDefault(); const btn = $("button[type=submit]", form); btn.disabled = true; $(".err", form).textContent = "";
      try { const v = onOk ? await onOk(form) : true; close(v === undefined ? true : v); }
      catch (err) { $(".err", form).textContent = err.message; btn.disabled = false; } };
  });
}

// -- Menu contextuel partagé (un seul dans le DOM) ------------------------------
function menu(trigger, items) {
  closeMenu();
  const m = document.createElement("div"); m.className = "menu"; m.setAttribute("role", "menu");
  m.innerHTML = items.map((it, i) => it === "-" ? "<hr>" : `<button type="button" role="menuitem" data-i="${i}" class="${it.danger ? "danger" : ""}">${esc(it.label)}</button>`).join("");
  document.body.appendChild(m);
  const r = trigger.getBoundingClientRect(), w = m.offsetWidth, h = m.offsetHeight;
  const below = r.bottom + h + 8 < innerHeight, left = Math.max(8, Math.min(r.right - w, innerWidth - w - 8));
  m.style.left = left + "px"; m.style.top = (below ? r.bottom + 4 : r.top - h - 4) + "px";
  m.style.transformOrigin = `${r.left + r.width / 2 - left}px ${below ? 0 : h}px`;
  requestAnimationFrame(() => m.classList.add("in"));
  $$("button", m).forEach(b => b.onclick = () => { const it = items[+b.dataset.i]; closeMenu(); it.run(trigger); });
  menu.cur = {m, trigger};
  setTimeout(() => document.addEventListener("mousedown", menu.outside), 0);
  document.addEventListener("keydown", menu.key);
}
menu.outside = e => { if (menu.cur && !menu.cur.m.contains(e.target)) closeMenu(); };
menu.key = e => { if (e.key === "Escape") closeMenu(); };
function closeMenu() { const c = menu.cur; if (!c) return; menu.cur = null;
  document.removeEventListener("mousedown", menu.outside); document.removeEventListener("keydown", menu.key);
  c.m.classList.remove("in"); c.m.classList.add("out"); setTimeout(() => c.m.remove(), REDUCED ? 0 : 130); }

// -- Tri des tableaux --------------------------------------------------------
function sortable(table) {
  $$("th[data-sort]", table).forEach(th => th.onclick = () => {
    const rows = $$("tbody tr", table), dir = th.dataset.dir === "asc" ? "desc" : "asc";
    $$("th[data-sort]", table).forEach(x => delete x.dataset.dir); th.dataset.dir = dir;
    const idx = [...th.parentNode.children].indexOf(th);
    rows.sort((a, b) => { const ca = a.children[idx], cb = b.children[idx]; if (!ca || !cb) return 0;
      const x = ca.dataset.v ?? ca.textContent.trim(), y = cb.dataset.v ?? cb.textContent.trim();
      const nx = parseFloat(x), ny = parseFloat(y), num = !isNaN(nx) && !isNaN(ny) && ca.dataset.v != null;
      return (num ? nx - ny : String(x).localeCompare(String(y), "fr")) * (dir === "asc" ? 1 : -1); });
    rows.forEach(r => $("tbody", table).appendChild(r));
  });
}

// -- Graphes (aucune animation) ------------------------------------------------
// Couleurs de la charte Acme AM Tools, une valeur par thème. Les séries gardent leur rang d'un thème à l'autre :
// à la bascule, chaque couleur de trace est remplacée par celle du même rang dans l'autre thème.
const THEMES = {
  light: {surface: "#ffffff", grid: "rgba(23,19,31,.07)", axis: "#cfccd4", muted: "#837e8c", ink2: "#45404f", hover: "#ffffff",
          series: ["#3b2099", "#cc9017", "#028282", "#96174b", "#1f6fd0", "#0f7a45", "#a81f7a", "#837e8c"]},
  dark:  {surface: "#1a1622", grid: "rgba(242,240,246,.07)", axis: "#4a4556", muted: "#8b8598", ink2: "#c2bdcc", hover: "#241f2e",
          series: ["#a78bfa", "#fbbf24", "#2dd4bf", "#f472b6", "#8fbcf7", "#6fd49e", "#e889c8", "#8b8598"]}};
const themeName = () => document.documentElement.getAttribute("data-theme") === "dark" ? "dark" : "light";
const PLOT = {};
const CAT = [];   // palette catégorielle (séries par ticker), dans l'ordre de la charte
function setPlotTheme() { const t = THEMES[themeName()];
  Object.assign(PLOT, t, {s1: t.series[0], s2: t.series[1], font: '"Schibsted Grotesk", system-ui, sans-serif'});
  CAT.splice(0, CAT.length, ...t.series); }
setPlotTheme();
const plotBase = () => ({paper_bgcolor: PLOT.surface, plot_bgcolor: PLOT.surface, separators: ", ",
  font: {family: PLOT.font, size: 12, color: PLOT.ink2},
  hoverlabel: {bgcolor: PLOT.hover, bordercolor: PLOT.axis, font: {family: PLOT.font, color: PLOT.ink2}}});
function lineChart(el, traces, yTitle) {
  const layout = {...plotBase(), margin: {l: 52, r: 16, t: 8, b: 32}, showlegend: false, hovermode: "x unified",
    xaxis: {gridcolor: PLOT.grid, linecolor: PLOT.axis, tickcolor: PLOT.axis, showspikes: true, spikemode: "across", spikethickness: 1, spikecolor: PLOT.axis, spikedash: "solid"},
    yaxis: {gridcolor: PLOT.grid, zeroline: false, title: {text: yTitle, font: {size: 11, color: PLOT.muted}}}};
  Plotly.react(el, traces.map(t => ({type: "scatter", mode: "lines", line: {width: 2, color: t.color, shape: t.step ? "hv" : "linear"},
    x: t.x, y: t.y, name: t.name, hovertemplate: `%{y:,.${t.digits ?? 1}f}<extra>${t.name}</extra>`})), layout, {displayModeBar: false, responsive: true});
}

// Bascule des graphes déjà tracés : fonds, grilles et couleurs de séries passent dans l'autre thème.
function retheme(from, to) {
  if (!window.Plotly) return;
  const map = c => { const i = THEMES[from].series.indexOf(c); return i < 0 ? c : THEMES[to].series[i]; };
  $$(".js-plotly-plot").forEach(el => {
    const upd = {"line.color": [], "marker.color": [], "marker.line.color": []};
    (el.data || []).forEach(t => { upd["line.color"].push(map(t.line && t.line.color)); upd["marker.color"].push(map(t.marker && t.marker.color));
      upd["marker.line.color"].push(t.marker && t.marker.line ? PLOT.surface : undefined); });
    Plotly.restyle(el, upd);
    Plotly.relayout(el, {...plotBase(), "xaxis.gridcolor": PLOT.grid, "xaxis.linecolor": PLOT.axis, "xaxis.tickcolor": PLOT.axis, "xaxis.spikecolor": PLOT.axis,
      "yaxis.gridcolor": PLOT.grid, "yaxis.title.font.color": PLOT.muted});
  });
}

// -- Thème : fondu croisé de la page, mémorisé sur le poste ---------------------
function toggleTheme() {
  const from = themeName(), to = from === "dark" ? "light" : "dark";
  const apply = () => { if (to === "dark") document.documentElement.setAttribute("data-theme", "dark"); else document.documentElement.removeAttribute("data-theme");
    setPlotTheme(); retheme(from, to); };
  try { localStorage.setItem("dataloader.theme", to); } catch {}
  if (document.startViewTransition && !REDUCED) document.startViewTransition(apply); else apply();
}

document.addEventListener("DOMContentLoaded", () => {
  const tt = $("#themeToggle"); if (tt) tt.onclick = toggleTheme;
  // -- Etat du partage : affiché seulement s'il est inaccessible --------------------
  api("GET", "/health").then(h => {
    const el = $("#health"); if (!el) return;
    if (!h.share_ok) el.innerHTML = tag("crit", "Partage inaccessible", h.share_root);
  }).catch(() => {});
});
