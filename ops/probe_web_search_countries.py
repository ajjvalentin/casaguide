#!/usr/bin/env python3
"""Sondage des pays acceptés par la recherche web du fournisseur (V2-104).

Le fournisseur refuse certains codes pays dans `user_location.country` de l'outil de
recherche web (Irlande, 6/12 : « Country code IE is not supported ») et n'en publie pas
la liste. Ce script la MESURE : pour chaque code ISO 3166-1 alpha-2, UNE requête minimale
(même modèle, même version d'outil que les collectes ; prompt « réponds OK sans
chercher » ; `max_tokens` minimal ; `max_uses` 1), puis classe le pays :

  accepté   — la requête est passée ;
  refusé    — erreur 400 « Country code … is not supported » (`web_location.refused_country`) ;
  erreur    — toute autre erreur (429, 5xx, réseau, autre 400) : à retenter, JAMAIS
              classée « refusé ».

Le résultat est écrit là où la pipeline le lit (`CASAGUIDE_WEB_SEARCH_COUNTRIES_FILE`,
défaut `backend/var/web_search_countries.json`) : après un sondage, un pays refusé part
directement sans le champ, dès le premier appel ; un pays accepté efface un refus
antérieur. Le sondage ne remplace pas la relance à la volée de la pipeline (la liste du
fournisseur peut changer) : il évite seulement le premier refus.

    python ops/probe_web_search_countries.py            # À BLANC : nombre d'appels, coût max
    python ops/probe_web_search_countries.py --run      # sonde (reprend où il s'était arrêté)
    python ops/probe_web_search_countries.py --run --only IE,GB,FR
    python ops/probe_web_search_countries.py --run --restart   # tout re-sonder

Reprise : l'avancement est noté après CHAQUE pays dans `--state` (défaut
`backend/var/ops/web_search_probe.json`) ; `--run` saute les pays déjà classés
« accepté » ou « refusé » et retente ceux « en erreur ». Rythme : `--interval` secondes
entre deux appels (défaut 1,5) ; sur 429, attente (Retry-After, sinon 20 s) puis UN
nouvel essai, sinon « erreur ».

Appel de contrôle (`--run`, une fois) : la même requête avec `user_location` = commune
seule, sans pays — c'est la forme qu'envoie la pipeline pour un pays refusé. S'il est
refusé, poser `CASAGUIDE_WEB_SEARCH_KEEP_CITY=0` (la pipeline retire alors
`user_location` en entier).

La clé `ANTHROPIC_API_KEY` est lue dans l'environnement de l'application (`backend/.env`
via `opsenv`) ; elle n'est jamais affichée. Lancer avec l'utilisateur de l'application
(le fichier de mémoire doit rester inscriptible par le service) :
    sudo -u casaguide /opt/casaguide/.venv/bin/python \\
        /opt/casaguide/ops/probe_web_search_countries.py --run
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import sys
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))                     # ops/ (opsenv)
sys.path.insert(0, str(_HERE.parent / "backend"))  # backend/ (enrich.*)
import opsenv  # noqa: E402

# ISO 3166-1 alpha-2 (249 codes officiellement attribués). Ce n'est PAS une liste de
# pays acceptés : c'est l'univers à sonder.
ISO_ALPHA2 = (
    "AD AE AF AG AI AL AM AO AQ AR AS AT AU AW AX AZ BA BB BD BE BF BG BH BI BJ BL BM BN "
    "BO BQ BR BS BT BV BW BY BZ CA CC CD CF CG CH CI CK CL CM CN CO CR CU CV CW CX CY CZ "
    "DE DJ DK DM DO DZ EC EE EG EH ER ES ET FI FJ FK FM FO FR GA GB GD GE GF GG GH GI GL "
    "GM GN GP GQ GR GS GT GU GW GY HK HM HN HR HT HU ID IE IL IM IN IO IQ IR IS IT JE JM "
    "JO JP KE KG KH KI KM KN KP KR KW KY KZ LA LB LC LI LK LR LS LT LU LV LY MA MC MD ME "
    "MF MG MH MK ML MM MN MO MP MQ MR MS MT MU MV MW MX MY MZ NA NC NE NF NG NI NL NO NP "
    "NR NU NZ OM PA PE PF PG PH PK PL PM PN PR PS PT PW PY QA RE RO RS RU RW SA SB SC SD "
    "SE SG SH SI SJ SK SL SM SN SO SR SS ST SV SX SY SZ TC TD TF TG TH TJ TK TL TM TN TO "
    "TR TT TV TW TZ UA UG UM US UY UZ VA VC VE VG VI VN VU WF WS YE YT ZA ZM ZW").split()

PROMPT = ("Réponds uniquement par le mot OK. N'utilise aucun outil et ne fais aucune "
          "recherche.")
MAX_TOKENS = 5          # trop court pour émettre un appel d'outil : aucune recherche payée
# Plafond d'ENTRÉE retenu pour le coût MAXIMAL affiché à blanc (prompt + définition de
# l'outil de recherche ; la mesure réelle est affichée à la fin).
EST_MAX_INPUT_TOKENS = 3000
CONTROL_CITY = "Dublin"
RATE_LIMIT_WAIT_S = 20.0

ACCEPTED, REFUSED, ERROR = "accepted", "refused", "error"


def _now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def default_state_path() -> Path:
    return _HERE.parent / "backend" / "var" / "ops" / "web_search_probe.json"


def load_state(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data.get("countries"), dict):
            return data
    except (OSError, ValueError):
        pass
    return {"countries": {}, "cost_cts": 0.0}


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(state, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def tool_for(country: str | None, city: str | None = None) -> dict:
    """L'outil tel que l'envoient les collectes (même type, même nom), `max_uses` 1."""
    from enrich import claude_enrich  # noqa: PLC0415
    loc: dict = {"type": "approximate"}
    if country:
        loc["country"] = country
    if city:
        loc["city"] = city
    return {"type": claude_enrich.WEB_SEARCH_TOOL_TYPE, "name": "web_search",
            "max_uses": 1, "user_location": loc}


def cost_cts(usage) -> float:
    from enrich import claude_enrich  # noqa: PLC0415
    from enrich.settings import settings  # noqa: PLC0415
    inp = getattr(usage, "input_tokens", 0) or 0
    out = getattr(usage, "output_tokens", 0) or 0
    stu = getattr(usage, "server_tool_use", None)
    searches = (getattr(stu, "web_search_requests", 0) or 0) if stu is not None else 0
    pi, po = settings.model_prices_usd.get(settings.anthropic_model, (3.0, 15.0))
    usd = inp / 1e6 * pi + out / 1e6 * po + searches * claude_enrich._WEB_SEARCH_USD_PER_REQUEST
    return round(usd * settings.usd_to_eur * 100, 4)


def max_cost_cts_per_call() -> float:
    from enrich.settings import settings  # noqa: PLC0415
    pi, po = settings.model_prices_usd.get(settings.anthropic_model, (3.0, 15.0))
    usd = EST_MAX_INPUT_TOKENS / 1e6 * pi + MAX_TOKENS / 1e6 * po
    return round(usd * settings.usd_to_eur * 100, 4)


def probe_one(client, tool: dict, *, sleep=time.sleep) -> tuple[str, str | None, float]:
    """Une requête → (classement, détail court, coût en centimes). Un 429 : attente puis
    UN nouvel essai ; persistant → « erreur ». Jamais d'exception."""
    from enrich import parallel, web_location  # noqa: PLC0415
    from enrich.settings import settings  # noqa: PLC0415
    for attempt in (1, 2):
        try:
            msg = client.messages.create(
                model=settings.anthropic_model, max_tokens=MAX_TOKENS,
                messages=[{"role": "user", "content": PROMPT}], tools=[tool])
            return ACCEPTED, None, cost_cts(msg.usage)
        except Exception as exc:  # noqa: BLE001 — classé, jamais propagé
            cc = web_location.refused_country(exc)
            if cc is not None:
                return REFUSED, f"Country code {cc} is not supported", 0.0
            status = parallel._status(exc)
            if status == 429 and attempt == 1:
                wait = parallel._retry_after_s(exc)
                sleep(RATE_LIMIT_WAIT_S if wait is None else min(wait, 120.0))
                continue
            detail = f"{type(exc).__name__}" + (f" {status}" if status else "")
            return ERROR, detail, 0.0
    return ERROR, "429", 0.0


