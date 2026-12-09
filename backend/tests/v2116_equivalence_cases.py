"""Banc d'ÉQUIVALENCE V2-116 — passes à adresse, second recours COUPÉ.

Exécuté tel quel sur le code de `c47a0b7` (avant V2-116) pour produire
`fixtures/v2116_equivalence_c47a0b7.json`, puis par `test_geocode_fallback_v2116.py` sur le
code courant : les positions, motifs ET requêtes Nominatim doivent être identiques quand
`CASAGUIDE_GEOCODE_FALLBACK` est vide. N'emploie que des signatures qui existaient en
`c47a0b7` (marchés, lieux web — estancos, boutiques de tabac, commerces de village —,
activités ; les loueurs changent PAR CONSTRUCTION, partie B, et sont testés à part).

Nominatim est simulé par un `httpx.MockTransport` qui répond selon la rue demandée
(précis proche, précis lointain, ville, autre commune, rien) ; toute autre requête est
consignée (elle ne doit pas exister quand le second recours est coupé).

Régénérer (seulement si le comportement d'AVANT change, jamais pour faire passer) :
    git worktree add /tmp/base c47a0b7
    cd /tmp/base/backend && python3 <ce fichier> > fixtures/v2116_equivalence_c47a0b7.json
"""
from __future__ import annotations

import json
import sys
from urllib.parse import parse_qsl

import httpx

ORIGIN = (38.6666181, 0.0794460)                 # Ferrando, Benissa (relevé V2-115)
PROP = {"id": None, "city": "Benissa", "country_code": "ES", "lat": ORIGIN[0],
        "lon": ORIGIN[1], "place_label": "Benissa", "official_commune": "Benissa"}


def _hit(lat, lon, typ, cat, rank, town="Benissa"):
    return [{"lat": str(lat), "lon": str(lon), "type": typ, "category": cat,
             "place_rank": rank, "display_name": f"{typ}, {town}",
             "address": {"town": town, "postcode": "03720"}}]


def nominatim_answer(params: dict) -> list:
    """Réponse simulée, fonction de la rue (ou de `q`)."""
    text = (params.get("street") or params.get("q") or "").lower()
    if text in ("benissa", "03720 benissa"):
        return _hit(38.7146, 0.0496, "town", "place", 16)          # centre, ~6 km
    if "mayor" in text:
        return _hit(38.6700, 0.0800, "house", "building", 30)      # précis, ~0,4 km
    if "rambla" in text:
        return _hit(38.6680, 0.0790, "residential", "highway", 26)  # rue, ~0,2 km
    if "lejos" in text:
        return _hit(39.0300, 0.0800, "house", "building", 30)      # précis, ~40 km
    if "medio" in text:
        return _hit(38.7400, 0.0800, "house", "building", 30)      # précis, ~8 km
    if "ciudad" in text:
        return _hit(38.6690, 0.0810, "village", "place", 16)       # « city », proche
    if "otra" in text:
        return _hit(38.6700, 0.0810, "house", "building", 30, town="Teulada")
    return []


def make_client(log: list) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        params = dict(parse_qsl(request.url.query.decode()))
        host = request.url.host
        log.append({"host": host, "path": request.url.path,
                    "params": {k: v for k, v in sorted(params.items())
                               if k not in ("format", "limit", "addressdetails",
                                            "countrycodes")}})
        if "nominatim" in host:
            return httpx.Response(200, json=nominatim_answer(params))
        return httpx.Response(200, json=[])
    return httpx.Client(transport=httpx.MockTransport(handler))


ADDRESSES = [
    "Calle Mayor 5, 03720 Benissa",
    "Calle Rambla 3, 03720 Benissa",
    "Calle Lejos 9, 03720 Benissa",
    "Calle Medio 4, 03720 Benissa",
    "Calle Ciudad 2, 03720 Benissa",
    "Calle Otra 7, 03720 Benissa",
    "Calle Nada 1, 03720 Benissa",
    "12 Calle Nada, 03720 Benissa",
    "Partida Pla 22, Benissa",
    "Urbanización El Tosalet, Benissa",
    "",
]


def run_cases() -> list[dict]:
    from enrich import geocode, pipeline
    from enrich.settings import settings
    settings.nominatim_min_interval_s = 0
    out: list[dict] = []
    for addr in ADDRESSES:
        variants = [
            ("market", {}),
            ("web_place", {"allow_centre_fallback": False}),                  # estancos
            ("web_place", {"allow_centre_fallback": False, "max_home_m": 30000}),  # tabac
            ("web_place", {"allow_centre_fallback": True}),                   # commerces
            ("activity", {}),
        ]
        for kind, kw in variants:
            log: list = []
            client = make_client(log)
            prop = dict(PROP)
            with geocode.request_cache():
                if kind == "market":
                    res = list(pipeline._resolve_market_position(
                        {"name": "M", "address": addr}, prop, client))
                    why = None
                elif kind == "web_place":
                    centre = pipeline._commune_center(prop, client)
                    why = []
                    res = pipeline._geocode_local_commerce(
                        {"place_address": addr}, prop, centre, client, ORIGIN, why=why,
                        **kw)
                    res = list(res) if res else None
                else:
                    why = None
                    res = pipeline._position_activity(
                        {"activity": "A", "place_name": "Sitio", "place_city": "Benissa",
                         "place_address": addr}, [], prop, ORIGIN, client, osm_places=None)
                    res = list(res) if res else None
            client.close()
            out.append({"address": addr, "kind": kind, "kw": kw, "result": res,
                        "why": why, "requests": log})
    return out


if __name__ == "__main__":
    json.dump({"_provenance": "tests/v2116_equivalence_cases.py exécuté sur c47a0b7 "
                              "(avant V2-116), second recours inexistant",
               "cases": run_cases()}, sys.stdout, ensure_ascii=False, indent=1,
              default=str)
