-- V2-95 : file de validation — clôture par le juge, auteur « system », fusion.
--
--   poi_reviews.state : + 'merged' (le propriétaire a fusionné la fiche retenue avec
--                       son remplaçant présent comme fiche non retenue : la fiche non
--                       retenue est supprimée, la fiche retenue prend son identifiant).
--   pois.status_by    : + 'system' (doublon retiré automatiquement : constat factuel,
--                       le juge n'y intervient pas ; le journal disait déjà `system`).
--
-- Aucune reprise de l'existant : aucune fiche n'a été retirée automatiquement en
-- production (CASAGUIDE_REVIEW_AUTO_APPLY=0 depuis V2-94).
--
-- Idempotente : contraintes DROP IF EXISTS → ADD.
--
-- RÉGIME DE REJEU : `deploy.sh` rejoue TOUTES les migrations à chaque déploiement, dans
-- l'ordre. La 042 recréait `pois_status_by_check` avec ('owner', 'judge') seulement :
-- dès qu'une fiche porterait 'system', le rejeu de la 042 échouerait et bloquerait
-- tout déploiement. La 042 porte donc désormais l'ensemble final (vérifié : rejeu
-- 042→047 sur une copie contenant une fiche 'system' et une demande 'merged').
-- `poi_reviews_state_check` n'est recréée nulle part ailleurs (la 045 la déclare dans
-- un CREATE TABLE IF NOT EXISTS, sans effet au rejeu).

BEGIN;

ALTER TABLE poi_reviews DROP CONSTRAINT IF EXISTS poi_reviews_state_check;
ALTER TABLE poi_reviews ADD CONSTRAINT poi_reviews_state_check
    CHECK (state IN ('pending', 'auto_applied', 'accepted', 'dismissed', 'obsolete',
                     'merged'));

ALTER TABLE pois DROP CONSTRAINT IF EXISTS pois_status_by_check;
ALTER TABLE pois ADD CONSTRAINT pois_status_by_check
    CHECK (status_by IN ('owner', 'judge', 'system'));

COMMIT;
