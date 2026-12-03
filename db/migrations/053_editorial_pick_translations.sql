-- V2-99c : MÉMOIRE DES COUPS DE CŒUR TRADUITS — la traduction, par langue, de la phrase
-- de réputation d'un pick éditorial (`editorial_picks.reason`).
--
-- Constat (prod, 3/12, Dehesa de Campoamor) : après V2-99b, 88 % de ce qu'un second guide
-- voyageur voisin fait encore traduire sont les 44 coups de cœur. Dans un guide voyageur,
-- `pois.owner_comment` est écrit par le SYSTÈME depuis `editorial_picks.reason` ; deux
-- guides voisins lisent les mêmes picks, donc le même texte, et le retraduisaient.
--
-- Rangement : PAR PICK (`editorial_picks.id`), jamais par guide ni par type de guide.
-- `source_hash` = empreinte (sha256) de la phrase source traduite ; une traduction n'est
-- reprise que si elle égale l'empreinte de l'`owner_comment` actuel de la fiche ET celle
-- du `reason` actuel du pick (règle de code, enrich/pick_memory.py). Aucun délai propre :
-- `reason` réécrit → empreinte différente → retraduction.
--
-- Suppression d'un pick : CASCADE. Aucun code de production ne supprime un pick (la
-- collecte met à jour LA ligne par ON CONFLICT, un pick ancien reste et vieillit) ; si une
-- ligne est supprimée à la main (ops, tests), ses traductions n'ont plus d'objet : elles
-- ne valent que pour la phrase de CE pick et ne contiennent que la sortie du traducteur.
-- Sans cascade, une telle suppression échouerait sur la clé étrangère.
--
-- Idempotente, rejouable (deploy.sh rejoue tout) : troisième passage sans changement.

BEGIN;

CREATE TABLE IF NOT EXISTS editorial_pick_translations (
    pick_id         UUID NOT NULL REFERENCES editorial_picks(id) ON DELETE CASCADE,
    lang            TEXT NOT NULL,
    reason          TEXT NOT NULL,                 -- la phrase traduite
    source_hash     TEXT NOT NULL,                 -- empreinte de la phrase source traduite
    prompt_v        INT NOT NULL,                  -- TRANSLATE_PROMPT_V
    translated_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (pick_id, lang)
);

-- Trace sur la fiche (`pois.completion_meta._editorial.pick_id`) : lire les fiches d'un
-- guide qui portent un coup de cœur de pick.
CREATE INDEX IF NOT EXISTS idx_pois_editorial_pick
    ON pois ((completion_meta->'_editorial'->>'pick_id'))
 WHERE completion_meta->'_editorial' ? 'pick_id';

COMMIT;
