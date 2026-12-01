-- V2-97 : la mémoire de secteur se RETROUVE par le lieu, plus par le nom tapé.
--
-- Constat (prod, 30/11) : deux guides voyageur à La Zenia, 113 m et 2 h 30 d'écart,
-- 3,37 € et 3,13 € d'IA — le second a tout repayé (`source=fresh, why=absent`). La
-- mémoire (`area_facts`) était lue et écrite sous `(country_code, prop.city)` en égalité
-- stricte, et `prop.city` est une SAISIE : « orihuela », « ORIHUELA », « Orihuela »,
-- « La Zenia » — quatre fois le même lieu.
--
-- Deux natures de faits, deux clés :
--   · RÉGLEMENTAIRES (urgences, tri, bruit) → pays + commune OFFICIELLE normalisée
--     (`commune_norm`, issue du géocodage inverse du point de la fiche) ;
--   · GÉOGRAPHIQUES (tout le reste) → pays + PROXIMITÉ : le fait porte le point où il a
--     été collecté (`geom`) et la densité mesurée alors (`density`) ; un guide reprend le
--     plus proche dans un rayon fonction de sa densité (enrich/sector.share_radius_m).
--
-- Fiche : `official_commune` (+ `_norm`) et `place_label` sont des colonnes SYSTÈME ;
-- `city` et l'adresse saisies ne sont jamais réécrites. `area_fact_ids` = les faits que
-- SA génération a retenus ({fact_type: id}) : l'affichage les lit, sans recherche.
--
-- Existant :
--   · `legacy_key` = ligne d'avant V2-97 (TRUE pour l'existant, FALSE ensuite) : seule
--     lue par l'affichage historique des fiches non régénérées (par nom tapé, comme avant) ;
--   · réglementaires : `commune_norm` = normalisation d'`admin_area` (sans réseau) ; les
--     doublons (« orihuela »/« ORIHUELA »/« Orihuela ») : le plus récent reste la
--     RÉFÉRENCE, les autres sont marqués `superseded_at` (conservés, plus lus) ;
--   · géographiques : point de la fiche la plus récente du même pays dont la ville saisie
--     normalisée = `admin_area` normalisé ; sans correspondance, point vide (jamais
--     retrouvés par la distance — re-collectés) ; rien n'est supprimé ;
--   · picks éditoriaux : rattachés au MARQUEUR `reputed_sorties` de leur commune
--     (`sector_fact_id`), comme les nouveaux.
--
-- Unicité : la contrainte `(country_code, admin_area, fact_type)` est SUPPRIMÉE (deux
-- secteurs d'une même commune — Barcelone, R ≈ 1,2 km — ont chacun leur fait). Elle est
-- remplacée par un index unique PARTIEL sur les seules références réglementaires
-- `(country_code, commune_norm, fact_type) WHERE commune_norm IS NOT NULL AND
-- superseded_at IS NULL`. L'index `ux_editorial_picks` est REDÉFINI sous le même nom
-- (`sector_fact_id, category, name_norm`) : la 038, rejouée avant, le voit exister
-- (IF NOT EXISTS) et ne recrée plus l'ancienne définition.
--
-- Idempotente, rejouable (deploy.sh rejoue tout) : troisième passage sans changement.

BEGIN;

-- Normalisation d'un nom de commune, parité avec `enrich.dedup._norm` (Python) :
-- accents retirés, minuscules, tout non-alphanumérique → espace, espaces compactés.
-- Les caractères sans décomposition (ø, ł, æ, œ, ß, đ, ħ, ı) sont SUPPRIMÉS, comme le
-- fait Python (NFKD + ascii ignore). Parité couverte par test_sector_memory.py.
CREATE OR REPLACE FUNCTION casaguide_norm(s TEXT) RETURNS TEXT
LANGUAGE sql IMMUTABLE AS $$
  SELECT btrim(regexp_replace(
           translate(
             translate(lower(coalesce(s, '')),
               'àáâãäåāăąǎçćĉċčďèéêëēĕėęěĝğġģĥìíîïĩīĭįǐĵķĺļľñńņňòóôõöōŏőǒŕŗřśŝşšţťùúûüũūŭůűųǔŵýÿŷźżž',
               'aaaaaaaaaacccccdeeeeeeeeegggghiiiiiiiiijklllnnnnooooooooorrrssssttuuuuuuuuuuuwyyyzzz'),
             'øłæœßđħı', ''),
           '[^a-z0-9]+', ' ', 'g'))
$$;

-- ── Fiche : son lieu (colonnes système) et les faits de SA génération ──────────
ALTER TABLE properties ADD COLUMN IF NOT EXISTS official_commune TEXT;
ALTER TABLE properties ADD COLUMN IF NOT EXISTS official_commune_norm TEXT;
ALTER TABLE properties ADD COLUMN IF NOT EXISTS place_label TEXT;
ALTER TABLE properties ADD COLUMN IF NOT EXISTS area_fact_ids JSONB;

-- ── Faits : point, densité, commune, référence ────────────────────────────────
ALTER TABLE area_facts ADD COLUMN IF NOT EXISTS geom GEOMETRY(Point, 4326);
ALTER TABLE area_facts ADD COLUMN IF NOT EXISTS density INT;
ALTER TABLE area_facts ADD COLUMN IF NOT EXISTS commune_norm TEXT;
ALTER TABLE area_facts ADD COLUMN IF NOT EXISTS superseded_at TIMESTAMPTZ;
-- DEFAULT TRUE à la création (l'existant EST hérité), puis FALSE pour toute ligne neuve.
-- Au rejeu, ADD COLUMN est sauté : les lignes V2-97 restent FALSE.
ALTER TABLE area_facts ADD COLUMN IF NOT EXISTS legacy_key BOOLEAN NOT NULL DEFAULT TRUE;
ALTER TABLE area_facts ALTER COLUMN legacy_key SET DEFAULT FALSE;

ALTER TABLE area_facts DROP CONSTRAINT IF EXISTS area_facts_country_code_admin_area_fact_type_key;

-- Réglementaires hérités : doublons de graphie (« orihuela »/« ORIHUELA »/« Orihuela »).
-- Le plus récent reste la RÉFÉRENCE, les autres sont conservés mais plus lus
-- (`superseded_at`). Classement AVANT de poser `commune_norm` : l'index unique partiel
-- (déjà là au rejeu) ne voit jamais deux références vivantes de la même commune. Au
-- rejeu, une seule référence par clé → aucun rang > 1 → no-op.
WITH cand AS (
    SELECT id, country_code, fact_type, fetched_at,
           coalesce(commune_norm, casaguide_norm(admin_area)) AS k
      FROM area_facts
     WHERE superseded_at IS NULL
       AND fact_type IN ('emergency_numbers', 'waste_rules', 'noise_rules')
       AND (commune_norm IS NOT NULL
            OR (admin_area IS NOT NULL AND casaguide_norm(admin_area) <> ''))),
ranked AS (
    SELECT id, row_number() OVER (PARTITION BY country_code, k, fact_type
                                  ORDER BY fetched_at DESC, id) AS rn
      FROM cand)
UPDATE area_facts a SET superseded_at = now()
  FROM ranked r WHERE a.id = r.id AND r.rn > 1;

-- Puis la commune normalisée (sans réseau), références et remplacés compris.
UPDATE area_facts SET commune_norm = casaguide_norm(admin_area)
 WHERE commune_norm IS NULL AND admin_area IS NOT NULL
   AND fact_type IN ('emergency_numbers', 'waste_rules', 'noise_rules')
   AND casaguide_norm(admin_area) <> '';

CREATE UNIQUE INDEX IF NOT EXISTS ux_area_facts_commune
    ON area_facts(country_code, commune_norm, fact_type)
 WHERE commune_norm IS NOT NULL AND superseded_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_area_facts_geog
    ON area_facts USING gist ((geom::geography))
 WHERE geom IS NOT NULL AND superseded_at IS NULL;

-- Géographiques hérités : le point de la fiche la plus récente du même pays dont la
-- ville saisie (normalisée) correspond. Seules les fiches HÉRITÉES (sans commune
-- officielle) servent d'ancre ; seuls les faits sans point sont touchés.
UPDATE area_facts a SET geom = src.geom
  FROM (SELECT DISTINCT ON (f.id) f.id, pr.geom
          FROM area_facts f
          JOIN properties pr
            ON pr.country_code = f.country_code
           AND casaguide_norm(pr.city) = casaguide_norm(f.admin_area)
           AND pr.geom IS NOT NULL AND pr.official_commune_norm IS NULL
         WHERE f.geom IS NULL AND f.legacy_key AND f.admin_area IS NOT NULL
           AND f.fact_type NOT IN ('emergency_numbers', 'waste_rules', 'noise_rules')
           AND casaguide_norm(f.admin_area) <> ''
         ORDER BY f.id, pr.created_at DESC, pr.id) src
 WHERE a.id = src.id;

-- ── Picks éditoriaux : rattachés à leur marqueur de secteur ──────────────────
ALTER TABLE editorial_picks ADD COLUMN IF NOT EXISTS sector_fact_id UUID;

UPDATE editorial_picks e SET sector_fact_id = m.id
  FROM (SELECT DISTINCT ON (country_code, casaguide_norm(admin_area))
               id, country_code, casaguide_norm(admin_area) AS n
          FROM area_facts
         WHERE fact_type = 'reputed_sorties' AND admin_area IS NOT NULL
           AND superseded_at IS NULL
         ORDER BY country_code, casaguide_norm(admin_area), fetched_at DESC, id) m
 WHERE e.sector_fact_id IS NULL AND e.country_code = m.country_code
   AND e.city_norm = m.n;

-- Redéfinition (même nom) de l'unicité des picks : par secteur (marqueur), plus par
-- nom de commune. Supprimé seulement s'il porte encore l'ancienne définition.
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_indexes
              WHERE indexname = 'ux_editorial_picks'
                AND indexdef NOT LIKE '%sector_fact_id%') THEN
    DROP INDEX ux_editorial_picks;
  END IF;
END $$;
CREATE UNIQUE INDEX IF NOT EXISTS ux_editorial_picks
    ON editorial_picks(sector_fact_id, category, name_norm)
 WHERE sector_fact_id IS NOT NULL;

COMMIT;
