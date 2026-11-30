-- V2-96e : une fiche PAR ACHETEUR — trace de la copie d'un guide voyageur.
--
-- Avant : le cache de proximité (V2-54) resservait au second acheteur LA MÊME fiche que
-- le premier (même page, même lien). Depuis V2-96b l'onglet « Arriver » affiche l'adresse
-- saisie et guide vers le point du client : le second voyait l'adresse et le point du
-- premier. Désormais, quand le cache s'applique, une NOUVELLE fiche est créée (point,
-- adresse, ancrage et lien de l'acheteur) et le contenu du guide d'origine y est RECOPIÉ
-- (lieux, sections, traductions), sans IA ni recherche web.
--
-- `cloned_from` = id du guide RÉELLEMENT GÉNÉRÉ dont la fiche est la copie ; NULL pour
-- un guide généré. Le cache ne cherche que parmi `cloned_from IS NULL` : une chaîne de
-- copies ne peut pas prolonger un contenu au-delà de son âge d'origine.
--
-- VOLONTAIREMENT SANS clé étrangère : un `ON DELETE SET NULL` ferait d'une copie
-- orpheline un « guide généré » aux yeux du cache (récent, donc resservi). La trace
-- survit à la suppression de l'origine, comme `content_changes.entity_id`.
--
-- Idempotente et rejouable (deploy.sh rejoue tout) : ADD COLUMN / CREATE INDEX IF NOT EXISTS.

BEGIN;

ALTER TABLE properties ADD COLUMN IF NOT EXISTS cloned_from UUID;

CREATE INDEX IF NOT EXISTS idx_properties_cloned_from
    ON properties(cloned_from) WHERE cloned_from IS NOT NULL;

COMMIT;
