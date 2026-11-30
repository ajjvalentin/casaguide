-- V2-94b : requalification = ce qui a CHANGÉ dans OSM, pas l'écart aux règles du jour.
--
--   pois.source_tags : copie des étiquettes de l'élément OSM au dernier contrôle réussi
--                      (NULL = jamais relevé). La requalification compare DEUX relevés de
--                      la source avec les règles d'aujourd'hui : un durcissement de nos
--                      règles ne produit jamais de « requalified ». Colonne de contrôle :
--                      non suivie par le journal, ignorée par `trg_pois_updated`.
--   poi_reviews.reason : + 'criteria' (fiche retenue autrefois, hors critères
--                      aujourd'hui : question posée UNE fois au propriétaire, sans juge).
--
-- Idempotente : ADD COLUMN IF NOT EXISTS ; contrainte DROP → ADD ; déclencheur DROP IF
-- EXISTS → CREATE. Aucune reprise de l'existant (NULL = jamais relevé).

BEGIN;

ALTER TABLE pois ADD COLUMN IF NOT EXISTS source_tags JSONB;

ALTER TABLE poi_reviews DROP CONSTRAINT IF EXISTS poi_reviews_reason_check;
ALTER TABLE poi_reviews ADD CONSTRAINT poi_reviews_reason_check
    CHECK (reason IN ('missing', 'closed', 'requalified', 'duplicate', 'criteria'));

-- `updated_at` : `source_tags` rejoint les colonnes de contrôle.
DROP TRIGGER IF EXISTS trg_pois_updated ON pois;
CREATE TRIGGER trg_pois_updated BEFORE UPDATE ON pois
    FOR EACH ROW
    WHEN ((to_jsonb(OLD) - ARRAY['last_checked_at', 'last_attempt_at', 'source_state',
                                 'source_state_since', 'source_tags'])
              IS DISTINCT FROM
          (to_jsonb(NEW) - ARRAY['last_checked_at', 'last_attempt_at', 'source_state',
                                 'source_state_since', 'source_tags'])
          OR (OLD.last_checked_at, OLD.last_attempt_at, OLD.source_state,
              OLD.source_state_since, OLD.source_tags)
              IS NOT DISTINCT FROM
             (NEW.last_checked_at, NEW.last_attempt_at, NEW.source_state,
              NEW.source_state_since, NEW.source_tags))
    EXECUTE FUNCTION set_updated_at();

COMMIT;
