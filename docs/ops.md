# Supervision & watchdog Holaguia (OPS-3)

Runbook de supervision. Né de l'**incident du 01/09** : `holaguia.com` injoignable
~36 min pour le propriétaire pendant qu'il approuvait des fiches, et à chaud
personne ne savait si le serveur était tombé ou si c'était la box. La leçon, quelle
qu'ait été la cause : **voir de l'extérieur**, et **guérir seul** quand c'est bien le
serveur.

Trois couches, du plus proche au plus lointain :

1. **`/health` qui dit vrai** — une sonde profonde et bon marché dans l'API.
2. **Watchdog local** — un timer systemd qui redémarre le service gelé et alerte André.
3. **Supervision externe** — UptimeRobot, l'œil depuis Internet (ce document, §3).

---

## 1. `/health` — la sonde profonde

`GET https://holaguia.com/health` (public, sans authentification, appelable chaque
minute) :

- fait un `SELECT 1` sur la base → **503** avec la cause en clair si la base est
  injoignable (jamais le DSN ni un secret : seulement le type d'erreur) ;
- renvoie la **version déployée** (SHA des assets) et un **horodatage UTC**.

Réponse saine (200) :

```json
{"status": "ok", "version": "a4900c2", "time": "2026-09-01T10:12:04.512+00:00"}
```

Base injoignable (503) :

```json
{"status": "error", "reason": "database: OperationalError", "version": "a4900c2", "time": "…"}
```

Le mot-clé **`ok`** dans le corps est ce que la supervision externe surveille (§3) —
ne pas le renommer.

---

## 2. Watchdog local — le service gelé

`ops/watchdog.py`, déclenché **chaque minute** par `casaguide-watchdog.timer`.

- Sonde `/health` **par Caddy** (`https://holaguia.com/health`, le chemin réel du
  client — Caddy compris), délai court.
- **OPS-9 — avant de relancer, il regarde de l'intérieur.** Quand la sonde publique
  échoue, il sonde l'application **en local** (`http://127.0.0.1:8000/health`, sans
  Caddy ni réseau public) puis, si elle répond, Caddy en local. Seule une panne
  **locale** compte pour la relance :
  - application locale en échec **3 fois de suite** → `systemctl restart casaguide` ;
  - application saine, **Caddy** local muet 3 fois → `restart caddy` ;
  - application et Caddy sains en local, sonde publique en échec → **aucune relance**
    : épisode « injoignable de l'extérieur » (c'est le réseau du serveur — cas des
    9-10/12, DHCP perdu après les mises à jour automatiques). Ouvert au 3e passage
    consécutif ; un e-mail à l'ouverture (dès que le réseau le permet, sinon à la
    fermeture), un à la fermeture avec la durée ; une ligne `type: unreachable`
    (début, fin, durée) dans l'historique.
- **Cooldown de 10 min** après un redémarrage : jamais de boucle. Compteur remis à
  zéro au premier succès.
- **Email à André** après un redémarrage (mailer Infomaniak existant) : « Holaguia
  s'est relancé seul à 12:03 UTC : 3 échecs (…) ». La panne se lit dans la boîte.

Journal type (`journalctl -u casaguide-watchdog`) :

```
watchdog : 3 échecs consécutifs /health (503 database: OperationalError) → casaguide redémarré
watchdog : alerte de redémarrage envoyée à andre@…
watchdog : /health public en échec (injoignable (ConnectError)), application et Caddy sains en local → injoignable de l'extérieur, aucune relance (épisode ouvert)
watchdog : épisode « injoignable de l'extérieur » fermé — 10/12/2026 06:46:57 UTC → 10/12/2026 07:16:57 UTC (30 min)
```

### Configuration

Dans `/opt/casaguide/backend/.env` (jamais committé) :

```
CASAGUIDE_OPS_EMAIL=andre@exemple.com     # destinataire des alertes (sinon : journalisé seulement)
```

Réglages facultatifs (défauts entre parenthèses) : `CASAGUIDE_WATCHDOG_THRESHOLD`
(3), `CASAGUIDE_WATCHDOG_COOLDOWN_S` (600), `CASAGUIDE_WATCHDOG_TIMEOUT_S` (8),
`CASAGUIDE_WATCHDOG_URL` (`https://holaguia.com/health`),
`CASAGUIDE_WATCHDOG_APP_URL` (`http://127.0.0.1:8000/health`, OPS-9 — doit suivre
`--host/--port` de `ops/casaguide.service`),
`CASAGUIDE_WATCHDOG_HISTORY` (`/var/lib/casaguide/watchdog-restarts.jsonl`),
`CASAGUIDE_WATCHDOG_CADDY_URL` (`http://127.0.0.1:80/`),
`CASAGUIDE_WATCHDOG_STATE` (`/run/casaguide-watchdog.json`).

### Installation

`deploy.sh` synchronise les unités (`sync_systemd_units`) : il copie
`ops/casaguide-watchdog.{service,timer}` vers `/etc/systemd/system/`, recharge
systemd et active le timer — **si** il dispose du sudo non-interactif. Le sudoers
applicatif étant restreint (`systemctl restart casaguide` seul), `deploy.sh` affiche
sinon les commandes à lancer **une fois** à la main :

```bash
sudo cp /opt/casaguide/ops/*.service /opt/casaguide/ops/*.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now casaguide-watchdog.timer
```

> Le watchdog tourne en **root** (il doit pouvoir redémarrer `casaguide` ET `caddy`).

Vérifier : `systemctl list-timers | grep watchdog`. Test manuel (root) :
`/opt/casaguide/.venv/bin/python /opt/casaguide/ops/watchdog.py`.

### Juge de paix (gel simulé)

```bash
pgrep -af 'uvicorn'                 # repérer le PID
sudo kill -STOP <pid>              # geler uvicorn (ni mort ni sain : gelé)
```

En ≤ 3-4 min : le journal du watchdog signale 3 échecs, `casaguide` est redémarré,
un email arrive. (`sudo kill -CONT <pid>` pour dégeler si le restart n'a pas déjà
recréé le process.)

---

## 3. Supervision externe (UptimeRobot) — le vrai œil

