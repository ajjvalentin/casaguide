"""V2-98b — `ops/fix_implausible_phones.py` contre la VRAIE base (schéma + déclencheur
du journal) : retrait des seuls numéros réellement faux, restauration des numéros que
V2-98 a vidés à tort sur des fiches remoissonnées, journal `system`, idempotence."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from tests.test_journal import _changes, _poi, conn, prop  # noqa: F401 — fixtures

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture()
def fix():
    spec = importlib.util.spec_from_file_location(
        "fix_implausible_phones", ROOT / "ops" / "fix_implausible_phones.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _mine(rows, pid):
    return {str(r["id"]): r for r in rows if str(r["property_id"]) == pid}


def _phone(conn, poi):  # noqa: F811
    return conn.execute("SELECT phone, completion_meta FROM pois WHERE id = %s",
                        (poi,)).fetchone()


@pytest.mark.parametrize("number", ["+41 21 644 44 44", "0900-8844", "+41 848 888 888",
                                    "0848 888 888", "+34932273900 x9648",
                                    "+628999999123"])
def test_frozen_v298_rule_refused_the_real_numbers(fix, number):
    """La copie figée de V2-98 reproduit le constat de production (preuve de cause)."""
    assert fix._v298_refused(number, "ES")


def test_frozen_v298_rule_accepted_ordinary_numbers(fix):
    assert not fix._v298_refused("+34 965 320 584", "ES")
    assert fix._v298_refused("+34966123456", "ES")


def test_fix_withdraws_only_fake_and_restores_wrongly_emptied(conn, prop, fix):  # noqa: F811
    meta = lambda v: json.dumps({"_phone_rejected": v})          # noqa: E731
    # Volet 1 — retrait
    fake = _poi(conn, prop, category_code="cafe", name="Coffe del mar",
                phone="+34966123456")
    police = _poi(conn, prop, category_code="police", name="Police",
                  phone="+34966123456")                            # urgence : jamais
    real = _poi(conn, prop, category_code="post_office", name="La Poste",
                phone="0848 888 888")                              # vrai : gardé
    # Volet 2 — restauration (fiches « suggested » remoissonnées par V2-98)
    lost_meta = _poi(conn, prop, status="suggested", category_code="police",
                     name="Police cantonale vaudoise", phone=None)
    conn.execute("UPDATE pois SET completion_meta = %s WHERE id = %s",
                 (meta("+41 21 644 44 44"), lost_meta))
    lost_tags = _poi(conn, prop, status="suggested", category_code="post_office",
                     name="La Poste", phone=None)
    conn.execute("UPDATE pois SET source_tags = %s WHERE id = %s",
                 (json.dumps({"phone": "0848 888 888"}), lost_tags))
    still_fake = _poi(conn, prop, status="suggested", category_code="cafe",
                      name="Coffe del mar bis", phone=None)
    conn.execute("UPDATE pois SET completion_meta = %s WHERE id = %s",
                 (meta("+34966123456"), still_fake))
    other_cause = _poi(conn, prop, status="suggested", category_code="cafe",
                       name="Vidé pour une autre raison", phone=None)
    conn.execute("UPDATE pois SET source_tags = %s WHERE id = %s",
                 (json.dumps({"phone": "+34 965 320 584"}), other_cause))
    human = _poi(conn, prop, category_code="cafe", name="Vidé par le propriétaire",
                 phone=None)
    conn.execute("UPDATE pois SET completion_meta = %s, human_fields = '{phone}' "
                 "WHERE id = %s", (meta("+41 21 644 44 44"), human))
    rejected = _poi(conn, prop, status="rejected", category_code="cafe",
                    name="Rejetée", phone=None)
    conn.execute("UPDATE pois SET completion_meta = %s WHERE id = %s",
                 (meta("+41 21 644 44 44"), rejected))
    conn.commit()

    rows = list(_mine(fix.find_implausible(conn), prop).values())
    lost = list(_mine(fix.find_lost(conn), prop).values())
    assert {str(r["id"]) for r in rows} == {fake}
    assert {str(r["id"]): (r["restore"], r["from"]) for r in lost} == {
        lost_meta: ("+41 21 644 44 44", "_phone_rejected"),
        lost_tags: ("0848 888 888", "source_tags")}

    before = len(_changes(conn, prop))
    n, m, batch = fix.apply(conn, rows, lost)
    conn.commit()
    assert (n, m) == (1, 2)
    assert _phone(conn, fake)["phone"] is None
    assert _phone(conn, fake)["completion_meta"]["_phone_rejected"] == "+34966123456"
    assert _phone(conn, police)["phone"] == "+34966123456"
    assert _phone(conn, real)["phone"] == "0848 888 888"
    assert _phone(conn, lost_meta)["phone"] == "+41 21 644 44 44"
    assert "_phone_rejected" not in (_phone(conn, lost_meta)["completion_meta"] or {})
    assert _phone(conn, lost_tags)["phone"] == "0848 888 888"
    for untouched in (still_fake, other_cause, human, rejected):
        assert _phone(conn, untouched)["phone"] is None
    # Journal : la fiche RETENUE modifiée l'est sous l'auteur `system`, dans le lot.
    new = _changes(conn, prop)[before:]
    assert [(c["field"], c["actor"], str(c["batch_id"])) for c in new] == [
        ("phone", "system", batch)]
    # Idempotent.
    assert not _mine(fix.find_implausible(conn), prop)
    assert not _mine(fix.find_lost(conn), prop)


def test_fix_source_tags_window(conn, prop, fix):  # noqa: F811
    """La reprise depuis `source_tags` ne vaut que pour une fiche touchée depuis le
    déploiement de V2-98 (`--since`)."""
    poi = _poi(conn, prop, status="suggested", category_code="post_office",
               name="La Poste", phone=None)
    conn.execute("UPDATE pois SET source_tags = %s WHERE id = %s",
                 (json.dumps({"contact:phone": "+41 848 888 888"}), poi))
    conn.commit()
    assert poi in _mine(fix.find_lost(conn), prop)
    assert poi not in _mine(fix.find_lost(conn, since="2999-01-01T00:00:00+00:00"), prop)
