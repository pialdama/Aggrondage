#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Agrégateur de sondages — élection présidentielle française 2027
===============================================================

Télécharge le CSV consolidant tous les sondages publiés (Sondax, d'après la
page Wikipédia « Liste de sondages sur l'élection présidentielle française de
2027 »), en extrait les intentions de vote du premier tour (toutes les
hypothèses testées, la principale et les variantes) et publie le résultat dans
`data.json`, consommé par la page `index.html`.

Utilisation
-----------
    python3 sondages_2027.py              # exécution unique (à planifier via cron)
    python3 sondages_2027.py --loop       # boucle interne : mise à jour tous les 7 jours
    python3 sondages_2027.py --interval-days 7
    python3 sondages_2027.py --inject    # réinjecte aussi les données dans index.html
                                         # (la page reste alors consultable en file://)

Planification hebdomadaire avec cron (lundi à 06:00) :
    0 6 * * 1  /usr/bin/python3 /chemin/vers/sondages_2027.py

Ou avec un timer systemd (`sondages-2027.timer`, OnCalendar=Mon *-*-* 06:00:00)
lançant un service `ExecStart=/usr/bin/python3 /chemin/vers/sondages_2027.py`.

Sources
-------
    CSV (mise à jour quotidienne) :
        https://sondax.fr/donnees/sondages-presidentielle-2027.csv
    Miroir data.gouv.fr :
        https://www.data.gouv.fr/datasets/sondages-dintentions-de-vote-election-presidentielle-2027
    Licence des données : CC BY-SA 4.0 — mention « Sondax, d'après Wikipédia ».

Aucune dépendance externe : bibliothèque standard uniquement.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

# ---------------------------------------------------------------- constantes

SOURCES = [
    # Ordre de priorité : source primaire, puis miroir.
    "https://sondax.fr/donnees/sondages-presidentielle-2027.csv",
    "https://www.data.gouv.fr/fr/datasets/r/6b97e100-6031-42e0-9c93-aeb9dd49ef0d",
]

SCRIPT_DIR = Path(__file__).resolve().parent
DATA_FILE = SCRIPT_DIR / "data.json"
HTML_FILE = SCRIPT_DIR / "index.html"
ANALYSIS_FILE = SCRIPT_DIR / "analysis.json"

# Analyse automatique (API Mistral) : la clé est fournie par la variable
# d'environnement MISTRAL_API_KEY (GitHub Actions secret, jamais dans la page).
MISTRAL_API_URL = "https://api.mistral.ai/v1/chat/completions"
MISTRAL_MODEL = "mistral-medium-latest"
ANALYSIS_DAYS = 120          # fenêtre de données envoyées au modèle
ANALYSIS_MAX_CHARS = 12000   # garde-fou sur la taille du contexte envoyé

# Marqueurs du bloc de données embarquées dans index.html (voir ce fichier) :
# « /* __DATA__ */ ... /* __END_DATA__ */ » (utilisés par inject_into_html()).

HTTP_HEADERS = {"User-Agent": "sondages-2027-aggregator/1.0 (usage personnel)"}
HTTP_TIMEOUT = 60.0


# ------------------------------------------------------------------ utilitaires

def _to_int(value):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _to_float(value):
    try:
        return float(str(value).strip().replace(",", "."))
    except (TypeError, ValueError):
        return None


def log(message: str) -> None:
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {message}")


# ------------------------------------------------------------------ téléchargement

def download_csv() -> str:
    """Télécharge le CSV depuis la première source qui répond."""
    last_error: Exception | None = None
    for url in SOURCES:
        try:
            request = urllib.request.Request(url, headers=HTTP_HEADERS)
            with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as response:
                return response.read().decode("utf-8")
        except Exception as exc:  # noqa: BLE001 — on veut essayer le miroir ensuite
            last_error = exc
            log(f"! source indisponible : {url} ({exc})")
    raise RuntimeError(f"aucune source accessible (dernière erreur : {last_error})")


# ------------------------------------------------------------------ analyse du CSV