Le watchdog local ne voit pas une panne qui l'empêcherait lui-même de tourner
(serveur éteint, réseau coupé). Il faut un **œil depuis Internet**. UptimeRobot
gratuit suffit (50 moniteurs, intervalle 5 min, alertes email ; bonus : expiration
TLS et domaine). **La création du compte et la configuration sont le geste d'André**,
pas celui de Code. Dix minutes, pas à pas :

1. **Compte** — créer un compte gratuit sur https://uptimerobot.com (email d'André).
   Confirmer l'email.

2. **Contact d'alerte** — *My Settings → Alert Contacts* : vérifier que l'email
   d'André est bien un contact actif (il l'est par défaut). Optionnel : ajouter
   l'app mobile UptimeRobot (notification push) — *Add Alert Contact → Mobile*.

3. **Moniteur `/health`** — *Dashboard → + New Monitor* :
   - **Monitor Type** : `HTTP(s)` — mais on veut vérifier le CONTENU, donc choisir
     **`Keyword`** si proposé (sinon HTTP(s), puis activer le mot-clé plus bas).
   - **Friendly Name** : `Holaguia /health`.
   - **URL (or IP)** : `https://holaguia.com/health`.
   - **Keyword type** : `exists` (alerte si le mot-clé **manque**).
   - **Keyword value** : `ok` (présent dans `{"status": "ok", …}`).
     Ainsi un **503** — base KO, corps `{"status": "error", …}` — déclenche l'alerte
     alors même que le serveur HTTP répond : on surveille la *santé*, pas juste le port.
   - **Monitoring Interval** : `5 minutes` (offre gratuite ; 1 min sur les offres
     payantes si un jour besoin).
   - **Alert Contacts To Notify** : cocher l'email d'André (+ l'app mobile si ajoutée).
   - **Create Monitor**.

4. **Certificat TLS & domaine** — dans les réglages du moniteur (ou *Settings →
   SSL*), activer **SSL/TLS certificate expiry** (alerte ~30 j avant expiration) et,
   si disponible, **Domain expiry**. La même sonde surveille donc HTTPS + validité du
   certificat Let's Encrypt et l'échéance de `holaguia.com`.

5. **Tableau de bord vert** — après quelques minutes, le moniteur doit être **Up**
   (vert). C'est la ligne de base.

6. **Test d'alerte** — deux façons de provoquer une notification pour vérifier la
   chaîne :
   - *Dashboard → le moniteur → Pause* pendant ~2 min puis *Resume* (certaines
     offres envoient un « paused/started ») ; **ou**
   - la façon franche : sur le serveur, `sudo systemctl stop casaguide` 2 min → le
     `/health` renvoie 502/503, le mot-clé `ok` disparaît → UptimeRobot alerte ;
     `sudo systemctl start casaguide` pour rétablir. (Le watchdog local le
     relancerait de toute façon en ≤ 4 min.)

À la première alerte reçue (email + push), la boucle est bouclée : **la prochaine
fois que le site « ne charge pas », on saura en trente secondes de quel côté est la
panne** — et, la plupart du temps, le watchdog l'aura déjà relancé.

---

### Où regarder quand ça sonne

| Symptôme | Commande |
|---|---|
| UptimeRobot alerte, watchdog silencieux | `curl -s https://holaguia.com/health` (depuis ailleurs) ; probable réseau/box côté serveur |
| Watchdog a redémarré (email reçu) | `journalctl -u casaguide-watchdog -n 50` puis `journalctl -u casaguide -n 100` |
| `/health` = 503 « database » | `systemctl status postgresql` ; `journalctl -u postgresql -n 50` |
| Caddy muet | `systemctl status caddy` ; `journalctl -u caddy -n 50` |

---

## 4. Journal des modifications (V2-92)

Chaque modification du contenu visible d'un guide est **datée, rattachée à sa source
et réversible** : table `content_changes` (migration 043), écrite par le déclencheur
PostgreSQL `trg_pois_journal` — jamais par le code applicatif, si bien qu'aucun chemin
d'écriture sur `pois` ne peut y échapper.

### Ce qui est tracé

| Événement | Ligne | Condition |
|---|---|---|
| Changement de statut | `status` (`{status, status_by, status_at}` avant/après) | toujours |
| Champ modifié | `update`, une ligne par champ, `old_value`/`new_value` | fiche retenue (`approved`/`edited`) avant OU après, valeur réellement changée |
| Création | `create` + instantané complet | fiche née retenue (lieu saisi à la main) |
| Suppression | `delete` + instantané complet (de quoi la recréer) | fiche retenue |
| Annulation | `revert`, `reverts_id` = la ligne annulée | toujours |

Champs suivis : ceux de `enrich.locks.LOCKABLE_FIELDS` (éditables + `geom`, noté
`{"lat","lon"}`), plus `source_ref` (V2-94, `journal.EXTRA_TRACKED` : le rattachement à
un remplaçant, § 6). **Pas** tracés : distances, `fetched_at`, `updated_at`,
`completion_meta`, `human_fields`, `status_by`, `status_at`, ni les colonnes
de contrôle `last_checked_at` / `last_attempt_at` / `source_state` / `source_state_since`
(V2-93/94, bruit). Une fiche `suggested`
rafraîchie à chaque moisson n'écrit **rien**. Hors périmètre : traductions
(dérivées), sections (écrites par le seul propriétaire), `area_facts` (mission à
venir : leur rafraîchissement passe par des appels IA) et
**jamais** `property_secrets`. Supprimer un logement supprime son journal.

### Les quatre auteurs (`actor`)

Le journal établit **qui** a écrit — y compris à des fins fiscales : le contenu est
modifié par le système ou par le propriétaire, jamais par l'exploitant de sa propre
initiative.

| Auteur | Qui | Posé par |
|---|---|---|
| `system` | le pipeline, les tâches automatiques (défaut si rien n'est déclaré) | `journal.bind` (pipeline : + `job_id`, un `batch_id` par exécution) |
| `judge` | le juge IA (offre Guide Voyageur) | `db.apply_judge_verdict` |
| `owner` | le propriétaire (édition, création, Approuver/Rejeter) | `repo.edit_poi`, `create_manual_poi`, `set_poi_status` |
| `support` | l'exploitant, **à la demande expresse d'un propriétaire** | `ops/revert_changes.py` |

L'auteur est une variable de **transaction** (`holaguia.actor`, `holaguia.batch_id`,
`holaguia.job_id`) — jamais de session.

### Consulter

```sql
SELECT id, created_at, action, field, old_value, new_value, actor, batch_id
FROM content_changes WHERE property_id = '<uuid>' ORDER BY id DESC LIMIT 50;
```

Côté propriétaire : `GET /api/properties/{id}/changes?poi_id=&limit=&before_id=`.
L'identifiant du lot d'une exécution du pipeline figure dans la ligne de progression
`▶ Enrichissement … — job <uuid>, lot <uuid>`.

### Annuler

```bash
/opt/casaguide/.venv/bin/python /opt/casaguide/ops/revert_changes.py --batch <uuid> --dry-run
/opt/casaguide/.venv/bin/python /opt/casaguide/ops/revert_changes.py --batch <uuid>
/opt/casaguide/.venv/bin/python /opt/casaguide/ops/revert_changes.py --change <id>
```

`--dry-run` joue exactement la même logique puis ROLLBACK : le plan affiché est celui
qui serait appliqué. Règles : seules les lignes `system`/`judge` s'annulent (une saisie
`owner` est refusée) ; **rien n'est restauré** si la valeur a changé depuis
(`value_changed`) ou si le champ est passé dans `human_fields` (`human_locked`) ; une
ligne ne s'annule qu'une fois (`already_reverted`, garanti par un index unique) ; un
lot s'annule du plus récent au plus ancien, en entier, conflits compris. Annuler une
suppression recrée la fiche avec son identifiant d'origine. Code de sortie 4 s'il
reste des conflits ou refus.

