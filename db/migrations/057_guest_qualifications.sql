-- V2-111 : BANC DE QUALIFICATION PAR PAYS, partie A — passages, lieux d'essai, et
-- marque des guides de qualification.
--
-- Décision d'André (6 et 8/12) : on ne vend que là où l'on sait livrer complet ; la
-- qualification d'un pays est AUTOMATIQUE (trois lieux d'essai choisis par les données,
-- trois guides hors vente, contrôles objectifs) et se conclut par un rapport d'une page.
-- C'est André qui ouvre le pays en lisant le rapport : RIEN ici n'écrit dans le registre
-- des pays (`guest_countries`, `guest_country_events`).
--
--   guest_qualifications       un PASSAGE (`ops/qualify_country.py CC --run`) : pays,
--                              dates, état, verdict des contrôles automatiques, coût,
--                              rapport (JSON), versions des données et des prompts.
--   guest_qualification_sites  ses LIEUX D'ESSAI (trois au plus) : profil, point,
--                              libellé, pourquoi lui (chiffres), fiche générée, état,
--                              coût, durée, résultats des contrôles.
--   properties.qualification_id
--                              un guide de QUALIFICATION porte le passage qui l'a fait
--                              naître. Posé dès la création de la fiche, AVANT toute
--                              publication. `repo.find_recent_guest_guide_near` l'écarte :
--                              jamais source de copie pour un acheteur (V2-96e).
--                              SANS clé étrangère, comme `cloned_from` : un ON DELETE SET
--                              NULL ferait d'un guide de qualification orphelin une source
--                              de copie.
--
-- Rejouable (deploy.sh rejoue tout) : tables, colonnes et index « IF NOT EXISTS » ;
-- contraintes à liste posées À LA CRÉATION de la table seulement (jamais recréées) ;
-- aucune donnée écrite.

BEGIN;

CREATE TABLE IF NOT EXISTS guest_qualifications (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    country_code    CHAR(2) NOT NULL
                    CONSTRAINT guest_qualifications_code_check
                    CHECK (country_code ~ '^[A-Z]{2}$'),
    started_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at     TIMESTAMPTZ,
    -- running : en cours (ou interrompu — repris par la commande suivante) ;
    -- done : rapport rendu ; stopped : arrêt propre (plafond de coût) ; failed : erreur.
    state           TEXT NOT NULL DEFAULT 'running'
                    CONSTRAINT guest_qualifications_state_check
                    CHECK (state IN ('running', 'done', 'stopped', 'failed')),
    -- Verdict des contrôles AUTOMATIQUES (jamais un état du registre des pays).
    verdict         TEXT
                    CONSTRAINT guest_qualifications_verdict_check
                    CHECK (verdict IN ('vert', 'orange', 'rouge', 'non_concluant')),
    sites_source    TEXT NOT NULL DEFAULT 'data'
                    CONSTRAINT guest_qualifications_sites_source_check
                    CHECK (sites_source IN ('data', 'imposed')),
    max_cost_cts    NUMERIC(10,2) NOT NULL,
    cost_cts        NUMERIC(10,2) NOT NULL DEFAULT 0,
    data_versions   JSONB NOT NULL DEFAULT '{}',    -- release Overture, réglages du choix
    prompt_versions JSONB NOT NULL DEFAULT '{}',    -- versions des prompts et modèles
    selection       JSONB,                          -- chiffres qui ont conduit au choix
    report          JSONB,                          -- rapport complet (JSON)
    report_path     TEXT,                           -- fichier lisible hors dépôt
    error           TEXT
);
CREATE INDEX IF NOT EXISTS guest_qualifications_country_idx
    ON guest_qualifications (country_code, started_at DESC);

CREATE TABLE IF NOT EXISTS guest_qualification_sites (
    id                UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    qualification_id  UUID NOT NULL REFERENCES guest_qualifications(id) ON DELETE CASCADE,
    ord               SMALLINT NOT NULL,
    profile           TEXT NOT NULL
                      CONSTRAINT guest_qualification_sites_profile_check
                      CHECK (profile IN ('city', 'resort', 'village')),
    label             TEXT NOT NULL,
    lat               DOUBLE PRECISION NOT NULL,
    lon               DOUBLE PRECISION NOT NULL,
    why               JSONB NOT NULL DEFAULT '{}',  -- chiffres du choix (ou « imposé »)
    state             TEXT NOT NULL DEFAULT 'pending'
                      CONSTRAINT guest_qualification_sites_state_check
                      CHECK (state IN ('pending', 'generating', 'done', 'failed')),
    property_id       UUID,                         -- fiche générée (sans clé étrangère)
    started_at        TIMESTAMPTZ,
    finished_at       TIMESTAMPTZ,
    duration_s        NUMERIC(10,1),
    cost_cts          NUMERIC(10,2),
    held              BOOLEAN,
    checks            JSONB,                        -- résultats des contrôles
    error             TEXT,
    UNIQUE (qualification_id, ord)
);

ALTER TABLE properties ADD COLUMN IF NOT EXISTS qualification_id UUID;
CREATE INDEX IF NOT EXISTS idx_properties_qualification
    ON properties (qualification_id) WHERE qualification_id IS NOT NULL;

COMMIT;
