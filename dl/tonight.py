"""Le soir d'un coup d'œil : état des univers, lectures planifiées (config/consumers.yaml, champ schedule) et
verdict de chacune (lit-elle une donnée prête ?), lectures observées du jour (journal de l'API v2)."""

from __future__ import annotations

import datetime as dt
import re

from . import consumers, freshness, reads

DAYS = ["lun", "mar", "mer", "jeu", "ven", "sam", "dim"]
_FULL = {"lundi": "lun", "mardi": "mar", "mercredi": "mer", "jeudi": "jeu", "vendredi": "ven", "samedi": "sam",
         "dimanche": "dim"}
_SCHED = re.compile(r"^\s*(?P<h>\d{1,2}):(?P<m>\d{2})(?:\s+et\s+\d{1,2}:\d{2})*\s+"
                    r"(?:(?P<a>lun|mar|mer|jeu|ven|sam|dim)(?:-(?P<b>lun|mar|mer|jeu|ven|sam|dim))?\b|(?P<daily>quotidien))")
VEILLE_MIN = 180   # une lecture plus de 3 h avant la passe du jour vise la version de la veille, voulu


def parse_schedule(text: str | None):
    """``"18:30 lun-ven"`` -> ``("18:30", {0..4})``. Reconnaît aussi ``"09:00 mardi"``, ``"18:00 quotidien"``
    (jours ouvrés : les passes du soir n'ont lieu qu'en semaine) et ``"08:50 et 08:55 lun-ven"`` (première
    heure). Tout le reste (à la demande, manuel, plages) : None, pas de lecture planifiée."""
    s = (text or "").strip().lower()
    for full, short in _FULL.items():
        s = re.sub(rf"\b{full}\b", short, s)
    m = _SCHED.match(s)
    if not m:
        return None
    hm = f"{int(m['h']):02d}:{m['m']}"
    if m["daily"]:
        return hm, {0, 1, 2, 3, 4}
    a = DAYS.index(m["a"])
    b = DAYS.index(m["b"]) if m["b"] else a
    return hm, {d % 7 for d in range(a, (b if b >= a else b + 7) + 1)}


def planned_reads(doc, today: dt.date) -> list[dict]:
    """Lectures planifiées du jour, une par lecteur, univers et heure (artefacts regroupés)."""
    out: dict[tuple, dict] = {}
    for cid, c in doc.consumers.items():
        sched = parse_schedule(c.get("schedule"))
        if not sched or today.weekday() not in sched[1]:
            continue
        for r in c.get("reads", []):
            k = (cid, str(r.get("universe")), sched[0])
            row = out.setdefault(k, {"consumer": cid, "label": c.get("label") or cid, "universe": k[1],
                                     "time": sched[0], "artefact": r.get("artefact")})
            if r.get("artefact") and r.get("artefact") not in (row["artefact"] or "").split(", "):
                row["artefact"] = ", ".join(x for x in (row["artefact"], r.get("artefact")) if x)
    return sorted(out.values(), key=lambda r: (r["time"], r["universe"], r["consumer"]))


def _m(hm: str) -> int:
    h, m = hm.split(":")
    return int(h) * 60 + int(m)


def verdict(read_time: str, st: dict, now_hm: str) -> str:
    """``ok`` (lit la donnée du jour), ``veille`` (lit, comme prévu, la version de la veille : bien avant la passe),
    ``trop_tot`` (lit pendant ou juste avant la passe : J-1 sans le savoir), ``a_venir``, ``inconnu`` (aucune
    heure attendue ni marqueur pour en juger)."""
    if st.get("state") == "hors_cadence":        # pas de passe attendue aujourd'hui : la dernière version vaut
        return "ok" if read_time <= now_hm else "a_venir"
    if st.get("ready_today"):
        ready_hm = freshness._paris(st["ready"]["ready_at"]).strftime("%H:%M")
        if ready_hm <= read_time:
            return "ok"
        return "veille" if _m(ready_hm) - _m(read_time) > VEILLE_MIN else "trop_tot"
    expected = st.get("expected")
    if expected and _m(expected) - _m(read_time) > VEILLE_MIN:
        return "veille"
    if expected and read_time < expected:
        return "trop_tot"                         # avant l'heure attendue : passée ou à venir, trop tôt
    if read_time > now_hm:
        return "a_venir"
    if expected or st.get("state") in ("en_cours", "echec"):
        return "trop_tot"                         # heure de lecture passée sans donnée du jour
    return "inconnu"


def build(config=None, now: dt.datetime | None = None, doc=None) -> dict:
    t = freshness._paris(now or dt.datetime.now(dt.timezone.utc))
    doc = doc or consumers.load_default()
    states = freshness.status_all(config, now)
    by_u = {s["universe"]: s for s in states}
    planned = []
    for r in planned_reads(doc, t.date()):
        st = by_u.get(r["universe"])
        planned.append({**r, "verdict": verdict(r["time"], st, t.strftime("%H:%M")) if st else "inconnu"})
    midnight = t.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(dt.timezone.utc)
    observed = [{"ts": r["ts"], "time": freshness._paris(r["ts"]).strftime("%H:%M"), "consumer": r.get("consumer"),
                 "client": r.get("client"), "universe": r.get("universe"), "ready": r.get("ready"),
                 "route": r.get("route")}
                for r in reads.journal(config, since=midnight)]
    return {"now": t.strftime("%H:%M"), "date": t.date().isoformat(), "universes": states, "reads": planned,
            "observed": observed}
