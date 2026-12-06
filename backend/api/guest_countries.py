"""Registre des pays du guide voyageur (V2-106, migration 055).

On ne VEND que là où l'on sait livrer un guide complet (décision d'André, 6/12). Un pays
est `open` (proposé et vendu), `validating` (en qualification, NON vendu) ou `closed`
(non vendu) ; un pays ABSENT du registre est `closed`.

Qui lit le registre :
  · l'API publique — `GET /api/guest-guides/countries` (codes `open` seuls) ; `/geocode`,
    `/neighborhoods` et `/checkout` refusent un pays non ouvert (`country_not_open`) AVANT
    tout appel externe et toute création de commande ;
  · l'exploitant — `ops/guest_countries.py`, la recette.

Qui NE le lit PAS (une commande payée est toujours honorée) : la génération
(`guest_guides.generate_guest_guide`, `fulfill_order_bg`), la reprise, le renvoi, le chien
de garde, `ops/make_guest_guide.py` (chemin des essais et du futur banc de qualification),
et le rendu des guides existants.

Chaque changement d'état passe par `set_status`, qui JOURNALISE (`guest_country_events`).
Origines : `ops`, `migration` ; prévues pour les missions suivantes : `qualification`
(banc de qualification) et `coupe-circuit`.
"""
from __future__ import annotations

import re

STATUSES = ("open", "validating", "closed")
ORIGINS = ("ops", "migration", "qualification", "coupe-circuit")
NOT_OPEN_CODE = "country_not_open"

_CODE = re.compile(r"^[A-Z]{2}$")


def normalize(code: str | None) -> str:
    """Code pays en majuscules, sans espaces (« es » → « ES »)."""
    return (code or "").strip().upper()


def valid_code(code: str | None) -> bool:
    return bool(_CODE.match(normalize(code)))


def status_of(conn, code: str | None) -> str:
    """État d'un pays ; un pays absent du registre est `closed`."""
    row = conn.execute("SELECT status FROM guest_countries WHERE country_code = %s",
                       (normalize(code),)).fetchone()
    if row is None:
        return "closed"
    return row["status"] if isinstance(row, dict) else row[0]


def is_open(conn, code: str | None) -> bool:
    return status_of(conn, code) == "open"


def open_codes(conn) -> list[str]:
    """Codes des pays OUVERTS, triés — rien d'autre (ni validation, ni notes)."""
    rows = conn.execute("SELECT country_code FROM guest_countries WHERE status = 'open' "
                        "ORDER BY country_code").fetchall()
    return [(r["country_code"] if isinstance(r, dict) else r[0]) for r in rows]


def not_open_detail() -> dict:
    """Corps d'erreur du refus (lisible par l'écran : `detail.code`)."""
    return {"code": NOT_OPEN_CODE,
            "message": "Le guide n'est pas encore disponible dans ce pays."}


def set_status(conn, code: str, status: str, *, origin: str, note: str | None = None,
               reason: str | None = None) -> dict:
    """Pose l'état d'un pays et JOURNALISE le changement. Renvoie
    `{"country_code", "old", "new", "changed"}`. `note` None = note inchangée. Un appel
    qui ne change ni l'état ni la note n'écrit rien. Ne committe pas."""
    cc = normalize(code)
    if not _CODE.match(cc):
        raise ValueError(f"code pays invalide : {code!r}")
    if status not in STATUSES:
        raise ValueError(f"état inconnu : {status!r} (attendu : {', '.join(STATUSES)})")
    if origin not in ORIGINS:
        raise ValueError(f"origine inconnue : {origin!r}")
    row = conn.execute("SELECT status, note FROM guest_countries WHERE country_code = %s "
                       "FOR UPDATE", (cc,)).fetchone()
    old = (row["status"] if isinstance(row, dict) else row[0]) if row else None
    old_note = (row["note"] if isinstance(row, dict) else row[1]) if row else None
    new_note = old_note if note is None else note
    if row is not None and old == status and new_note == old_note:
        return {"country_code": cc, "old": old, "new": status, "changed": False}
    conn.execute(
        """INSERT INTO guest_countries (country_code, status, note, updated_at)
           VALUES (%s, %s, %s, now())
           ON CONFLICT (country_code) DO UPDATE
              SET status = EXCLUDED.status, note = EXCLUDED.note, updated_at = now()""",
        (cc, status, new_note))
    conn.execute(
        """INSERT INTO guest_country_events (country_code, old_status, new_status,
                                             reason, origin)
           VALUES (%s, %s, %s, %s, %s)""",
        (cc, old, status, reason if reason is not None else note, origin))
    return {"country_code": cc, "old": old or "closed", "new": status, "changed": True}


def record_request(conn, *, country_code: str, place: str | None, email: str,
                   lang: str | None, ip: str | None) -> bool:
    """Enregistre une demande de pays. Une même adresse pour un même pays n'est
    enregistrée qu'une fois (casse de l'e-mail ignorée). Renvoie True si une ligne a été
    créée. Ne committe pas."""
    row = conn.execute(
        """INSERT INTO guest_country_requests (country_code, place, email, lang, ip)
           VALUES (%s, %s, %s, %s, %s)
           ON CONFLICT (country_code, lower(email)) DO NOTHING
           RETURNING id""",
        (normalize(country_code), place, email.strip(), lang, ip)).fetchone()
    return row is not None


def requests_from_ip_last_day(conn, ip: str) -> int:
    row = conn.execute(
        "SELECT count(*) AS n FROM guest_country_requests "
        "WHERE ip = %s AND created_at > now() - interval '24 hours'", (ip,)).fetchone()
    return int(row["n"] if isinstance(row, dict) else row[0])


def registry(conn) -> list[dict]:
    """Toutes les lignes du registre (exploitant), par état puis code."""
    rows = conn.execute(
        """SELECT country_code, status, note, updated_at FROM guest_countries
            ORDER BY CASE status WHEN 'open' THEN 0 WHEN 'validating' THEN 1 ELSE 2 END,
                     country_code""").fetchall()
    return [dict(r) for r in rows]


def requests_by_country(conn, days: int | None = None) -> list[dict]:
    """Demandes reçues par pays (les plus demandés d'abord) ; `days` borne la période."""
    where, params = "", ()
    if days is not None:
        where, params = "WHERE created_at > now() - make_interval(days => %s)", (days,)
    rows = conn.execute(
        f"""SELECT country_code, count(*) AS n, max(created_at) AS last_at
              FROM guest_country_requests {where}
             GROUP BY country_code ORDER BY n DESC, country_code""", params).fetchall()
    return [dict(r) for r in rows]