def run_probe(client, codes: list[str], *, state_path: Path, interval: float,
              restart: bool = False, sleep=time.sleep, control: bool = True,
              out=print) -> dict:
    """Sonde `codes` (reprise via `state_path`), écrit la mémoire des refus, rend l'état."""
    from enrich import web_location  # noqa: PLC0415
    state = {"countries": {}, "cost_cts": 0.0} if restart else load_state(state_path)
    state.setdefault("started_at", _now_iso())
    todo = [c for c in codes
            if (state["countries"].get(c) or {}).get("status") not in (ACCEPTED, REFUSED)]
    out(f"{len(todo)} pays à sonder ({len(codes) - len(todo)} déjà classés).")
    first = True
    for cc in todo:
        if not first and interval > 0:
            sleep(interval)
        first = False
        status, detail, cost = probe_one(client, tool_for(cc), sleep=sleep)
        state["countries"][cc] = {"status": status, "at": _now_iso(),
                                  **({"detail": detail} if detail else {})}
        state["cost_cts"] = round(float(state.get("cost_cts") or 0) + cost, 4)
        if status in (ACCEPTED, REFUSED):
            web_location.remember(cc, status, source="probe")
        save_state(state_path, state)
        out(f"  {cc} : {status}" + (f" ({detail})" if detail else ""))
    if control and not state.get("control"):
        if interval > 0 and todo:
            sleep(interval)
        status, detail, cost = probe_one(client, tool_for(None, CONTROL_CITY), sleep=sleep)
        state["control"] = {"user_location": f"commune seule ({CONTROL_CITY})",
                            "status": status, "at": _now_iso(),
                            **({"detail": detail} if detail else {})}
        state["cost_cts"] = round(float(state.get("cost_cts") or 0) + cost, 4)
        save_state(state_path, state)
    state["finished_at"] = _now_iso()
    save_state(state_path, state)
    return state


