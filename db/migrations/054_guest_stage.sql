-- V2-102a : ÉTAPE d'un guide voyageur — livraison en deux temps.
--
-- Un guide voyageur peut désormais être publié deux fois pendant sa génération : un
-- APERÇU (catégories déjà moissonnées, décrites, jugées et traduites pendant l'attente des
-- adresses réputées), puis le guide COMPLET à la fin du job (interrupteur
-- CASAGUIDE_GUEST_PREVIEW, éteint par défaut).
--
--   NULL       : tout ce qui n'est pas un guide voyageur publié (guide de logement, fiche
--                voyageur en cours de génération sans aperçu, génération en échec) ;
--   'preview'  : aperçu publié, génération en cours — jamais une source de copie, servi
--                sans cache (`Cache-Control: no-store`) ;
--   'complete' : guide complet.
--
-- Un guide voyageur PUBLIÉ existant est complet. Un aperçu ne survit pas à un échec : la
-- fiche est dépubliée et l'étape remise à NULL (code, pas cette migration).
--
-- Idempotente et rejouable (deploy.sh rejoue tout) : ADD COLUMN IF NOT EXISTS,
-- contrainte DROP IF EXISTS → ADD avec la liste COMPLÈTE, reprise de l'existant bornée
-- aux lignes encore NULL.

BEGIN;

ALTER TABLE properties ADD COLUMN IF NOT EXISTS guest_stage TEXT;

ALTER TABLE properties DROP CONSTRAINT IF EXISTS properties_guest_stage_check;
ALTER TABLE properties ADD CONSTRAINT properties_guest_stage_check
    CHECK (guest_stage IN ('preview', 'complete'));

UPDATE properties SET guest_stage = 'complete'
 WHERE guest_guide AND status = 'published' AND guest_stage IS NULL;

COMMIT;
