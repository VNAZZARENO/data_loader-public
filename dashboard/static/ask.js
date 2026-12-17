// Ask · DataLoader : widget Ask partagé (/shared/ask/, chargé seulement derrière le portail).
// Une saisie courte (ticker, ISIN, nom de société) est résolue ici par /api/search, sans LLM, quand
// la recherche trouve un ticker, une racine ou un nom. Le reste (concept, question sur la donnée)
// part au lab, qui interroge les outils MCP dataloader_search / dataloader_ticker / dataloader_universes.
(function () {
  const PAGE = window.DL_PAGE || "", UNIVERSE = window.DL_UNIVERSE || "";
  const STRONG = 65;                       // ticker 100, nom exact 90, racine 80, nom 70 (positions de fonds : -5)
  const ISIN = /^[A-Z]{2}[A-Z0-9]{9}[0-9]$/;
  let local = null;                        // {typed, res} préparé avant l'envoi

  const short = s => !/[?]/.test(s) && s.trim().split(/\s+/).length <= 4 && s.length <= 60;

  const statusOf = u => u.status === "active"
    ? (u.fetch ? "actif" : "actif, collecte coupée")
    : `sorti${u.exit ? " le " + fmtDayY(u.exit) : ""}`;

  function render(res) {
    const hits = res.hits.filter(h => h.score >= STRONG);
    const isin = res.isin && res.isin.ticker ? `<p class="dl-ask-note">ISIN ${esc(res.isin.isin)} : ${esc(res.isin.ticker)} (EsgService)</p>`
      : res.isin && res.isin.error ? `<p class="dl-ask-note">${esc(res.isin.error)}</p>` : "";
    const rows = hits.map(h => `<li class="dl-ask-hit">
        <div class="dl-ask-tk"><span class="mono">${esc(h.ticker)}</span>${h.name ? ` <span class="muted">${esc(h.name)}</span>` : ""}</div>
        <div class="dl-ask-unis">${h.universes.map(u => `<a href="${UI}/u/${encodeURIComponent(u.universe)}"
            class="dl-ask-uni${u.status === "active" ? "" : " off"}" title="${esc((u.fields || []).join(", "))}">${esc(u.label)}
            <span>${esc(statusOf(u))}</span></a>`).join("")}</div></li>`).join("");
    const more = res.n_hits > hits.length ? `<p class="dl-ask-note">Pas ce que vous cherchez ? Posez la question en phrase : le lab élargit la recherche.</p>` : "";
    const text = hits.map(h => `- ${h.ticker}${h.name ? " (" + h.name + ")" : ""} : ` +
      h.universes.map(u => `${u.label} [${statusOf(u)}]`).join(", ")).join("\n");
    return {html: `${isin}<p>Déjà dans DataLoader :</p><ul class="dl-ask-hits">${rows}</ul>${more}`,
            text: `Déjà dans DataLoader :\n${text}`};
  }

  window.PASK_OPTIONS = {
    storageKey: "dataloader.ask",
    freeRounds: 8,                         // plusieurs reformulations avant de conclure à l'absence
    async prepare(typed) {
      local = null;
      const compact = typed.replace(/\s+/g, "").toUpperCase();
      if (!short(typed) && !ISIN.test(compact)) return;
      const res = await api("GET", `/search?${new URLSearchParams({q: typed, limit: 12})}`);
      local = {typed, res};
    },
    intercept(typed) {
      if (!local || local.typed !== typed) return null;
      const res = local.res;
      local = null;
      if (!res.hits.some(h => h.score >= STRONG)) return null;    // rien de net : le lab cherche plus largement
      return Promise.resolve(render(res));
    },
  };

  const SYSTEM = "Contexte : outil DataLoader (catalogue des univers de tickers Bloomberg collectés chaque soir : "
    + "actions, indices, macro, taux, crédit, change, volatilité, positions des fonds). Pour savoir si un ticker, "
    + "une série ou une donnée existe, appelle dataloader_search, et plusieurs fois avec d'autres formulations "
    + "(code Bloomberg probable, nom anglais, nom français, mot court) avant de conclure à l'absence. "
    + "dataloader_ticker pour l'historique (first_valid, last_valid) et les champs ; dataloader_universes pour "
    + "dire dans quel univers ajouter un ticker absent. Réponds avec le ticker Bloomberg complet, l'univers et "
    + "le statut (actif, ou sorti le JJ/MM/AAAA). Si un outil est injoignable, dis-le au lieu de conclure. "
    + "Tu ne modifies rien : l'ajout se fait dans DataLoader, page de l'univers, onglet Composition.";

  window.PASK_CONTEXT = () => ({
    title: "Ask · DataLoader",
    placeholder: "Ticker, ISIN, société, série…",
    emptyText: "Un ticker, un ISIN ou un nom de société est cherché tout de suite dans les univers. "
      + "Une question en phrase (« a-t-on le Bund 10 ans ? », « depuis quand l'historique de VIX ? ») part au lab.",
    system: SYSTEM + (PAGE === "universe" && UNIVERSE ? ` Page ouverte : univers ${UNIVERSE}.` : ""),
  });

  window.PASK_PRESETS = {
    existe: {label: "Existe déjà ?", rounds: 8, question: "A-t-on déjà dans DataLoader : ",
             system: "Cherche avec dataloader_search sous plusieurs formulations. Donne chaque ticker trouvé, ses univers et son statut ; sinon dis qu'il est absent et les formulations essayées."},
    historique: {label: "Historique et champs", rounds: 6, question: "Historique et champs disponibles pour : ",
                 system: "Trouve le ticker avec dataloader_search puis lis sa fiche avec dataloader_ticker : première et dernière date valide, nombre d'observations, alertes, champs par univers."},
    ajouter: {label: "Où l'ajouter ?", rounds: 8, question: "Dans quel univers ajouter : ",
              system: "Vérifie d'abord avec dataloader_search que le ticker n'existe pas déjà. Puis dataloader_universes : propose l'univers dont la description correspond, ou dis qu'il faut en créer un. Rappelle que l'ajout se fait dans DataLoader, onglet Composition."},
  };
})();