---

## 5. Revérification nocturne des lieux (V2-93)

Un horaire corrigé dans OpenStreetMap atteint désormais un guide publié. Chaque nuit
(`casaguide-refresh-pois.timer`, 02:15 Europe/Madrid), `ops/refresh_pois.py` relit
chaque lieu retenu **auprès de sa source d'origine, par identifiant**, et reporte les
trois champs simples. Aucun appel IA (aucune ligne `api_costs`).

### Ce qui est revérifié

| | Périmètre |
|---|---|
| Logements | `status='published'`, hors `guest_guide` (instantané acheté à vie) et hors `demo` |
| Fiches | `approved` / `edited`, `source` = `osm` ou `overture`, `source_ref` non NULL |
| Champs | `phone`, `website`, `opening_hours` — rien d'autre (nom, adresse, position, description, coup de cœur intouchés) |
| Non revérifiables | fiches `web`, `claude`, `owner` (aucun identifiant à réinterroger) : comptées, jamais touchées |

Un logement est **dû** quand une de ses fiches n'a jamais été tentée ou ne l'a pas été
depuis plus de `CASAGUIDE_REFRESH_MAX_AGE_DAYS` (7 j) : le timer tourne chaque nuit mais
ne traite que les dus, la charge s'étale d'elle-même. **V2-94** : l'âge se lit sur la plus
récente de `last_checked_at` (dernier contrôle RÉUSSI) et `last_attempt_at` (dernière
tentative, même impossible — Overture hors cache). Avant ce correctif, « TEST-52 Murcia »
était recontrôlé chaque nuit : ses 4 fiches Overture hors cache ne recevaient jamais de
date. Une panne réseau, elle, ne date rien (le logement est repris la nuit suivante).

