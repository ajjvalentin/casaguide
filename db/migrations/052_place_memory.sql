-- V2-99b : MÉMOIRE PAR LIEU — la description courte d'un lieu et ses traductions.
--
-- Constat (prod, 2/12) : à moins de 500 m, 90 à 97 % des lieux de deux guides voyageur
-- sont les mêmes, mais la description du même lieu est réécrite à chaque guide (4 à 5
-- identiques sur 26 à 33), puis retraduite en 6 langues. La mémoire range la description
-- PAR LIEU (jamais par type de guide) : un guide suivant la reprend, ses traductions avec.
--
-- Identité d'un lieu :
--   · référence MONDIALE (osm, overture) → (ref_source, ref, category_code) — index
--     unique partiel ; la catégorie en fait partie (le prompt la reçoit) ;
--   · référence fabriquée depuis le NOM (web:reputed:…, web:rental:…) → ref NULL ; pays +
--     catégorie + nom normalisé + position à moins de `place_memory_name_radius_m`.
--
-- Contenu : `description_md` NULL = « rien à dire » (résultat mémorisé, pas un trou).
-- Vie : une ligne n'est JAMAIS supprimée par le pipeline ; périmée ou invalidée, elle
-- n'est plus lue et la collecte suivante la met à jour (comme `area_facts`).
-- Aucune colonne ne dit quel type de guide a écrit la ligne (ouverture future aux guides
-- de logement sans rien refaire).
--
-- Seul le contenu PRODUIT par le système y entre (sortie des appels de génération) :
-- règle de code (enrich/place_memory.py), pas de colonne.
--
-- Idempotente, rejouable (deploy.sh rejoue tout) : troisième passage sans changement.

BEGIN;

CREATE TABLE IF NOT EXISTS place_memory (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    -- Identité
    country_code    CHAR(2) NOT NULL,
    category_code   TEXT NOT NULL,
    ref_source      TEXT,                          -- 'osm' | 'overture' ; NULL = par le nom
    ref             TEXT,                          -- node/123, id Overture ; NULL = par le nom
    name            TEXT NOT NULL,
    name_norm       TEXT NOT NULL,                 -- enrich.dedup._norm (parité casaguide_norm)
    geom            GEOMETRY(Point, 4326),         -- point du lieu
    -- Contenu
    description_md  TEXT,                          -- NULL = rien à dire
    input_hash      TEXT NOT NULL,                 -- ce que le prompt a reçu (nom, catégorie, sous-type, localité)
    prompt_v        INT NOT NULL,                  -- DESCRIBE_PROMPT_V
    model           TEXT,
    described_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    -- Vie
    invalidated_at  TIMESTAMPTZ,
    invalidated_why TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT place_memory_ref_pair CHECK ((ref_source IS NULL) = (ref IS NULL)),
    CONSTRAINT place_memory_invalidated_why_check CHECK (
        invalidated_why IS NULL
        OR invalidated_why IN ('closed', 'missing', 'requalified', 'purge'))
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_place_memory_ref
    ON place_memory (ref_source, ref, category_code) WHERE ref IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_place_memory_geog
    ON place_memory USING gist ((geom::geography)) WHERE geom IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_place_memory_name
    ON place_memory (country_code, category_code, name_norm) WHERE ref IS NULL;

CREATE TABLE IF NOT EXISTS place_memory_translations (
    place_id        UUID NOT NULL REFERENCES place_memory(id),
    lang            TEXT NOT NULL,
    description_md  TEXT NOT NULL,
    source_hash     TEXT NOT NULL,                 -- empreinte de la description française traduite
    prompt_v        INT NOT NULL,                  -- TRANSLATE_PROMPT_V
    translated_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (place_id, lang)
);

-- Trace sur la fiche (`pois.completion_meta._place_memory.id`) : lister les fiches servies
-- par une ligne de mémoire (purge, recette).
CREATE INDEX IF NOT EXISTS idx_pois_place_memory
    ON pois ((completion_meta->'_place_memory'->>'id'))
 WHERE completion_meta ? '_place_memory';

COMMIT;