def parse_polls(csv_text: str) -> list[dict]:
    """Extrait les scores du premier tour, toutes hypothèses testées.

    Le CSV contient une ligne par (sondage, configuration, candidat) ; une
    même vague de sondage peut proposer plusieurs configurations au premier
    tour (listes de candidats différentes). On conserve chacune comme une
    entrée distincte, avec sa configuration et son drapeau « principale ».
    """
    reader = csv.DictReader(io.StringIO(csv_text))
    polls: dict[tuple[str, str], dict] = {}

    for row in reader:
        if row.get("tour") != "1":
            continue

        poll_id = row["sondage_id"]
        config = (row.get("configuration") or "1").strip() or "1"
        key = (poll_id, config)
        n = _to_int(row.get("echantillon_configuration")) or _to_int(row.get("echantillon"))
        poll = polls.setdefault(
            key,
            {
                "id": poll_id,
                "institut": row["institut"],
                "date": row["terrain_fin"],          # fin de terrain (AAAA-MM-JJ)
                "n": n,
                "configuration": int(config) if config.isdigit() else config,
                "principale": row.get("configuration_principale") == "1",
                "scores": [],                        # [candidat, parti, score]
            },
        )

        score = _to_float(row.get("score"))
        if score is None:
            continue
        if not [s for s in poll["scores"] if s[0] == row["candidat"]]:
            poll["scores"].append([row["candidat"], row.get("parti") or "", score])

    result = sorted(
        polls.values(),
        key=lambda p: (p["date"], str(p["configuration"])),
        reverse=True,
    )
    for poll in result:
        poll["scores"].sort(key=lambda s: -s[2])
    return result


def build_dataset(polls: list[dict]) -> dict:
    return {
        "updated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "nb_polls": len(polls),
        "license": "CC BY-SA 4.0 — Sondax, d'après Wikipédia",
        "polls": polls,
    }


# ------------------------------------------------------------------ analyse (API Mistral)

