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

    # Libellés des hypothèses : chaque variante est décrite par son écart avec
    # l'hypothèse principale du même sondage (candidats entrés / sortis de la
    # liste testée). Ce libellé est stocké dans data.json (champ « label ») et
    # affiché tel quel par les pages ; la principale n'en a pas besoin.
    par_sondage: dict[str, list[dict]] = {}
    for poll in result:
        par_sondage.setdefault(poll["id"], []).append(poll)
    for groupe in par_sondage.values():
        ref = next((p for p in groupe if p.get("principale")), None)
        for poll in groupe:
            poll["label"] = ""
            if poll is ref or ref is None:
                continue
            noms_ref = {c[0] for c in ref["scores"]}
            noms = {c[0] for c in poll["scores"]}
            entrees = sorted(noms - noms_ref)
            sorties = sorted(noms_ref - noms)
            parties = []
            if entrees:
                parties.append("avec " + ", ".join(entrees[:2])
                               + (f" (+{len(entrees) - 2})" if len(entrees) > 2 else ""))
            if sorties:
                parties.append("sans " + ", ".join(sorties[:2])
                               + (f" (+{len(sorties) - 2})" if len(sorties) > 2 else ""))
            if parties:
                poll["label"] = " · ".join(parties)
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


def _faits_verifies(polls: list[dict]) -> str:
    """Classement et évolution calculés par le script (sans IA), fournis au
    modèle comme données certaines pour empêcher toute inversion ou invention."""
    # hypothèse principale la plus récente
    ref = next((p for p in polls if p.get("principale")), None)
    if not ref:
        ref = polls[0]
    lignes = [f"Hypothèse de référence : {ref['institut']}, terrain jusqu'au {ref['date']}."]
    lignes.append("Classement vérifié (ordre strict, du premier au dernier) :")
    lignes += [f"  {i}. {c[0]} ({c[2]:g} %)" for i, c in enumerate(ref["scores"], 1)]

    # évolution sur ~30 jours : comparaison avec l'hypothèse principale la plus
    # proche d'il y a 30 jours
    cible = (datetime.fromisoformat(ref["date"]) - timedelta(days=30)).strftime("%Y-%m-%d")
    ancien = next((p for p in polls if p.get("principale") and p["date"] <= cible), None)
    if ancien:
        lignes.append(f"Comparaison avec {ancien['institut']} (terrain jusqu'au {ancien['date']}) :")
        avant = {c[0]: c[2] for c in ancien["scores"]}
        deltas = []
        for c in ref["scores"]:
            if c[0] in avant:
                deltas.append((c[2] - avant[c[0]], c[0], avant[c[0]], c[2]))
        for d, nom, a, b in sorted(deltas, reverse=True):
            lignes.append(f"  {nom} : {a:g} % -> {b:g} % ({'+' if d >= 0 else ''}{d:.1f} point{'s' if abs(d) > 1 else ''})")
        sortis = sorted(set(avant) - {c[0] for c in ref["scores"]})
        if sortis:
            lignes.append("  Candidats testés alors mais plus dans l'hypothèse de référence : "
                          + ", ".join(sortis))
    return "\n".join(lignes)


PROMPT_ANALYSE = """Tu es analyste en sondages d'opinion. Tu rédiges une analyse en français,
grand public, d'environ 500 mots, à partir EXCLUSIVEMENT des données ci-dessous, puis tu
la traduis en anglais. Tu réponds UNIQUEMENT avec un objet JSON valide, sans aucun texte
autour, de la forme exacte :
{{"fr": "<analyse en français>", "en": "<traduction anglaise>"}}

Règles impératives :
- Les « faits vérifiés » (classement, pourcentages, évolutions) ont été calculés automatiquement
  à partir des données : ils sont exacts et non négociables. Reproduis leurs chiffres et leur
  ordre à l'identique, sans jamais les réinterpréter ni en inventer d'autres.
- Les données brutes contiennent plusieurs hypothèses d'un même sondage : ne les compare
  qu'en le signalant explicitement (variantes, listes de candidats différentes).
- Tendances de fond, mouvements récents, divergences entre instituts : 2 ou 3 paragraphes
  courts, sans jargon, sans conclure sur un vainqueur, avec en fin un rappel bref qu'un
  sondage n'est pas une prédiction.
- Texte brut dans les deux champs : pas de markdown, pas de titres, pas d'astérisques ni
  de gras, pas de listes à puces. Sépare les paragraphes par \n\n (échappé dans le JSON).
- La traduction anglaise doit être fidèle : mêmes faits, mêmes chiffres, même ordre.

Faits vérifiés :
{faits}

Données brutes :
{donnees}"""


def _extraire_json(contenu: str) -> dict:
    """Extrait l'objet {"fr": ..., "en": ...} de la réponse du modèle, en tolérant
    un éventuel habillage (bloc de code, texte autour)."""
    contenu = contenu.strip()
    if contenu.startswith("```"):
        contenu = contenu.strip("` \n")
        if contenu.startswith("json"):
            contenu = contenu[4:].strip()
    debut, fin = contenu.find("{"), contenu.rfind("}")
    if debut == -1 or fin <= debut:
        raise ValueError("pas d'objet JSON dans la réponse")
    obj = json.loads(contenu[debut:fin + 1])
    if not isinstance(obj, dict) or "fr" not in obj or "en" not in obj:
        raise ValueError("clés 'fr'/'en' absentes")
    return obj


def generer_analyse(polls: list[dict]) -> dict | None:
    """Demande une analyse bilingue (un seul appel) ; None si clé absente ou échec."""
    api_key = os.environ.get("MISTRAL_API_KEY")
    if not api_key:
        log("! MISTRAL_API_KEY absente : analyse automatique ignorée")
        return None

    try:
        prompt = PROMPT_ANALYSE.format(faits=_faits_verifies(polls),
                                       donnees=_resume_pour_analyse(polls))
    except Exception as exc:  # noqa: BLE001 — un prompt invalide ne doit pas bloquer les données
        log(f"! échec de la construction du prompt : {exc}")
        return None
    bilingue = None
    for payload in ({"response_format": {"type": "json_object"}}, {}):
        # on tente d'abord le mode JSON natif de l'API ; en cas de refus
        # (modèle ou endpoint sans support), on retente sans ce champ
        request = urllib.request.Request(
            MISTRAL_API_URL,
            data=json.dumps({
                "model": MISTRAL_MODEL,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0.2,
                **payload,
            }).encode("utf-8"),
            headers={"Authorization": f"Bearer {api_key}",
                     "Content-Type": "application/json", **HTTP_HEADERS},
        )
        try:
            with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as response:
                contenu = json.load(response)["choices"][0]["message"]["content"].strip()
            bilingue = _extraire_json(contenu)
            if not bilingue.get("fr") or not bilingue.get("en"):
                raise ValueError("champs vides")
            break
        except Exception as exc:  # noqa: BLE001 — un échec d'analyse ne doit pas bloquer les données
            log(f"! échec de l'analyse Mistral : {exc}")
    if bilingue is None:
        return None

    return {
        "updated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "model": MISTRAL_MODEL,
        "analysis": bilingue["fr"],
        "analysis_en": bilingue["en"],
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

    La page HTML cherche d'abord `data.json`
 (servi par HTTP) ; sinon elle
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