**Sources.** OSM : Overpass `node(id:…)`/`way(id:…)`/`relation(id:…)`, paquets de
`CASAGUIDE_REFRESH_BATCH_SIZE` (100 — un logement typique de ~125 fiches en deux
requêtes ; une requête par identifiant ne coûte presque rien au serveur, la borne tient
à la taille de la réponse et au coût d'un paquet perdu), miroirs et backoff habituels.
Une réponse 200 est **refusée** (miroir suivant, puis échec du logement s'il n'y en a
aucune d'utilisable) si elle porte une erreur d'exécution (`remark` : résultat partiel)
ou si les données du miroir ont plus de `CASAGUIDE_REFRESH_MAX_SOURCE_LAG_HOURS` (48 h)
de retard (`osm3s.timestamp_osm_base`) : un miroir périmé fait passer un lieu récent
pour disparu et un lieu supprimé pour présent — constaté le 22/11/2026 sur un des
miroirs publics. Overture : relu
par identifiant GERS **dans le cache de zone local uniquement** — hors zone en cache,
la fiche est « non contrôlée » (jamais de lecture S3).

### La règle de report (`enrich/locks.plan_refresh`)

Pour chaque champ : verrouillé par un humain (`human_fields`) ⇒ rien ; source muette ⇒
rien (une source muette n'efface jamais) ; valeur identique ⇒ rien ; sinon ⇒ la valeur
de la source. Un téléphone venu d'Overture ou de la complétion web sur une fiche OSM est
remplacé si OSM en donne un aujourd'hui, conservé si OSM reste muet. **Même règle** au
ré-enrichissement à la demande (`db.upsert_pois`). Un champ **vidé** par le propriétaire
est verrouillé : le système ne le remplit plus.

### Lieu fermé, disparu ou requalifié

**Constaté, jamais retiré par le seul constat** : `pois.source_state` = `closed` (OSM
`is_closed` : fermé, désaffecté, date de fin passée…), `missing` (l'élément n'existe
plus) ou `requalified` (OSM a CHANGÉ, voir ci-dessous) ; `source_state_since` = depuis
quand ; la fiche reste `approved` et servie. Aucun champ n'est reporté depuis un élément
fermé, disparu ou requalifié. La suite — remplaçant, file de validation, juge — est au
§ 6.

**Requalifiée ou hors critères (V2-94b).** Comparer une fiche aux règles du jour ne dit
pas que la source a changé : nos règles se sont durcies au fil des missions (V2-44
aéroports, M-01 marchés…). Recette du 30/11 sur le logement de test : 8 fiches
« requalifiées » selon V2-94, dont UNE seule avait changé dans OSM. Depuis V2-94b, chaque
contrôle réussi d'une fiche OSM relève ses étiquettes (`pois.source_tags`, colonne de
contrôle : ni journal, ni `updated_at` ; NULL = jamais relevé, inchangée si l'élément a
disparu) et `refresh.classify_category` rejoue les règles d'AUJOURD'HUI sur l'ancien
relevé (`prev`) et le nouveau (`cur`) :

| Situation | Résultat |
| --- | --- |
| `cur` satisfait la catégorie | `ok` |
| `prev` existe, `prev ≠ cur`, `prev` satisfaisait, `cur` non | **`requalified`** : OSM a changé |
| `cur` ne satisfait pas, tout autre cas (`prev` absent, identique, ou ne satisfaisait déjà pas) | `ok` + **hors critères** |

Un durcissement de nos règles donne « ne satisfaisait déjà pas » des deux côtés : jamais
`requalified`. Rien de cela si le propriétaire a classé le lieu (`category_code` dans
`human_fields`), ni hors OSM. Un épisode `requalified` en cours le reste tant que
l'élément ne correspond pas (le relevé suivant, identique, ne le fait pas basculer
« hors critères » avant le délai de persistance). Une fiche **hors critères** reste
`ok` : ses horaires, téléphone et site suivent la source ; la suite est au § 6 (motif
`criteria`).

```sql
SELECT name, source_ref, source_state, source_state_since FROM pois
WHERE property_id = '<uuid>' AND source_state IN ('closed', 'missing', 'requalified');
```

### Lire un passage

Un job `enrichment_jobs` par logement (`trigger='refresh'`, **hors quota** du
propriétaire) ; bilan dans `steps.refresh` : `checked`, `modified` (fiches),
`modified_by_field`, `closed`, `missing`, `locked_skipped` (la source dit autre chose mais
le champ est verrouillé), `not_recheckable`, `not_checked` (Overture hors cache), et depuis
V2-94 `requalified`, `relinked`, `reviews_opened`, `reviews_judged`, `would_remove`,
`removed`, `reviews_obsolete` (§ 6), et depuis V2-94b `criteria` (hors critères),
`rematch_searches` (recherches de remplaçant lancées), `reviews_opened_by_reason`. La
dernière ligne de `ops/refresh_pois.py` totalise requalifiées / hors critères /
recherches / demandes par motif. Chaque
modification est une ligne `update` du journal (§ 4), auteur `system`, avec le lot et
le job du passage. `last_checked_at` est posé sur toute fiche contrôlée ; une écriture
qui ne change que ces colonnes ne bouge pas `updated_at`.

```bash
# Passage à blanc (lectures réseau réelles, AUCUNE écriture, bilan identique) :
/opt/casaguide/.venv/bin/python /opt/casaguide/ops/refresh_pois.py --dry-run --max-properties 3
# Un logement, à la main (quel que soit l'âge de ses contrôles) :
/opt/casaguide/.venv/bin/python /opt/casaguide/ops/refresh_pois.py --property <uuid>
```

**Échec.** Un échec réseau sur un logement n'arrête pas les suivants : son job passe
`failed` avec la cause, rien n'est écrit sur ses fiches (`last_checked_at` non posé), il
est repris la nuit suivante. Code de sortie 1 s'il y a eu au moins un échec (visible
dans `systemctl status casaguide-refresh-pois`).

**Nouvelles tentatives polies (V2-93b).** La nuit, personne n'attend : la revérification
a sa propre politique, distincte de la moisson interactive (qui garde 2 passes et 2 s / 4 s,
un propriétaire attend devant son écran) :

| Réglage | Défaut | Rôle |
|---|---|---|
| `CASAGUIDE_REFRESH_OVERPASS_ATTEMPTS` | 4 | tentatives par requête |
| `CASAGUIDE_REFRESH_OVERPASS_BACKOFF` | 30 s | attente de base, **doublée** à chaque échec : 30, 60, 120 s |
| `CASAGUIDE_REFRESH_PROPERTY_PAUSE` | 5 s | pause entre deux logements |
| `CASAGUIDE_OVERPASS_RETRY_AFTER_MAX` | 120 s | plafond de `Retry-After` (prioritaire sur l'attente croissante) |

Toutes ces attentes se font **transaction fermée** (acquis V2-93). Un échec transitoire
épuisé (503, 504, réseau) reste **isolé** : le logement suivant est tenté. En revanche un
refus **du compte** (`quota_exceeded`, 401, 403 — voir `docs/deploiement.md` § 1.16)
**arrête le passage** : les logements restants échoueraient tous, ils sont listés « non
tenté » (aucun job, aucune écriture), le bilan dit « Passage ARRÊTÉ … », code de sortie 1.
Le bilan final donne aussi le **nombre de requêtes Overpass envoyées** (suivi du quota).

### Recette de l'instance à clé — `ops/overpass_compare.py`

Le moteur d'overpass.ch est une **réécriture compatible** d'Overpass, pas l'original.
La référence est **notre base** : les fiches OSM retenues ont été récoltées pendant des
mois sur les serveurs d'origine ; l'instance à clé doit les retrouver. Seule l'instance à
clé est interrogée (sans clé configurée : refus, code 2, aucune requête). **Lecture
seule** : transaction `read_only` annulée avant tout appel réseau, aucun job, aucune
écriture.

```bash
# recette de production (tous les logements publiés hors démonstration)
/opt/casaguide/.venv/bin/python /opt/casaguide/ops/overpass_compare.py --all \
    --include-guest --json /tmp/recette_overpass.json
# un logement
/opt/casaguide/.venv/bin/python /opt/casaguide/ops/overpass_compare.py --property <uuid>
# réponse réelle du fournisseur à une clé refusée (1 requête, clé factice fixe)
/opt/casaguide/.venv/bin/python /opt/casaguide/ops/overpass_compare.py --check-auth
```

Options : `--include-guest` ajoute les guides voyageur (plus de zones géographiques) ;
`--max-requests N` plafonne le passage (défaut 2000 ; atteint ⇒ arrêt propre, bilan
marqué **PARTIEL**, logements restants « non traité ») ; `--json <fichier>` écrit le
bilan détaillé (chaque requête, sa date de données, chaque fiche manquée) en plus du
résumé.

**Rappel.** Pour chaque catégorie qui a des fiches retenues `source='osm'`, la requête
de moisson est rejouée telle que le pipeline la construit aujourd'hui (mêmes sélecteurs,
y compris ceux du pays, même palier, même délai). Règle des rayons, le pipeline étant
adaptatif : une fiche située dans le rayon de **départ** de sa catégorie
(`min(préférence, 5 km)` ; la préférence entière pour l'aéroport, palier lointain) est
attendue dans la requête de départ ; au-delà, dans la requête d'**escalade** (rayon
maximal du seed). Le rappel se mesure sur les **éléments bruts** rendus par le serveur,
avant plafonds, dédoublonnage et minimums : une fiche écartée par une règle de sélection
n'est jamais comptée comme une faute du moteur. Chaque fiche non retrouvée est
réinterrogée par identifiant et classée :

