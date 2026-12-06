-- V2-106 : REGISTRE DES PAYS du guide voyageur — on ne vend que là où l'on sait livrer.
--
-- Décision d'André (6/12) : tant qu'un guide complet ne peut pas être livré dans un pays,
-- ce pays n'est pas proposé. Granularité : le pays.
--
--   guest_countries         l'état d'un pays : `open` (vendu), `validating` (en cours de
--                           qualification, NON vendu), `closed` (non vendu). Un pays ABSENT
--                           de la table est `closed`.
--   guest_country_events    le journal de chaque changement (date, ancien → nouvel état,
--                           motif, origine). Origines prévues : `ops` (ops/guest_countries.py),
--                           `migration` (ci-dessous), et pour les missions suivantes
--                           `qualification` (banc de qualification) et `coupe-circuit`.
--   guest_country_requests  « Mon pays n'est pas dans la liste » : pays, lieu, e-mail, langue,
--                           date (+ IP, pour la limite anti-abus). Une adresse e-mail n'est
--                           enregistrée qu'UNE fois par pays (index unique).
--
-- Pays ouverts au départ : ES et CH.
--
-- Rejouable (deploy.sh rejoue tout) : tables et index « IF NOT EXISTS », contraintes à
-- liste posées À LA CRÉATION seulement (jamais recréées). L'inscription de ES et CH n'a
-- lieu qu'UNE fois par pays — tant qu'aucun événement d'origine `migration` n'existe pour
-- lui — et jamais par-dessus une ligne existante : un état changé depuis (fermeture, note)
-- n'est jamais écrasé, même si la ligne a été supprimée à la main.

BEGIN;

CREATE TABLE IF NOT EXISTS guest_countries (
    country_code  CHAR(2) PRIMARY KEY
                  CONSTRAINT guest_countries_code_check CHECK (country_code ~ '^[A-Z]{2}$'),
    status        TEXT NOT NULL
                  CONSTRAINT guest_countries_status_check
                  CHECK (status IN ('open', 'validating', 'closed')),
    note          TEXT,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS guest_country_events (
    id            BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    country_code  CHAR(2) NOT NULL,
    at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    old_status    TEXT,                -- NULL = le pays n'était pas inscrit (fermé)
    new_status    TEXT NOT NULL,
    reason        TEXT,
    origin        TEXT NOT NULL
                  CONSTRAINT guest_country_events_origin_check
                  CHECK (origin IN ('ops', 'migration', 'qualification', 'coupe-circuit'))
);
CREATE INDEX IF NOT EXISTS guest_country_events_country_idx
    ON guest_country_events (country_code, at DESC);

CREATE TABLE IF NOT EXISTS guest_country_requests (
    id            BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    country_code  CHAR(2) NOT NULL,
    place         TEXT,
    email         TEXT NOT NULL,
    lang          TEXT,
    ip            TEXT,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS guest_country_requests_once_idx
    ON guest_country_requests (country_code, lower(email));
CREATE INDEX IF NOT EXISTS guest_country_requests_ip_idx
    ON guest_country_requests (ip, created_at);

-- Pays ouverts au départ : une fois par pays, jamais par-dessus un état existant.
WITH wanted(cc) AS (VALUES ('ES'), ('CH')),
     ins AS (
        INSERT INTO guest_countries (country_code, status, note)
        SELECT w.cc, 'open', 'Ouvert au lancement du registre (V2-106)'
          FROM wanted w
         WHERE NOT EXISTS (SELECT 1 FROM guest_country_events e
                            WHERE e.country_code = w.cc AND e.origin = 'migration')
        ON CONFLICT (country_code) DO NOTHING
        RETURNING country_code)
INSERT INTO guest_country_events (country_code, old_status, new_status, reason, origin)
SELECT country_code, NULL, 'open', 'Ouvert au lancement du registre (V2-106)', 'migration'
  FROM ins;

COMMIT;
