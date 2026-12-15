"""V2-118b — réglage à 0 : un guide complet fabriqué comme à `841ed84`, à l'octet près.

Le fichier de référence `fixtures/phone_repair_off_841ed84.json` a été ÉCRIT par CE test
lancé sur l'arbre de `841ed84` (`DUMP_PHONE_REPAIR_GOLDEN=1`, copie extraite du commit) :
guide voyageur ET guide de logement, monde de `test_web_ahead` (base réelle, API géo
simulées, IA bouchonnée), collectes une par une. Ce qui est comparé : fiches (téléphone
compris), faits de secteur, picks, lignes `api_costs` par opération, journal `steps`
ENTIER hors durées. La date du jour est neutralisée (`<today>`).

Ce module n'importe PAS `enrich.phone_repair` : il doit tourner tel quel sur `841ed84`.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # racine backend/

from enrich.settings import settings  # noqa: E402
from tests.test_pipeline import http_client  # noqa: E402,F401 — fixture
from tests.test_web_ahead import (FakeAI, _prop, _run, _snapshot, _wipe,  # noqa: E402
                                  world)  # noqa: F401 — fixture

GOLDEN = Path(__file__).parent / "fixtures" / "phone_repair_off_841ed84.json"


def _neutral(v):
    today = dt.date.today().isoformat()
    s = json.dumps(v, ensure_ascii=False, sort_keys=True, default=str)
    return json.loads(s.replace(today, "<today>"))


def _guide(world, http_client, guest: bool) -> dict:
    _wipe()
    pid = _prop(world, guest)
    res = _run(pid, FakeAI(), http_client, guest=guest)
    snap = _snapshot(pid, res["job_id"])
    snap["costs"] = dict(sorted(snap["costs"].items()))
    return _neutral(snap)


@pytest.mark.parametrize("guest", [True, False], ids=["voyageur", "logement"])
def test_setting_off_same_guide_as_841ed84(world, http_client, monkeypatch, guest):
    assert not getattr(settings, "phone_repair_enabled", False)
    assert not getattr(settings, "dead_links_enabled", False)
    monkeypatch.setattr(settings, "web_parallel", 1)
    snap = _guide(world, http_client, guest)
    key = "voyageur" if guest else "logement"
    if os.getenv("DUMP_PHONE_REPAIR_GOLDEN"):
        data = json.loads(GOLDEN.read_text()) if GOLDEN.exists() else {}
        data[key] = snap
        GOLDEN.parent.mkdir(parents=True, exist_ok=True)
        GOLDEN.write_text(json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True))
        pytest.skip("référence écrite")
    ref = json.loads(GOLDEN.read_text())[key]
    for part in ("pois", "facts", "picks", "costs", "steps"):
        assert snap[part] == ref[part], part
    assert "phone_repair" not in snap["steps"]