| Classe | Critère | Lecture |
| --- | --- | --- |
| `supprime` | l'élément n'existe plus | OSM a changé ; moteur hors de cause |
| `ferme` | étiquettes de fermeture (`is_closed`) | idem |
| `requalifie` | existe, mais ne correspond plus à la catégorie | étiquettes modifiées dans OSM |
| `hors_rayon` | correspond, mais plus loin que le rayon interrogé | position OSM ou paramètres changés |
| `inexplique` | existe, correspond, dans le rayon, absent de la réponse | **moteur suspect** |

Chaque `inexplique` est imprimé avec son identifiant, son nom, sa catégorie, sa distance
et le **texte exact** de la requête qui aurait dû le rendre : la rejouer à la main, puis
trancher sur l'API OSM principale
(`https://api.openstreetmap.org/api/0.6/<type>/<id>/history`). Les autres classes se
vérifient de la même façon (`410` = supprimé ; l'historique montre la version qui a
changé les étiquettes).

**Couverture.** Chaque forme de requête de `enrich/overpass.py` est appelée comme le
pipeline l'appelle : `fetch_grouped` (paliers de départ, palier lointain, escalade),
`fetch_category`, `fetch_named_sorties`, `fetch_natural_places`, `nearby_neighborhoods`,
`fetch_by_refs`. Pour chaque requête : statut HTTP (essais compris), `remark` d'erreur ou
de délai dépassé, `osm3s.timestamp_osm_base` présent et lisible, nombre d'éléments. Un
zéro là où le logement a des fiches de cette provenance est une anomalie. « Formes non
couvertes » nomme une forme qu'aucun logement du passage n'a exercée (l'escalade ne
part qu'en zone peu dense).

**Consommation et fraîcheur.** Par logement et au total : requêtes (moisson /
revérification), durée, date des données de chaque réponse (détail dans le JSON) et
retard maximal sur l'heure courante. Ordre de grandeur mesuré : ~15 requêtes par
logement de 125 fiches (rappel ~4, couverture ~11).

**Code de sortie** : 0 recette complète sans anomalie ; 1 au moins un `inexplique`, une
forme en anomalie, une fiche non classée, ou bilan partiel ; 2 refus (pas de clé,
logement introuvable, rien à tester). La clé n'est jamais imprimée (sortie et JSON
passent par le masquage).

### Annuler un passage — et pourquoi la valeur revient

```bash
/opt/casaguide/.venv/bin/python /opt/casaguide/ops/revert_changes.py --batch <lot> --dry-run
/opt/casaguide/.venv/bin/python /opt/casaguide/ops/revert_changes.py --batch <lot>
```

Le retour arrière restaure l'ancienne valeur, **mais le passage suivant la remodifie** :
c'est attendu, la source dit toujours la nouvelle valeur et le champ n'est pas
verrouillé. Pour figer l'ancienne valeur, c'est au **propriétaire** de la saisir (son
édition verrouille le champ). Un retour arrière sert donc à réparer une erreur
ponctuelle (source vandalisée, bug), pas à refuser durablement une donnée de la source.

---

## 6. Lieux disparus ou requalifiés : remplaçant, file de validation, juge (V2-94)

**Invariant : un lieu n'est retiré d'un guide que par le propriétaire, ou par le juge
au-dessus du seuil quand aucune garde ne s'applique ; jamais par le seul constat de la
source.** Et tant que `CASAGUIDE_REVIEW_AUTO_APPLY=0` (défaut), RIEN n'est retiré : le
juge rend son avis, il est enregistré, et la fiche reste affichée.

Pourquoi : « disparu à la source » ne veut pas dire « lieu fermé ». La recette du 23/11
(50 guides, 4 081 fiches) a classé 14 fiches supprimées et 15 requalifiées, dont
« Aéroport de Sion » (`relation/8904897`, supprimée d'OSM — l'aéroport existe toujours)
et « Aéroport international de Genève » (requalifiée) : l'objet OSM avait été remplacé
ou réétiqueté, pas le lieu.

### Ordre de traitement d'une fiche à problème (dans `refresh_property`)

1. **Requalification** (§ 5).
2. **Remplaçant** (`enrich/rematch.py`, fiches OSM `missing` ou `requalified`, **à chaque
   contrôle tant que le constat dure** ; fiche hors critères : **une seule fois**, voir
   « Motif `criteria` ») : Overpass autour de la fiche, sélecteurs de la
   moisson pour sa catégorie, rayon `CASAGUIDE_REMATCH_RADIUS_M` (300 m) ou
   `CASAGUIDE_REMATCH_RADIUS_LARGE_M` (2 000 m) pour `CASAGUIDE_REMATCH_LARGE_CATEGORIES`
   (aéroport, gare, hôpital, centre commercial, plage). Écartés : l'élément d'origine, les
   fermés, ceux qui ne correspondent pas à la catégorie, les sans-nom. Score =
   `fusion.name_similarity` sur le nom et la variante locale (`_name_local`).
   **Rattachement** si et seulement si EXACTEMENT un candidat atteint
   `CASAGUIDE_REMATCH_MIN_SIMILARITY` (0,85) et que le nom de la fiche n'est pas
   générique : `source_ref` prend la nouvelle valeur, `source_state='ok'`, rien d'autre ;
   les trois champs simples suivent la nouvelle source au même passage, sous les verrous.
   Une ligne de journal `update` `source_ref` (auteur `system`, lot de la nuit),
   annulable par `ops/revert_changes.py --change <id>`.
   - Remplaçant déjà présent comme **autre fiche retenue** : pas de rattachement, demande
     `duplicate` (constat factuel, sans juge).
   - Présent comme fiche `suggested`/`rejected` : pas de rattachement, la demande part au
     propriétaire (`must_ask_owner`, `evidence.replacement_existing`).
   - Recherche en échec réseau : rien n'est ouvert ce soir-là pour cette fiche.
