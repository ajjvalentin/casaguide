-- V2-94 : lieux disparus ou requalifiés — remplaçant, juge, file de validation (moteur).
--
--   pois.last_attempt_at : date de la dernière TENTATIVE de contrôle, qu'elle ait abouti
--                          ou non (Overture hors cache). `last_checked_at` garde son sens :
--                          dernier contrôle RÉUSSI. La sélection nocturne retient la plus
--                          récente des deux (correctif : un logement aux fiches non
--                          contrôlables n'est plus « dû » chaque nuit).
--   pois.source_state    : + 'requalified' (l'élément existe, n'est pas fermé, mais ses
--                          étiquettes ne correspondent plus à la catégorie de la fiche).
--   journal              : `source_ref` rejoint les colonnes suivies (rattachement à un
--                          remplaçant journalisé et annulable).
--   poi_reviews          : file de validation (demandes de retrait), une seule `pending`
--                          par (fiche, nature).
--
-- Rien n'est retiré par cette migration ; aucune reprise de l'existant (NULL = jamais
-- tenté → repli sur `last_checked_at`).
--
-- Idempotente : ADD COLUMN IF NOT EXISTS ; contrainte DROP → ADD ; CREATE TABLE / INDEX
-- IF NOT EXISTS ; fonction OR REPLACE ; déclencheurs DROP IF EXISTS → CREATE.

BEGIN;

ALTER TABLE pois ADD COLUMN IF NOT EXISTS last_attempt_at TIMESTAMPTZ;

ALTER TABLE pois DROP CONSTRAINT IF EXISTS pois_source_state_check;
ALTER TABLE pois ADD CONSTRAINT pois_source_state_check
    CHECK (source_state IN ('ok', 'closed', 'missing', 'requalified'));

-- `updated_at` : `last_attempt_at` rejoint les colonnes de contrôle (une tentative sans
-- changement ne bouge pas la date de dernière modification réelle).
DROP TRIGGER IF EXISTS trg_pois_updated ON pois;
CREATE TRIGGER trg_pois_updated BEFORE UPDATE ON pois
    FOR EACH ROW
    WHEN ((to_jsonb(OLD) - ARRAY['last_checked_at', 'last_attempt_at', 'source_state',
                                 'source_state_since'])
              IS DISTINCT FROM
          (to_jsonb(NEW) - ARRAY['last_checked_at', 'last_attempt_at', 'source_state',
                                 'source_state_since'])
          OR (OLD.last_checked_at, OLD.last_attempt_at, OLD.source_state,
              OLD.source_state_since)
              IS NOT DISTINCT FROM
             (NEW.last_checked_at, NEW.last_attempt_at, NEW.source_state,
              NEW.source_state_since))
    EXECUTE FUNCTION set_updated_at();

-- Journal : même fonction qu'en 043, `source_ref` ajouté aux colonnes suivies.
CREATE OR REPLACE FUNCTION journal_pois() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    -- Colonnes suivies = enrich.locks.LOCKABLE_FIELDS, puis les colonnes suivies HORS
    -- champs verrouillables = enrich.journal.EXTRA_TRACKED (V2-94 : `source_ref`, le
    -- rattachement à un remplaçant) — garde par test ; `status` à part.
    tracked CONSTANT text[] := ARRAY['category_code', 'name', 'address', 'locality',
                                     'phone', 'website', 'opening_hours', 'cuisine',
                                     'weekday', 'weekday_note', 'description_md',
                                     'owner_comment', 'geom',
                                     'source_ref'];
    retained CONSTANT text[] := ARRAY['approved', 'edited'];
    v_actor  text   := COALESCE(NULLIF(current_setting('holaguia.actor', true), ''), 'system');
    v_batch  uuid   := NULLIF(current_setting('holaguia.batch_id', true), '')::uuid;
    v_job    uuid   := NULLIF(current_setting('holaguia.job_id', true), '')::uuid;
    v_rev    bigint := NULLIF(current_setting('holaguia.reverts_id', true), '')::bigint;
    o jsonb;
    n jsonb;
    f text;
BEGIN
    IF TG_OP = 'INSERT' THEN
        -- Création : seulement si la fiche naît retenue (lieu saisi à la main), ou
        -- recréation par une annulation de suppression.
        IF v_rev IS NULL AND NOT (NEW.status = ANY (retained)) THEN
            RETURN NULL;
        END IF;
        INSERT INTO content_changes (property_id, entity, entity_id, action, field,
                                     old_value, new_value, actor, source, source_ref,
                                     job_id, batch_id, reverts_id)
        VALUES (NEW.property_id, 'poi', NEW.id,
                CASE WHEN v_rev IS NULL THEN 'create' ELSE 'revert' END, NULL,
                NULL, journal_poi_snapshot(NEW), v_actor, NEW.source, NEW.source_ref,
                v_job, v_batch, v_rev);
        RETURN NULL;
    END IF;

    IF TG_OP = 'DELETE' THEN
        IF v_rev IS NULL AND NOT (OLD.status = ANY (retained)) THEN
            RETURN NULL;
        END IF;
        -- Suppression EN CASCADE du logement : son journal part avec lui, on n'en
        -- écrit pas un nouveau (la clé étrangère le refuserait d'ailleurs).
        IF NOT EXISTS (SELECT 1 FROM properties WHERE id = OLD.property_id) THEN
            RETURN NULL;
        END IF;
        INSERT INTO content_changes (property_id, entity, entity_id, action, field,
                                     old_value, new_value, actor, source, source_ref,
                                     job_id, batch_id, reverts_id)
        VALUES (OLD.property_id, 'poi', OLD.id,
                CASE WHEN v_rev IS NULL THEN 'delete' ELSE 'revert' END, NULL,
                journal_poi_snapshot(OLD), NULL, v_actor, OLD.source, OLD.source_ref,
                v_job, v_batch, v_rev);
        RETURN NULL;
    END IF;

    -- UPDATE — changement de statut : toujours.
    IF OLD.status IS DISTINCT FROM NEW.status THEN
        INSERT INTO content_changes (property_id, entity, entity_id, action, field,
                                     old_value, new_value, actor, source, source_ref,
                                     job_id, batch_id, reverts_id)
        VALUES (NEW.property_id, 'poi', NEW.id,
                CASE WHEN v_rev IS NULL THEN 'status' ELSE 'revert' END, 'status',
                jsonb_build_object('status', OLD.status, 'status_by', OLD.status_by,
                                   'status_at', OLD.status_at),
                jsonb_build_object('status', NEW.status, 'status_by', NEW.status_by,
                                   'status_at', NEW.status_at),
                v_actor, NEW.source, NEW.source_ref, v_job, v_batch, v_rev);
    END IF;

    -- Champs suivis : seulement si la fiche est retenue avant OU après l'écriture
    -- (une annulation est toujours tracée), une ligne par champ qui change vraiment.
    IF v_rev IS NULL AND NOT (OLD.status = ANY (retained))
                     AND NOT (NEW.status = ANY (retained)) THEN
        RETURN NULL;
    END IF;
    o := journal_poi_snapshot(OLD);
    n := journal_poi_snapshot(NEW);
    FOREACH f IN ARRAY tracked LOOP
        IF (o -> f) IS DISTINCT FROM (n -> f) THEN
            INSERT INTO content_changes (property_id, entity, entity_id, action, field,
                                         old_value, new_value, actor, source, source_ref,
                                         job_id, batch_id, reverts_id)
            VALUES (NEW.property_id, 'poi', NEW.id,
                    CASE WHEN v_rev IS NULL THEN 'update' ELSE 'revert' END, f,
                    o -> f, n -> f, v_actor, NEW.source, NEW.source_ref,
                    v_job, v_batch, v_rev);
        END IF;
    END LOOP;
    RETURN NULL;
END;
$$;

DROP TRIGGER IF EXISTS trg_pois_journal ON pois;
CREATE TRIGGER trg_pois_journal
    AFTER INSERT OR UPDATE OR DELETE ON pois
    FOR EACH ROW EXECUTE FUNCTION journal_pois();

-- File de validation (V2-94). `kind` : 'removal' seulement pour l'instant.
CREATE TABLE IF NOT EXISTS poi_reviews (
    id                 BIGSERIAL PRIMARY KEY,
    property_id        UUID NOT NULL REFERENCES properties(id) ON DELETE CASCADE,
    poi_id             UUID NOT NULL REFERENCES pois(id) ON DELETE CASCADE,
    kind               TEXT NOT NULL DEFAULT 'removal'
                       CONSTRAINT poi_reviews_kind_check CHECK (kind IN ('removal')),
    reason             TEXT NOT NULL
                       CONSTRAINT poi_reviews_reason_check
                       CHECK (reason IN ('missing', 'closed', 'requalified', 'duplicate')),
    -- L'épisode de la source auquel la demande se rapporte (pois.source_state_since à
    -- l'ouverture) : un « garder » vaut pour cet épisode, pas pour le suivant.
    source_state_since TIMESTAMPTZ,
    -- Constat, candidats remplaçants écartés et pourquoi, vérification web, gardes,
    -- would_auto_apply, identifiant de la ligne de journal d'un retrait appliqué.
    evidence           JSONB NOT NULL DEFAULT '{}'::jsonb,
    judge_verdict      TEXT CONSTRAINT poi_reviews_judge_verdict_check
                       CHECK (judge_verdict IN ('remove', 'keep')),   -- NULL = non consulté
    judge_confidence   REAL CONSTRAINT poi_reviews_judge_confidence_check
                       CHECK (judge_confidence BETWEEN 0 AND 1),
    judge_reason       TEXT,
    must_ask_owner     BOOLEAN NOT NULL DEFAULT FALSE,
    state              TEXT NOT NULL DEFAULT 'pending'
                       CONSTRAINT poi_reviews_state_check
                       CHECK (state IN ('pending', 'auto_applied', 'accepted', 'dismissed',
                                        'obsolete')),
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    resolved_at        TIMESTAMPTZ,
    resolved_by        TEXT CONSTRAINT poi_reviews_resolved_by_check
                       CHECK (resolved_by IN ('judge', 'owner', 'system'))
);
CREATE INDEX IF NOT EXISTS idx_poi_reviews_property ON poi_reviews(property_id, state);
CREATE INDEX IF NOT EXISTS idx_poi_reviews_poi      ON poi_reviews(poi_id);
-- Une seule demande en attente par (fiche, nature) — garantie en base.
CREATE UNIQUE INDEX IF NOT EXISTS uq_poi_reviews_pending
    ON poi_reviews(poi_id, kind) WHERE state = 'pending';

COMMIT;
