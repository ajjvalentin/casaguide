-- V2-96b : type d'ANCRAGE du guide voyageur (onglet « Arriver »).
--
-- Le tunnel payant envoie toujours un point lat/lon : la fiche était enregistrée
-- `geocode_accuracy='manual'` même quand le client n'avait touché qu'une puce de
-- quartier (point = centre du quartier, pas son adresse). La précision vue par le
-- tunnel était perdue. On garde désormais COMMENT le point a été obtenu :
--
--   'address'      : adresse trouvée par le géocodage (précision rue/bâtiment), point
--                    accepté tel quel ;
--   'placed'       : point placé ou déplacé à la main par le client sur la carte ;
--   'neighborhood' : quartier choisi, point jamais touché (centre du quartier).
--
-- Posé sur la COMMANDE (choix du tunnel) puis recopié sur la FICHE à la génération.
-- NULL = inconnu (guides et commandes antérieurs) : le rendu retombe alors sur
-- `geocode_accuracy`. Aucune reprise de l'existant (guides d'essai, décision 30/11).
--
-- Idempotente et rejouable (deploy.sh rejoue tout) : ADD COLUMN IF NOT EXISTS,
-- contraintes DROP IF EXISTS → ADD avec la liste COMPLÈTE.

BEGIN;

ALTER TABLE guest_guide_orders ADD COLUMN IF NOT EXISTS anchor_kind TEXT;
ALTER TABLE properties         ADD COLUMN IF NOT EXISTS anchor_kind TEXT;

ALTER TABLE guest_guide_orders DROP CONSTRAINT IF EXISTS guest_guide_orders_anchor_kind_check;
ALTER TABLE guest_guide_orders ADD CONSTRAINT guest_guide_orders_anchor_kind_check
    CHECK (anchor_kind IN ('address', 'placed', 'neighborhood'));

ALTER TABLE properties DROP CONSTRAINT IF EXISTS properties_anchor_kind_check;
ALTER TABLE properties ADD CONSTRAINT properties_anchor_kind_check
    CHECK (anchor_kind IN ('address', 'placed', 'neighborhood'));

COMMIT;