3. **Persistance** : une demande n'est ouverte que si le constat dure depuis
   `CASAGUIDE_REVIEW_MIN_DAYS` (7 j : vu à deux contrôles hebdomadaires).
4. **Juge** (`judge.build_removal_prompt`, recherche web) puis **application**.

### Motif `criteria` — fiche hors critères (V2-94b)

Une fiche retenue autrefois, que les règles d'aujourd'hui écartent sans que la source ait
changé (base aérienne militaire, aérodrome sans IATA, agence immobilière classée
« marché »…). La question n'est pas son existence mais sa pertinence : elle revient au
propriétaire, pas au juge.

1. Remplaçant cherché **une fois** (cas visé : l'aéroport dont l'ancien objet a été
   réétiqueté et qui existe sous un autre). Rattachement : mêmes règles qu'au point 2.
2. À défaut : demande `reason='criteria'` ouverte **le jour même** (pas de délai : ce
   n'est pas un constat transitoire), `must_ask_owner = true`, `evidence.criteria` =
   `{tags, rule}` — étiquettes relevées et règle qui écarte l'élément
   (`no_category_tag`, `disqualified`, `airport_not_public`, `airport_no_scheduled`
   — V2-96, aéroport sans vols réguliers —, `specific_rule`) —, plus
   les candidats remplaçants examinés.
3. **Jamais de juge** (aucun appel IA, aucune ligne `api_costs`), **jamais appliquée
   automatiquement**, même avec `CASAGUIDE_REVIEW_AUTO_APPLY=1`.
4. **Une seule fois par fiche** : dès qu'une demande `criteria` existe, quel que soit son
   état, aucune autre de ce motif ne s'ouvre ni aucune nouvelle recherche n'est lancée
   (la demande mémorise la tentative). « Garder » (`dismiss`) vaut donc pour toujours.
   Un FAIT ultérieur (requalifiée, disparue, fermée) ouvre sa propre demande.
5. Une demande `criteria` en attente devient `obsolete` si l'élément correspond de
   nouveau, ou s'il est disparu, fermé ou requalifié (autre fait, autre demande).

### La file — `poi_reviews` (migration 045)

| `state` | Sens |
|---|---|
| `pending` | en attente (une seule par fiche, garanti par un index unique) ; la fiche reste affichée |
| `auto_applied` | retirée par le juge (AUTO_APPLY=1) ; annulable (`undo`) |
| `accepted` | retrait accepté par le propriétaire |
| `dismissed` | le lieu est gardé — par le propriétaire (`resolved_by='owner'`) ou par le juge (`'judge'`, V2-95) ; vaut pour CET épisode (`source_state_since`) : pas de réouverture ni d'appel au juge tant que l'épisode dure ; un nouvel épisode rouvre |
| `merged` | (V2-95, migration 047) le propriétaire a fusionné la fiche avec son remplaçant présent comme fiche non retenue |
| `obsolete` | l'état est redevenu `ok`, ou la fiche n'est plus retenue (`resolved_by='system'`) |

**Gardes** (`evidence.guards`, `must_ask_owner`) — demande TOUJOURS posée au propriétaire,
quel que soit le juge : fiche avec un champ dans `human_fields` ; catégorie vitale
(`hospital`, `pharmacy`, `police` — plancher V2-80) ; retrait qui viderait la catégorie du
guide ; remplaçant présent comme fiche non retenue. Recalculées au moment d'appliquer.

**Juge.** Sortie JSON stricte validée (`verdict` remove|keep, `confidence` 0–1, `reason`,
`evidence_url` http(s) ou null) ; toute réponse non conforme ou tout échec laisse la
demande `pending` sans avis (`evidence.judge_error`) — rien n'est retiré. Coûts dans
`api_costs` (`operation='review'`, job de la nuit), essais ratés compris. Plafond
`CASAGUIDE_REVIEW_MAX_AI_CALLS` (20) **par passage** : au-delà, jugé une nuit suivante.

**Application.** `remove` à confiance ≥ `CASAGUIDE_REVIEW_REMOVE_THRESHOLD` (0,90), sans
garde : avec AUTO_APPLY=1, fiche `rejected` (`status_by='judge'`, journal `judge`),
demande `auto_applied` ; avec AUTO_APPLY=0, `evidence.would_auto_apply=true` et rien
d'autre. Une demande `duplicate` sans garde suit la même règle, au nom du système :
`status_by='system'`, journal `system` (V2-95, migration 047 ; le juge n'y intervient pas).

**Clôture par le juge (V2-95, règle symétrique).** `keep` à confiance ≥
`CASAGUIDE_REVIEW_KEEP_THRESHOLD` (0,90) ⇒ demande `dismissed`, `resolved_by='judge'`,
`evidence.closed_by_judge=true` ; la fiche n'est pas touchée, aucune ligne de journal ; le
propriétaire n'est pas sollicité. **Quel que soit AUTO_APPLY** (rien n'est retiré) et
**malgré** les gardes `human_fields` / catégorie vitale / dernière de sa catégorie (elles
protègent d'un retrait). **Jamais** avec une garde de remplaçant (`replacement_existing`,
motif `duplicate`) : une action du propriétaire est attendue. `keep` ou `remove` sous leur
seuil ⇒ `pending`. Bilan : `reviews_kept`.

**Fusion (V2-95).** `POST …/reviews/{rid}/merge`, pour une demande dont le remplaçant
existe comme AUTRE fiche `suggested`/`rejected` du logement. Une transaction : fiche non
retenue supprimée (non journalisée : elle n'était pas dans le guide) ; la fiche retenue
prend son `source_ref` (journal `owner`), `source_state='ok'`, `source_state_since` /
`last_checked_at` = maintenant, `source_tags` = ceux de la fiche supprimée (NULL s'ils
n'ont jamais été relevés — jamais ceux de l'ancien objet) ; demande `merged`. Rien d'autre
ne change. 409 si la fiche non retenue porte des `human_fields`, s'il n'y a pas de
remplaçant de ce type, si la demande n'est plus `pending`. Un remplaçant RETENU (motif
`duplicate`) ne se fusionne pas : `accept` retire l'ancienne fiche.

| Réglage | Défaut |
|---|---|
| `CASAGUIDE_REMATCH_RADIUS_M` / `_LARGE_M` | 300 / 2000 |
| `CASAGUIDE_REMATCH_LARGE_CATEGORIES` | `airport,train_station,hospital,mall,beach` |
| `CASAGUIDE_REMATCH_MIN_SIMILARITY` | 0.85 |
| `CASAGUIDE_REVIEW_MIN_DAYS` | 7 |
| `CASAGUIDE_REVIEW_MAX_AI_CALLS` | 20 (par passage) |
| `CASAGUIDE_REVIEW_MAX_SEARCHES` | 4 (recherches web par appel) |
| `CASAGUIDE_REVIEW_REMOVE_THRESHOLD` | 0.90 |
| `CASAGUIDE_REVIEW_KEEP_THRESHOLD` | 0.90 (V2-95) |
| `CASAGUIDE_REVIEW_AUTO_APPLY` | 0 |

### Lire la file

```sql
SELECT r.id, p.name, r.reason, r.state, r.source_state_since, r.must_ask_owner,
       r.judge_verdict, r.judge_confidence, r.judge_reason,
       r.evidence->'guards' AS guards, r.evidence->'would_auto_apply' AS would,
       r.evidence->'replacement'->'candidates' AS candidats
FROM poi_reviews r JOIN pois p ON p.id = r.poi_id
WHERE r.state = 'pending' ORDER BY r.created_at;
```

Écran (V2-95) : panneau « À vérifier » et section « Retirés automatiquement » de la vue
des lieux (`frontend/js/components/reviews.js`). Pour une demande `criteria`, la règle
(`evidence.criteria.rule`, exposée en `criteria_rule`) s'affiche en clair sous le constat
(V2-95b) : `airport_not_public`, `airport_no_scheduled` (V2-96c : « Cet aéroport n'a pas,
ou presque pas, de vols réguliers. »), `no_category_tag`, `disqualified` ont un libellé ;
`specific_rule` ou une règle inconnue n'ajoutent rien ; compteur sur la carte du logement
(`/stats` → `reviews_pending`) et sur l'accès « Lieux suggérés ».

API propriétaire : `GET /api/properties/{id}/reviews?state=pending` (avec les actions
permises `can_accept` / `can_dismiss` / `can_merge` / `can_undo`, calculées côté serveur, et
`replacement_poi` : nom et statut de l'autre fiche), `GET …/reviews/summary` (`{pending}`),
`POST …/reviews/{rid}/accept | dismiss | merge | undo`. La liste des fiches expose
`source_state` et `last_checked_at` (mention « N'est plus suivi par sa source »).

### Passage à blanc

`--dry-run` fait les lectures Overpass (remplaçants compris), n'écrit rien et n'appelle
PAS le juge ; `--dry-run --with-judge` l'appelle réellement (payant ; coût affiché, non
écrit en base). Le détail de chaque fiche à problème s'affiche (`⚠ {…}` : état, candidats
remplaçants et scores, demande qui serait ouverte, avis du juge). Pour juger un constat
plus récent que 7 jours, poser `CASAGUIDE_REVIEW_MIN_DAYS=0` le temps de la commande.

### Activer le retrait automatique

L'écran existe depuis V2-95 (« Retirés automatiquement », bouton « Rétablir »). Activer
reste une décision séparée, après
lecture des avis accumulés (`would_auto_apply`) pendant la période d'observation :
`CASAGUIDE_REVIEW_AUTO_APPLY=1` dans `backend/.env`. Revenir à 0 suffit à l'arrêter ;
un retrait appliqué s'annule par `POST …/reviews/{rid}/undo` (ou
`ops/revert_changes.py --change <evidence.applied_change_id>`).


