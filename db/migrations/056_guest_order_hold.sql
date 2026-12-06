-- V2-107 : UN GUIDE INCOMPLET N'EST JAMAIS LIVRÉ COMME COMPLET — retenir, relancer, couper.
--
-- Décision d'André (6/12) : « autant limiter l'offre plutôt que de fournir un guide
-- incomplet ». Une commande dont le guide reste incomplet après la relance immédiate
-- (collecte web en échec, traduction manquante) passe à l'état `held` (retenue) :
--   · `guest_guide_orders.status` = 'held' — la colonne n'a AUCUNE contrainte de liste
--     (migration 036) : rien à élargir, rien qui casse au rejeu ;
--   · le chien de garde (`ops/recover_orders.py`) la relance à intervalle croissant ;
--   · colonnes ci-dessous : première mise en retenue, essais faits, prochaine relance
--     (NULL = plus de relance automatique), dernier motif, courriel d'information
--     envoyé, dernier essai épuisé.
-- Coupe-circuit par pays : `guest_countries.held_streak` = guides consécutifs retenus
-- après la relance immédiate (remis à zéro par un guide complet, et au déclenchement).
--
-- Rejouable (deploy.sh rejoue tout) : uniquement des ADD COLUMN IF NOT EXISTS et un
-- index IF NOT EXISTS ; aucune contrainte recréée, aucun rattrapage de données.

BEGIN;

ALTER TABLE guest_guide_orders ADD COLUMN IF NOT EXISTS held_at TIMESTAMPTZ;
ALTER TABLE guest_guide_orders ADD COLUMN IF NOT EXISTS hold_attempts INT NOT NULL DEFAULT 0;
ALTER TABLE guest_guide_orders ADD COLUMN IF NOT EXISTS hold_next_at TIMESTAMPTZ;
ALTER TABLE guest_guide_orders ADD COLUMN IF NOT EXISTS hold_reason TEXT;
ALTER TABLE guest_guide_orders ADD COLUMN IF NOT EXISTS hold_email_at TIMESTAMPTZ;
ALTER TABLE guest_guide_orders ADD COLUMN IF NOT EXISTS hold_exhausted_at TIMESTAMPTZ;
CREATE INDEX IF NOT EXISTS idx_guest_orders_held
    ON guest_guide_orders (hold_next_at) WHERE status = 'held';

ALTER TABLE guest_countries ADD COLUMN IF NOT EXISTS held_streak INT NOT NULL DEFAULT 0;

COMMIT;
