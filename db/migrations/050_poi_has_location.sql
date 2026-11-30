-- V2-96f : une fiche SANS EMPLACEMENT PHYSIQUE est marquée comme telle.
--
-- Constat (30/11, copie V2-96e réelle) : les plateformes de baby-sitting (« Babysits
-- España », « Sitly España ») sont des services EN LIGNE, sans adresse. La génération les
-- pose sur le point du logement (`pois.geom` est NOT NULL) : pastille sur la carte, lien
-- « Y aller », distance « 0 min » — et, dans une copie, le point du PREMIER acheteur.
--
-- `has_location = FALSE` : la fiche n'a pas de lieu. Le guide (voyageur comme logement)
-- ne lui donne ni pastille, ni itinéraire, ni distance ; elle garde nom, site, téléphone.
-- La géométrie, imposée par le modèle, vaut le point du logement QUI LA PORTE — jamais
-- celui d'un autre — et n'est jamais lue pour l'affichage.
--
-- Rattrapage de l'existant (idempotent, rejoué à chaque déploiement) :
--   (1) baby-sitting créé par la génération (`source_ref` 'claude:babysitter:…') ;
--   (2) commerce de village posé « approximativement » sur le point même du logement (repli
--       quand la commune n'était pas géocodable, V2-74b — supprimé par V2-96f) ;
--   jamais une fiche dont le propriétaire a fixé la position (`'geom' = ANY(human_fields)`).
--   (3) toute fiche sans emplacement est ré-ancrée sur le point de SON logement (efface le
--       point du premier acheteur resté dans les copies V2-96e). Journalisé par le
--       déclencheur (auteur `system`).
--
-- ADD COLUMN IF NOT EXISTS ; UPDATE ciblés (no-op au second passage).

BEGIN;

ALTER TABLE pois ADD COLUMN IF NOT EXISTS has_location BOOLEAN NOT NULL DEFAULT TRUE;

UPDATE pois SET has_location = FALSE
 WHERE has_location
   AND source = 'claude' AND source_ref LIKE 'claude:babysitter:%'
   AND NOT ('geom' = ANY(human_fields));

UPDATE pois p SET has_location = FALSE
  FROM properties pr
 WHERE pr.id = p.property_id AND p.has_location
   AND p.source = 'claude' AND p.completion_meta->'_local'->>'approx' = 'true'
   AND pr.geom IS NOT NULL AND ST_DWithin(p.geom::geography, pr.geom::geography, 1)
   AND NOT ('geom' = ANY(p.human_fields));

UPDATE pois p SET geom = pr.geom,
                  dist_walk_m = NULL, walk_min = NULL, dist_drive_m = NULL, drive_min = NULL
  FROM properties pr
 WHERE pr.id = p.property_id AND NOT p.has_location AND pr.geom IS NOT NULL
   AND (NOT ST_Equals(p.geom, pr.geom)
        OR p.dist_walk_m IS NOT NULL OR p.walk_min IS NOT NULL
        OR p.dist_drive_m IS NOT NULL OR p.drive_min IS NOT NULL);

COMMIT;