## 7. Aéroports utiles et rubrique chicha suspendue (V2-96)

Règle des aéroports, sources (OurAirports pour les vols réguliers, Wikidata pour la
fréquentation, V2-96c) et rafraîchissement : `docs/aeroports.md`.

Rubrique chicha : `CASAGUIDE_SHISHA_ENABLED` (défaut `0`) est la SEULE source de vérité.
À 0 : la passe web `shisha_bars` ne tourne pas (aucun appel IA, aucune ligne
`api_costs`, mémoire de secteur ni lue ni écrite) ; la catégorie `shisha` n'est
affichée nulle part (guides publics existants compris, liste et catégories du
propriétaire, carte, filtres, compteurs `/stats`, file « À vérifier ») ; ses fiches
restent en base, intouchées et sans journal ; elles ne sont plus revérifiées la nuit
et n'ouvrent aucune demande. Un bar à chicha d'OSM ne retombe pas dans « Bar » (le nom
suffit à l'en sortir tant que la rubrique est suspendue) ; un bar MIXTE par ses tags
(`cuisine=cocktail;shisha`) reste un bar. Le filtre est appliqué à la LECTURE
(`api/repo.hidden_categories`, `enrich/refresh`, `enrich/reviews`) : passer le réglage à
1 rétablit tout, sans migration. `tobacco_shop` (V2-89) n'est pas concerné.


## 8. Recette en une commande et copie hors site (OPS-8)

`sudo -u casaguide /opt/casaguide/ops/recette.sh` — rapport en **lecture seule**,
appelé aussi à la fin de `deploy.sh` (détail du contenu : `docs/deploiement.md`
§ 2sexies). Copie hors site des sauvegardes et restauration depuis Swiss Backup :
`docs/deploiement.md` § 5.1 et § 5.2.

### Ajouter une vérification (missions futures)

Dans `ops/recette.py`, écrire une fonction décorée `@check("Titre")`. Elle reçoit le
contexte `ctx` (`ctx.db` : connexion **lecture seule** ouverte à la demande ;
`ctx.run([...])` : commande avec délai ; `ctx.http_get(url)` ; `ctx.get("VAR")` :
environnement ; `ctx.now`, `ctx.app_dir`) et renvoie un `Section(lines, alerts)` :
`lines` s'affichent sous le titre, `alerts` rejoignent le bloc « À REGARDER ».

```python
@check("Traductions")
def check_translations(ctx):
    n = ctx.db.execute("SELECT count(*) AS n FROM section_translations "
                       "WHERE is_stale").fetchone()["n"]
    s = Section([f"périmées : {n}"])
    if n > 100:
        s.alerts.append(f"{n} traductions périmées")
    return s
```

Règles : aucune écriture (la base la refuserait de toute façon), aucun appel réseau
sortant ni payant, rien de secret dans `lines`/`alerts`, quelques dixièmes de seconde.
Une vérification qui lève une exception s'affiche « indisponible » et rejoint « À
REGARDER » sans arrêter les autres. Ajouter un test dans `backend/tests/test_recette.py`.

### Heures, dernier passage nocturne, contrôle « Contenu » (V2-98)

- **Heures** : le serveur est en UTC ; toutes les heures du rapport sont converties en
  **heure de Madrid** (`recette.REPORT_TZ`), l'en-tête le dit. Une date naïve est lue en UTC.
- **Revérification nocturne** : `ops/refresh_pois.py` écrit à chaque passage réel (pas en
  `--dry-run`) `backend/var/ops/refresh.json` (`CASAGUIDE_REFRESH_STATE`) — heure UTC avec
  fuseau, logements à contrôler, échecs, non tentés — **même à zéro logement**. La recette
  affiche ce dernier passage (alerte au-delà de 26 h), puis les derniers contrôles (jobs).
- **Contenu** : la recette rejoue la passe d'affichage réelle
  (`enrich/content_rules.prepare_guide_pois`) sur les fiches retenues des guides publiés et
  compte ce qui SURVIT : téléphones invraisemblables, noms locaux hors de propos, marchés
  hors critères (`market_name_rule`). « En base » = avant la passe (masqué à l'affichage) ;
  un marché d'un guide de logement avec une demande ouverte est « en attente du
  propriétaire ». Attendu : zéro affiché. Téléphones en base : `ops/fix_implausible_phones.py`
  (compte ; `--apply` écrit, journal `system`, un lot annulable).
- **V2-98b — chaque téléphone refusé est LISTÉ** (« téléphone refusé : « nom » (pays)
  numéro ») sous la ligne de compte : un vrai numéro refusé à tort se voit à chaque
  déploiement (constat 3/12 : V2-98 refusait la Police cantonale vaudoise, La Poste, un
  numéro avec poste). Règle corrigée : seulement une suite croissante/décroissante d'au
  moins 6 chiffres, ou un seul chiffre répété, dans le numéro national ; jamais en
  urgence/santé (`content_rules.PHONE_UNFILTERED_CATEGORIES`). Le rattrapage restaure
  aussi les numéros que V2-98 a vidés sur des fiches « suggested » remoissonnées
  (`_phone_rejected`, à défaut `source_tags` pour une fiche touchée depuis `--since`) —
  deux sections dans sa sortie : « retrait » et « restauration ».

### Watchdog : historique persistant

`/run/casaguide-watchdog.json` (compteur) vit en mémoire et disparaît au redémarrage de
la machine — celui du 03/12 l'aurait effacé. Chaque redémarrage automatique est donc
aussi ajouté à `/var/lib/casaguide/watchdog-restarts.jsonl`
(`CASAGUIDE_WATCHDOG_HISTORY`, une ligne JSON, lisible par `casaguide`), que la recette
lit pour « redémarrage automatique dans les 7 jours ». L'historique commence avec
OPS-8 : les redémarrages antérieurs n'y figurent pas.


## 9. Mémoire par lieu : lire, purger (V2-99b)

La mémoire par lieu (`enrich/place_memory.py`, migration 052) garde la description courte
d'un lieu et ses traductions pour les guides voyageur suivants du quartier. Réglages et
règles de fraîcheur : `docs/deploiement.md` § 1.17. Seule la **sortie des appels de
génération** (réponse de `describe_pois`, réponse du traducteur) y entre — jamais une
relecture de `pois`, `poi_translations` ou d'une section, donc jamais un texte humain.

### Lire

- **Recette**, section « Mémoire par lieu » : lieux en mémoire (commerce / stable), dont
  « rien à dire » (le modèle n'avait rien de propre à dire : mémorisé pour ne pas reposer
  la question), invalidés, traductions, âge du plus ancien, périmés par l'âge ou la
  version ; puis, pour le dernier guide voyageur : descriptions reprises / demandées,
  traductions de lieux reprises / segments envoyés au traducteur (lieux et sections).
- **Journal du job** : `steps.describe_pois.place_memory` = `{asked, reused,
  reused_empty, fresh, why_fresh: {absent, age, version, input, invalidated, refresh},
  outside, written}` ; `steps.translate.segments` = `{sections, pois}` et
  `steps.translate.place_memory` = `{reused, written}`.
- **Fiche** : `pois.completion_meta._place_memory = {id, how, v}` — `how` = `reused`
  (texte repris de la mémoire) ou `written` (la fiche l'a alimentée). Recopiée par une
  copie de guide.
- **Revérification nocturne** : `steps.refresh.place_memory_invalidated` et une ligne
  « Mémoire par lieu : N ligne(s) invalidée(s) » en fin de passage (« à invalider » en
  `--dry-run`, où rien n'est écrit).

### Purger une erreur mémorisée — `ops/purge_place_memory.py`

Une description fausse se propage à chaque guide voyageur suivant. À blanc par défaut :

```bash
# lieu OSM/Overture (toutes catégories)
sudo -u casaguide /opt/casaguide/.venv/bin/python /opt/casaguide/ops/purge_place_memory.py \
    --ref osm node/123456
# lieu trouvé sur le web : nom + position (rayon de la mémoire, ou --radius)
sudo -u casaguide /opt/casaguide/.venv/bin/python /opt/casaguide/ops/purge_place_memory.py \
    --name "Bar Manolo" --lat 37.9256 --lon -0.7217
```

La sortie liste les lignes trouvées (catégorie, description, langues traduites, âge,
version, état) et **les guides dont une fiche a reçu ce contenu**. Ajouter `--apply` pour
agir : la ligne est marquée invalidée (`invalidated_why = 'purge'`), **jamais supprimée** ;
le guide suivant redemandera la description (et la réécrira). **Aucune fiche de guide
n'est modifiée** : un guide voyageur vendu reste tel qu'il a été livré ; corriger une
fiche déjà servie reste un geste manuel, au cas par cas, à partir de la liste affichée.