def summarize(state: dict, out=print) -> None:
    by = {ACCEPTED: [], REFUSED: [], ERROR: []}
    for cc, e in sorted(state["countries"].items()):
        by.setdefault(e.get("status"), []).append(cc)
    out(f"\nAcceptés : {len(by[ACCEPTED])}")
    out(f"Refusés  : {len(by[REFUSED])}" + (" — " + " ".join(by[REFUSED]) if by[REFUSED] else ""))
    out(f"En erreur (à retenter, relancer --run) : {len(by[ERROR])}"
        + (" — " + " ".join(by[ERROR]) if by[ERROR] else ""))
    ctl = state.get("control")
    if ctl:
        out(f"Contrôle « commune seule, sans pays » : {ctl['status']}"
            + (f" ({ctl.get('detail')})" if ctl.get("detail") else "")
            + ("" if ctl["status"] != REFUSED else
               " → poser CASAGUIDE_WEB_SEARCH_KEEP_CITY=0"))
    out(f"Coût réel : {float(state.get('cost_cts') or 0):.2f} ct")


def main(argv: list[str] | None = None, *, client=None, sleep=time.sleep) -> int:
    ap = argparse.ArgumentParser(
        description="Sonde les pays acceptés par la recherche web du fournisseur (V2-104).")
    ap.add_argument("--run", action="store_true", help="sonder (sinon À BLANC)")
    ap.add_argument("--only", default=None, help="liste de codes séparés par des virgules")
    ap.add_argument("--restart", action="store_true", help="ignorer l'avancement noté")
    ap.add_argument("--interval", type=float, default=1.5,
                    help="secondes entre deux appels (défaut 1,5)")
    ap.add_argument("--state", default=None, help="fichier d'avancement (reprise)")
    ap.add_argument("--env-file", default=None)
    args = ap.parse_args(argv)
    opsenv.load_env(args.env_file)

    from enrich.settings import settings  # noqa: PLC0415 — après le .env
    codes = ([c.strip().upper() for c in args.only.split(",") if c.strip()]
             if args.only else list(ISO_ALPHA2))
    state_path = Path(args.state) if args.state else default_state_path()
    already = load_state(state_path) if not args.restart else {"countries": {}}
    todo = [c for c in codes
            if (already["countries"].get(c) or {}).get("status") not in (ACCEPTED, REFUSED)]
    n_calls = len(todo) + (0 if already.get("control") else 1)
    per = max_cost_cts_per_call()
    print(f"Modèle {settings.anthropic_model}, outil web_search, max_tokens {MAX_TOKENS}, "
          f"max_uses 1.")
    print(f"{n_calls} appel(s) à faire ({len(todo)} pays + contrôle), "
          f"coût maximal estimé {n_calls * per:.1f} ct ({per:.2f} ct/appel au plus ; "
          f"un refus ne coûte rien), durée ≈ {n_calls * (args.interval + 1.5) / 60:.0f} min.")
    print(f"Mémoire des refus : {settings.web_search_countries_file}")
    if not args.run:
        print("À BLANC : aucun appel, rien d'écrit. Ajouter --run pour sonder.")
        return 0
    if client is None:
        key = os.environ.get("ANTHROPIC_API_KEY") or ""
        if not key or key.startswith("sk-ant-placeholder") or key == "placeholder":
            print("✖ ANTHROPIC_API_KEY absente de l'environnement de l'application.",
                  file=sys.stderr)
            return 2
        import anthropic  # noqa: PLC0415
        client = anthropic.Anthropic(api_key=key, max_retries=0)
    try:
        state = run_probe(client, codes, state_path=state_path, interval=args.interval,
                          restart=args.restart, sleep=sleep)
    except KeyboardInterrupt:
        print("\nInterrompu — l'avancement est noté, relancer --run pour reprendre.")
        return 130
    summarize(state)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