def _resume_pour_analyse(polls: list[dict]) -> str:
    """Construit un résumé compact des sondages pour le contexte du modèle."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=ANALYSIS_DAYS)).strftime("%Y-%m-%d")
    lignes: list[str] = []
    for poll in polls:                      # polls : triés du plus récent au plus ancien
        if poll["date"] < cutoff:
            break
        scores = ", ".join(
            f"{candidat} {score:g}%" for candidat, _, score in poll["scores"][:8])
        hypothese = "principale" if poll.get("principale") else f"variante {poll.get('configuration')}"
        lignes.append(f"{poll['institut']} (terrain jusqu'au {poll['date']}, "
                      f"n={poll['n'] if poll['n'] else '?'}, {hypothese}) : {scores}")
        if sum(len(l) for l in lignes) > ANALYSIS_MAX_CHARS:
            break
    return "\n".join(lignes)


def _loess(pts, frac=0.5, deg=1, grille=120):
    """Régression locale pondérée (même algorithme que la page : noyau tricube,
    polynôme local de degré `deg`, fenêtre de `frac` des points).

    pts : liste de (x, y, w) où x est en jours (ordre croissant), w le poids
    de fiabilité (∝ taille d'échantillon). Retourne deux listes (xs, ys) :
    la tendance évaluée sur une grille régulière.
    """
    if len(pts) < 2:
        return [p[0] for p in pts], [p[1] for p in pts]
    pts = sorted(pts)
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    ws = [p[2] for p in pts]
    n = len(pts)
    m = max(deg + 1, round(n * min(max(frac, 0.05), 1)))

    def resoudre(M, taille):
        for col in range(taille):
            piv = max(range(col, taille), key=lambda r: abs(M[r][col]))
            if abs(M[piv][col]) < 1e-12:
                return None
            M[col], M[piv] = M[piv], M[col]
            for r in range(col + 1, taille):
                f = M[r][col] / M[col][col]
                for k in range(col, taille + 1):
                    M[r][k] -= f * M[col][k]
        c = [0.0] * taille
        for r in range(taille - 1, -1, -1):
            s = M[r][taille] - sum(M[r][k] * c[k] for k in range(r + 1, taille))
            c[r] = s / M[r][r]
        return c

    gx, gy = [], []
    for g in range(grille + 1):
        x0 = xs[0] + (xs[-1] - xs[0]) * g / grille
        idx = sorted(range(n), key=lambda i: abs(xs[i] - x0))[:m]
        dmax = abs(xs[idx[-1]] - x0) or 1e-9
        S = [0.0] * (2 * deg + 1)
        T = [0.0] * (deg + 1)
        for i in idx:
            u = abs(xs[i] - x0) / dmax
            w = (1 - u ** 3) ** 3 * ws[i] if u < 1 else 0.0
            q = (xs[i] - x0) / dmax
            qp = 1.0
            for k in range(2 * deg + 1):
                S[k] += w * qp
                if k <= deg:
                    T[k] += w * qp * ys[i]
                qp *= q
        if deg == 0:
            y = T[0] / S[0] if S[0] else ys[idx[0]]
        else:
            M = [[S[r + c] for c in range(deg + 1)] + [T[r]] for r in range(deg + 1)]
            sol = resoudre(M, deg + 1)
            y = sol[0] if sol else (T[0] / S[0] if S[0] else ys[idx[0]])
        gx.append(x0)
        gy.append(max(0.0, y))
    return gx, gy


def _evaluer_tendance(gx, gy, x):
    """Valeur de la tendance à la date x (interpolation linéaire sur la grille)."""
    if x <= gx[0]:
        return gy[0]
    if x >= gx[-1]:
        return gy[-1]
    import bisect
    i = bisect.bisect_left(gx, x)
    if gx[i] == x:
        return gy[i]
    t = (x - gx[i - 1]) / (gx[i] - gx[i - 1])
    return gy[i - 1] + t * (gy[i] - gy[i - 1])


def _faits_verifies(polls: list[dict]) -> str:
    """Tendances LOESS calculées par le script (sans IA), mêmes réglages que la
    page (fenêtre 50 %, degré 1, pondération ∝ taille d'échantillon). Fournies
    au modèle comme données certaines, ordre et valeurs non négociables."""
    # candidats retenus comme sur la page : dernier score publié > 4 %
    # ET testé dans les 45 derniers jours
    dernier, dt, scores_par, premier = {}, {}, {}, {}
    for poll in polls:
        for nom, _, score in poll["scores"]:
            dernier[nom] = score
            dt[nom] = poll["date"]
            premier.setdefault(nom, poll["date"])   # polls triés du plus récent au plus ancien
            scores_par.setdefault(nom, []).append((poll["date"], score, poll.get("n")))
    if not dernier:
        return "Aucune donnée."
    fin = max(dt.values())
    from datetime import date as _date
    def en_jours(d): return (_date.fromisoformat(d) - _date.fromisoformat(fin)).days
    retenus = [n for n in dernier
               if dernier[n] > 4 and (date_fin_j := en_jours(dt[n])) >= -45]

    ns = sorted(p["n"] for p in polls if p["n"])
    med = ns[len(ns) // 2] if ns else 1
    t1 = 0   # date de référence (le jour le plus récent), le passé en négatif

    lignes = [f"Tendance LOESS (fenêtre 50 %, degré 1, pondérée par n) évaluée au {fin}."]
    rows = []
    for nom in retenus:
        pts = [(en_jours(d), s, (n or med) / med) for d, s, n in scores_par[nom]]
        if len(pts) < 6:            # historique trop court : tendance peu significative
            continue
        gx, gy = _loess(pts)
        actuel = _evaluer_tendance(gx, gy, t1)
        debut_obs = gx[0]
        # évolution : seulement sur les fenêtres réellement couvertes par les
        # observations du candidat (sinon le bord de grille « prolonge à plat »)
        deltas = []
        for jours in (30, 60, 90):
            if debut_obs <= t1 - jours:
                avant = _evaluer_tendance(gx, gy, t1 - jours)
                d = actuel - avant
                deltas.append(f"{'+' if d >= 0 else ''}{d:.1f} pt en {jours} j")
        if deltas:
            rows.append((actuel, f"  {nom} : tendance {actuel:.1f} %, "
                                 f"{' ; '.join(deltas)} (sondé depuis le {premier})"))
        else:
            rows.append((actuel, f"  {nom} : tendance {actuel:.1f} %, historique trop court "
                                 f"(sondé depuis le {premier}, pas d'évolution évaluable)"))
    for _, ligne in sorted(rows, reverse=True):
        lignes.append(ligne)
    if not rows:
        return "Aucun candidat n'a un historique suffisant pour une analyse de tendance."

    # divergence entre hypothèses à la date la plus récente (écart max-min)
    dmax = max(p["date"] for p in polls)
    fourchettes = {}
    for p in polls:
        if p["date"] == dmax:
            for nom, _, score in p["scores"]:
                if nom in retenus:
                    lo, hi = fourchettes.get(nom, (score, score))
                    fourchettes[nom] = (min(lo, score), max(hi, score))
    grandes = [(nom, hi - lo) for nom, (lo, hi) in fourchettes.items() if hi - lo >= 2]
    if grandes:
        grandes.sort(key=lambda e: -e[1])
        lignes.append("Divergences entre hypothèses à cette même date (écart max-min) :")
        lignes += [f"  {nom} : {ecart:g} points" for nom, ecart in grandes]
    return "\n".join(lignes)


PROMPT_ANALYSE = """Tu es analyste en sondages d'opinion. Tu rédiges une analyse en français,
grand public, d'environ 200 mots, à partir EXCLUSIVEMENT des données ci-dessous.

Règles impératives :
- L'analyse porte sur les TENDANCES LOESS (courbes lissées) complétés les scores bruts, qui
  fluctuent d'un sondage à l'autre. 
- Les « faits vérifiés » (valeurs de tendance, évolutions
  sur 30, 60 et 90 jours, divergences entre hypothèses) ont été calculés automatiquement
  avec exactement la même méthode que le graphique : ils sont exacts et non négociables.
  Reproduis leurs valeurs et leur ordre de classement à l'identique, sans jamais en inventer.
- N'invente aucun pourcentage, variation ou classement qui soit absent de ces faits.
- Les données brutes sont fournies pour le contexte (nombre de sondages, instituts,
  échantillons, variantes) ; ne cite pas leurs scores comme s'il s'agissait de tendances.
- Structure : 2 ou 3 paragraphes courts, sans jargon ; qui monte, qui baisse, qui tient,
  selon les tendances ; signale les divergences entre hypothèses ; ne conclus pas sur un
  vainqueur ; termine par un rappel bref qu'un sondage n'est pas une prédiction.
- Un candidat testé seulement récemment a un « historique trop court » : mentionne-le
  brièvement comme candidat récemment apparu, mais ne présente JAMAIS l'absence
  d'évolution calculable comme une « stabilité remarquable » ou une constance : ce n'est
  qu'un manque d'historique.
- Centre l'analyse sur les candidats qui ont un historique important (au moins 30 jours de tendance) ou qui ont une évolution notable ; ne consacre pas un
  paragraphe à un candidat sans mouvement.
- Verifie ton analyse en la confrontant à celle de la presse nationale francaise.

Faits vérifiés (tendances LOESS) :
{faits}

Données brutes (contexte) :
{donnees}"""


def generer_analyse(polls: list[dict]) -> dict | None:
    """Demande une analyse à l'API Mistral ; retourne None si clé absente ou échec."""
    api_key = os.environ.get("MISTRAL_API_KEY")
    if not api_key:
        log("! MISTRAL_API_KEY absente : analyse automatique ignorée")
        return None

    prompt = PROMPT_ANALYSE.format(faits=_faits_verifies(polls),
                                   donnees=_resume_pour_analyse(polls))
    request = urllib.request.Request(
        MISTRAL_API_URL,
        data=json.dumps({
            "model": MISTRAL_MODEL,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.2,
        }).encode("utf-8"),
        headers={"Authorization": f"Bearer {api_key}",
                 "Content-Type": "application/json", **HTTP_HEADERS},
    )
    try:
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as response:
            contenu = json.load(response)["choices"][0]["message"]["content"].strip()
    except Exception as exc:  # noqa: BLE001 — un échec d'analyse ne doit pas bloquer les données
        log(f"! échec de l'analyse Mistral : {exc}")
        return None

    return {
        "updated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "model": MISTRAL_MODEL,
        "analysis": contenu,
    }


def write_analysis_json(analysis: dict) -> None:
    payload = json.dumps(analysis, ensure_ascii=False)
    tmp = ANALYSIS_FILE.with_suffix(".json.tmp")
    tmp.write_text(payload, encoding="utf-8")
    tmp.replace(ANALYSIS_FILE)


# ------------------------------------------------------------------ publication

def write_data_json(dataset: dict) -> None:
    payload = json.dumps(dataset, ensure_ascii=False, separators=(",", ":"))
    tmp = DATA_FILE.with_suffix(".json.tmp")
    tmp.write_text(payload, encoding="utf-8")
    tmp.replace(DATA_FILE)          # écriture atomique : pas de fichier à moitié écrit


def inject_into_html(dataset: dict) -> bool:
    """Réécrit le bloc de données embarquées de index.html.

    La page HTML cherche d'abord `data.json` (servi par HTTP) ; sinon elle
    retombe sur ces données embarquées, ce qui la rend consultable directement
    en file:// même sans serveur.
    """
    if not HTML_FILE.exists():
        log("! index.html introuvable : réinjection ignorée")
        return False

    html = HTML_FILE.read_text(encoding="utf-8")
    start, end = "/* __DATA__ */", "/* __END_DATA__ */"
    i, j = html.find(start), html.find(end)
    if i < 0 or j < i:
        log("! marqueurs de données introuvables dans index.html")
        return False

    payload = "const FALLBACK_DATA = " + json.dumps(dataset, ensure_ascii=False) + ";"
    updated = html[: i + len(start)] + "\n" + payload + "\n" + html[j:]
    tmp = HTML_FILE.with_suffix(".html.tmp")
    tmp.write_text(updated, encoding="utf-8")
    tmp.replace(HTML_FILE)
    return True


# ------------------------------------------------------------------ orchestration

def refresh(inject: bool, skip_analysis: bool = False) -> bool:
    log("Téléchargement des sondages…")
    try:
        csv_text = download_csv()
        polls = parse_polls(csv_text)
        if not polls:
            raise ValueError("CSV reçu mais aucune ligne du premier tour extraite")
        dataset = build_dataset(polls)
    except Exception as exc:  # noqa: BLE001 — une seule stratégie : retenter plus tard
        log(f"! échec de la mise à jour : {exc}")
        log("  data.json existant conservé en l'état.")
        return False

    write_data_json(dataset)
    last = polls[0]
    log(f"OK — {len(polls)} hypothèses enregistrées dans {DATA_FILE.name} "
        f"(plus récent : {last['institut']}, terrain jusqu'au {last['date']})")

    if inject and inject_into_html(dataset):
        log(f"données réinjectées dans {HTML_FILE.name}")

    if not skip_analysis:
        analysis = generer_analyse(polls)
        if analysis:
            write_analysis_json(analysis)
            log("analyse automatique publiée dans analysis.json")
    return True


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Télécharge les sondages de la présidentielle 2027 et publie data.json."
    )
    parser.add_argument("--loop", action="store_true",
                        help="tourner en continu au lieu d'une seule exécution")
    parser.add_argument("--interval-days", type=float, default=7.0,
                        help="intervalle entre deux mises à jour, en jours (défaut : 7)")
    parser.add_argument("--inject", action="store_true",
                        help="réinjecter aussi les données dans index.html (mode file://)")
    parser.add_argument("--no-analysis", action="store_true",
                        help="ne pas appeler l'API Mistral (pas d'analyse automatique)")
    args = parser.parse_args()

    if not args.loop:
        sys.exit(0 if refresh(inject=args.inject, skip_analysis=args.no_analysis) else 1)

    interval_s = max(1.0, args.interval_days) * 86400.0
    while True:
        refresh(inject=args.inject, skip_analysis=args.no_analysis)   # erreurs journalisées, on retentera
        log(f"prochaine mise à jour dans {args.interval_days:g} jour(s)")
        time.sleep(interval_s)


if __name__ == "__main__":
    main()
