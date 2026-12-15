# Déploiement production Holaguia (M-11)

Runbook du déploiement sur VPS Infomaniak (Ubuntu 24.04, UE). Architecture
volontairement **simple, sans Docker** pour le MVP : PostgreSQL local, API
uvicorn gérée par systemd, Caddy en frontal.

```
Internet ──▶ Caddy (:80/:443, TLS)  ──▶ uvicorn 127.0.0.1:8000 (systemd)
                                              │
                                              ▼
                                    PostgreSQL 16 + PostGIS (socket local)
```

- **Serveur** : `ubuntu@179.237.85.250` (sudo sans mot de passe).
- **Utilisateur applicatif** : `casaguide` (non-root), code dans `/opt/casaguide`.
- **Dépôt** : `github.com/ajjvalentin/casaguide` (privé, deploy key en lecture seule).
- **URL de production** : `https://holaguia.com` (marque **Holaguia**, adresse
  canonique — M-28, HTTPS de confiance Let's Encrypt). `www.holaguia.com`,
  `holaguia.ch`, l'ancien domaine technique `guide.holaquetalimmo.es` (M-27) et
  l'ancienne adresse par IP `http(s)://179.237.85.250` redirigent tous en **301
  permanent** vers `holaguia.com` (liens/QR déjà partagés préservés). `holaguia.es`
  suivra dès que la délégation .es sera publiée (bloc prêt-commenté dans le
  Caddyfile ; cf. §4).

---

## 1. Provisionnement initial (une fois)

Tout se fait depuis `ssh -i ~/.ssh/casaguide_vps ubuntu@179.237.85.250`.

### 1.1 Système à jour + sécurité de base

```bash
sudo apt-get update && sudo apt-get -y upgrade        # applique les MàJ en attente
sudo apt-get -y install ufw fail2ban unattended-upgrades curl git

# Mises à jour de sécurité automatiques
sudo dpkg-reconfigure -f noninteractive unattended-upgrades

# Pare-feu : SSH + HTTP + HTTPS uniquement
sudo ufw default deny incoming
sudo ufw default allow outgoing
sudo ufw allow 22/tcp && sudo ufw allow 80/tcp && sudo ufw allow 443/tcp
sudo ufw --force enable

# fail2ban : protection SSH (jail sshd activée par défaut sur Ubuntu 24.04)
sudo systemctl enable --now fail2ban
```

### 1.2 Utilisateur applicatif

```bash
sudo adduser --system --group --home /opt/casaguide --shell /bin/bash casaguide
```

### 1.3 PostgreSQL 16 + PostGIS (accès local uniquement)

```bash
sudo apt-get -y install postgresql-16 postgresql-16-postgis-3 postgresql-client-16
```

PostgreSQL n'écoute que sur le socket local par défaut (`listen_addresses =
'localhost'`) — **jamais exposé**. Rôle + base (peer auth via l'utilisateur
système `casaguide`) :

```bash
sudo -u postgres createuser --createdb casaguide   # CREATEDB : nécessaire aux restaurations témoin
sudo -u postgres createdb --owner=casaguide casaguide
sudo -u postgres psql -d casaguide -c "CREATE EXTENSION IF NOT EXISTS postgis;"
```

La DSN applicative est `postgresql:///casaguide` (socket local, peer auth : le
service tourne sous l'utilisateur `casaguide` → mappé sur le rôle `casaguide`,
aucun mot de passe en base ni en clair).

### 1.4 Clé de déploiement GitHub (lecture seule)

Générer une paire dédiée sur le serveur, en tant que `casaguide` :

```bash
sudo -u casaguide ssh-keygen -t ed25519 -N '' -f /opt/casaguide/.ssh/id_ed25519 -C casaguide-vps
sudo -u casaguide cat /opt/casaguide/.ssh/id_ed25519.pub
```

➡ **Ajouter cette clé publique sur GitHub** : dépôt `casaguide` → *Settings →
Deploy keys → Add deploy key* (laisser « Allow write access » **décoché**).

Fiabiliser l'hôte GitHub :

```bash
sudo -u casaguide bash -c 'ssh-keyscan github.com >> /opt/casaguide/.ssh/known_hosts'
```

### 1.5 Clone du dépôt

```bash
sudo -u casaguide git clone git@github.com:ajjvalentin/casaguide.git /opt/casaguide/repo-tmp
# /opt/casaguide est le home ; on veut le code À la racine → on déplace le contenu
sudo -u casaguide bash -c 'shopt -s dotglob && mv /opt/casaguide/repo-tmp/* /opt/casaguide/ && rmdir /opt/casaguide/repo-tmp'
```

> Alternative propre : cloner directement dans `/opt/casaguide` s'il est vide
> (`git clone … /opt/casaguide`). Le home ayant déjà `.ssh`, on passe par un
> sous-dossier temporaire.

### 1.6 Python : venv + dépendances

```bash
sudo apt-get -y install python3-venv python3-pip
sudo -u casaguide python3 -m venv /opt/casaguide/.venv
sudo -u casaguide /opt/casaguide/.venv/bin/pip install --upgrade pip
sudo -u casaguide /opt/casaguide/.venv/bin/pip install -r /opt/casaguide/backend/requirements.txt
```

### 1.7 Schéma + seed + migrations

```bash
cd /opt/casaguide
sudo -u casaguide psql -d casaguide -v ON_ERROR_STOP=1 -f db/schema.sql
sudo -u casaguide psql -d casaguide -v ON_ERROR_STOP=1 -f db/seed.sql
for f in db/migrations/*.sql; do sudo -u casaguide psql -d casaguide -v ON_ERROR_STOP=1 -f "$f"; done
```

### 1.8 Configuration `backend/.env`

```bash
sudo -u casaguide cp /opt/casaguide/backend/.env.example /opt/casaguide/backend/.env
```

Éditer `/opt/casaguide/backend/.env` avec les valeurs de production :

```ini
CASAGUIDE_DB=postgresql:///casaguide
CASAGUIDE_JWT_SECRET=<openssl rand -hex 32 — généré sur le serveur>
CASAGUIDE_SECRET_KEY=<openssl rand -hex 32 — généré sur le serveur>
ANTHROPIC_API_KEY=REMPLACER_A_LA_MAIN          # ← fourni séparément par l'exploitant
MEDIA_ROOT=/opt/casaguide/backend/var/media
CASAGUIDE_PUBLIC_BASE_URL=https://holaguia.com  # QR imprimables / liens (M-28)
CASAGUIDE_CORS_ORIGINS=https://holaguia.com
```

Les clés JWT et SECRET sont générées **sur le serveur** (`openssl rand -hex 32`),
jamais committées. `ANTHROPIC_API_KEY` reste un **placeholder** tant que
l'exploitant ne l'a pas renseignée à la main (l'enrichissement IA est le seul à
en dépendre ; le reste de l'API fonctionne sans).

> `.env` (permissions 600, propriété `casaguide`) et `.env.deploy` (écrit par
> `deploy.sh`, contient `CASAGUIDE_ASSET_VERSION`) sont **hors dépôt** (.gitignore).

### 1.9 Service systemd (uvicorn)

```bash
sudo cp /opt/casaguide/ops/casaguide.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now casaguide
sudo systemctl status casaguide --no-pager
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8000/health   # → 200
```

Autoriser `casaguide` à redémarrer **uniquement** son service sans mot de passe
(nécessaire à `deploy.sh`) :

```bash
echo 'casaguide ALL=(root) NOPASSWD: /usr/bin/systemctl restart casaguide, /usr/bin/systemctl reload caddy' \
  | sudo tee /etc/sudoers.d/casaguide
sudo chmod 440 /etc/sudoers.d/casaguide
sudo visudo -c
```

### 1.10 Caddy (reverse proxy)

```bash
sudo apt-get -y install debian-keyring debian-archive-keyring apt-transport-https
curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | sudo gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' | sudo tee /etc/apt/sources.list.d/caddy-stable.list
sudo apt-get update && sudo apt-get -y install caddy

sudo cp /opt/casaguide/ops/Caddyfile /etc/caddy/Caddyfile
sudo caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
sudo systemctl reload caddy
```

Vérifier depuis l'extérieur : `curl -sI http://179.237.85.250/health`.

> **HTTPS auto-signé** : `https://179.237.85.250` répond avec un certificat
> `tls internal` (avertissement navigateur attendu, sans domaine). Le mode PWA
> hors-ligne complet (service worker) nécessite un HTTPS **de confiance** →
> arrivera avec le domaine + Let's Encrypt (§4).

### 1.11 Sauvegardes nocturnes

```bash
sudo cp /opt/casaguide/ops/casaguide-backup.service /etc/systemd/system/
sudo cp /opt/casaguide/ops/casaguide-backup.timer   /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now casaguide-backup.timer
sudo systemctl list-timers casaguide-backup.timer --no-pager
sudo systemctl start casaguide-backup.service      # test immédiat
ls -lh /opt/casaguide/backups/
```

La même unité enchaîne la **copie hors site** (OPS-8) : voir § 5.1. Sans
`CASAGUIDE_OFFSITE_REMOTE` dans `backend/.env`, la copie est sautée (« non
configurée ») et l'unité reste verte.

### 1.12 Relances de fin d'essai J-7 / J-2 (V2-18a)

Timer systemd quotidien (09:15) qui envoie les emails de relance aux essais
arrivant à échéance (`ops/send_trial_reminders.py`, idempotent : jamais deux fois
la même relance). Best-effort : un échec SMTP n'affecte **rien** (les droits
d'essai sont calculés à la lecture, pas par ce job).

```bash
sudo cp /opt/casaguide/ops/casaguide-trial-reminders.service /etc/systemd/system/
sudo cp /opt/casaguide/ops/casaguide-trial-reminders.timer   /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now casaguide-trial-reminders.timer
sudo systemctl list-timers casaguide-trial-reminders.timer --no-pager
# Test à blanc (n'envoie ni ne stampe) :
sudo -u casaguide /opt/casaguide/.venv/bin/python \
    /opt/casaguide/ops/send_trial_reminders.py --dry-run
```

À installer **une fois** (les migrations 009/010 sont appliquées automatiquement
par `deploy.sh`). Vérifier ensuite `journalctl -u casaguide-trial-reminders`.

### 1.13 Envoi automatique du guide à J-7 (V2-23d volet 2)

Timer systemd quotidien **09:00 heure de Madrid** qui envoie le guide du séjour 7
jours avant l'arrivée (`ops/send_guides.py`, idempotent : le registre `guide_sends`
est le verrou, jamais deux fois le même séjour). Best-effort : un échec SMTP sur un
séjour ne bloque pas les autres et est ré-essayé le lendemain (séjour encore dans la
fenêtre).

⚠ **Fuseau EXPLICITE** : `OnCalendar` sans suffixe est en heure **locale du
serveur**. Le timer fixe `09:00:00 Europe/Madrid` (systemd ≥ v240) → 09:00 Madrid
quel que soit le fuseau du VPS (souvent UTC), DST comprise. **Ne jamais retirer ce
suffixe.**

```bash
sudo cp /opt/casaguide/ops/casaguide-send-guides.service /etc/systemd/system/
sudo cp /opt/casaguide/ops/casaguide-send-guides.timer   /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now casaguide-send-guides.timer
sudo systemctl list-timers casaguide-send-guides.timer --no-pager  # colonne heure = Madrid
# Test à blanc (planifie sans envoyer ni tracer) :
sudo -u casaguide /opt/casaguide/.venv/bin/python \
    /opt/casaguide/ops/send_guides.py --dry-run
```

À installer **une fois** (la migration 025 est appliquée automatiquement par
`deploy.sh`). L'interrupteur `properties.auto_send_guide` est **activé par défaut**
sur tout l'existant (DEFAULT TRUE) — **pas de rattrapage post-migration** (§2bis).
Vérifier ensuite `journalctl -u casaguide-send-guides`.

### 1.14 Chien de garde des commandes voyageur (V2-64)

Timer systemd **toutes les 5 min** qui reprend toute commande voyageur PAYÉE restée
bloquée (`ops/recover_orders.py` → relance de la génération). C'est le **backstop
périodique** du chien de garde ; la reprise **immédiate** au redémarrage est faite par
l'app elle-même (lifespan). `deploy.sh` **installe et active ce timer
automatiquement** (`sync_units`) — l'installation manuelle n'est utile qu'en
provisionnement initial ou si `sync_units` n'a pas de sudo non-interactif :

```bash
sudo cp /opt/casaguide/ops/casaguide-recover-orders.service /etc/systemd/system/
sudo cp /opt/casaguide/ops/casaguide-recover-orders.timer   /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now casaguide-recover-orders.timer
sudo systemctl list-timers casaguide-recover-orders.timer --no-pager
# Test à blanc (liste les commandes reprenables sans rien relancer) :
sudo -u casaguide /opt/casaguide/.venv/bin/python \
    /opt/casaguide/ops/recover_orders.py --dry-run
```

Seuil d'ancienneté : `CASAGUIDE_GUEST_RECOVER_STALE_S` (45 min par défaut) — au-delà,
une commande `paid`/`generating` est considérée orpheline. C'est bien au-delà de toute
étape de génération (battement de cœur `updated_at` à chaque étape) → jamais de reprise
d'une commande réellement en cours.

### 1.15 Revérification nocturne des lieux (V2-93)

Timer systemd **chaque nuit à 02:15 heure de Madrid** (`ops/refresh_pois.py`) : il
revérifie auprès de leur source d'origine les lieux retenus des guides **publiés**
(jamais un guide voyageur ni la démonstration) et reporte `phone` / `website` /
`opening_hours` **sans jamais écraser une saisie du propriétaire**. Seuls les logements
dus (contrôle de plus de `CASAGUIDE_REFRESH_MAX_AGE_DAYS`, 7 j) sont traités. Aucun appel
IA ; un appel Overpass par paquet de `CASAGUIDE_REFRESH_BATCH_SIZE` (100) identifiants ;
Overture lu dans le cache de zone local uniquement. Détail et lecture du bilan :
`docs/ops.md` § 5.

⚠ **`deploy.sh` installe et ACTIVE ce timer automatiquement** (`sync_units`, comme tout
`ops/*.timer`) et applique la migration 044 : le premier passage a lieu la nuit qui suit
le déploiement et **modifie des guides publiés** (journalisé, annulable par lot). Pour
mesurer avant d'activer, lancer d'abord un passage à blanc sur le serveur :

```bash
sudo -u casaguide /opt/casaguide/.venv/bin/python \
    /opt/casaguide/ops/refresh_pois.py --dry-run --max-properties 3
```

Installation manuelle (provisionnement initial ou sans sudo non-interactif) :

```bash
sudo cp /opt/casaguide/ops/casaguide-refresh-pois.service /etc/systemd/system/
sudo cp /opt/casaguide/ops/casaguide-refresh-pois.timer   /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now casaguide-refresh-pois.timer
sudo systemctl list-timers casaguide-refresh-pois.timer --no-pager  # colonne heure = Madrid
```

⚠ **Fuseau EXPLICITE** : `OnCalendar=*-*-* 02:15:00 Europe/Madrid` — ne jamais retirer
le suffixe (sans lui, l'heure est celle du serveur, souvent UTC). Vérifier ensuite
`journalctl -u casaguide-refresh-pois`.

### 1.16 Overpass : instance à clé (V2-93b)

Les serveurs Overpass publics sont **saturés** (passage à blanc du 23/11 : 2 logements sur
3 en échec) et leur règle d'usage renvoie l'**usage commercial** vers un serveur payant ou
auto-hébergé. La production interroge donc l'instance à clé **overpass.ch** (compte
Holaquetal Immo, S.L.U.), pour toute la moisson **et** la revérification.

**Poser la clé** (geste d'André, sur le serveur) — la clé est un **secret** : uniquement
dans `backend/.env` (`600`, hors dépôt), jamais dans git, jamais dans une URL :

```bash
sudo -u casaguide nano /opt/casaguide/backend/.env
#   CASAGUIDE_OVERPASS_API_KEY=<clé du compte overpass.ch>
#   OVERPASS_URL=https://api.overpass.ch/v1/interpreter   # facultatif : défaut avec clé
sudo systemctl restart casaguide      # l'API relit le .env au démarrage
```

Le timer de revérification et les scripts `ops/` relisent `backend/.env` à chaque
lancement : rien à redémarrer pour eux.

**Règles** : clé présente ⇒ **un seul serveur** (`OVERPASS_URL`, défaut l'instance
overpass.ch), clé envoyée dans l'en-tête `X-API-Key`, **miroirs publics ignorés** (aucun
repli silencieux vers un serveur public). Clé absente ⇒ serveurs publics + miroirs
(développement). Ne **jamais** utiliser la forme « clé dans le chemin »
(`/v1/<clé>/interpreter`) que le fournisseur accepte : elle finirait dans les journaux
(le code masque ce segment par défense, mais ne s'y fiez pas).

**Vérifier le mode actif** — une ligne au démarrage de l'API et de chaque script `ops/`
concerné (jamais la clé) :

```bash
journalctl -u casaguide -n 200 --no-pager | grep "Overpass :"
#   Overpass : instance à clé (https://api.overpass.ch/v1/interpreter)   ← attendu en prod
#   Overpass : serveurs publics (… + 3 miroir(s))                          ← clé absente
sudo -u casaguide /opt/casaguide/.venv/bin/python \
    /opt/casaguide/ops/refresh_pois.py --dry-run --max-properties 1
#   · Overpass : instance à clé (…) puis « N requête(s) Overpass envoyée(s) »
```

**Erreurs du compte** (aucune nouvelle tentative, message en clair, jamais la clé) :

| Message | Cause | Que faire |
|---|---|---|
| `HTTP 401 unauthorized … clé refusée` | clé absente, inconnue ou révoquée | vérifier `CASAGUIDE_OVERPASS_API_KEY` dans `.env`, redémarrer |
| `HTTP 403 plan_without_overpass` | la formule n'inclut pas Overpass | vérifier l'abonnement overpass.ch |
| `HTTP 403 forbidden_referer` | restriction de la clé | revoir les restrictions de la clé chez le fournisseur |
| `HTTP 429 quota_exceeded … quota mensuel épuisé` | quota du mois consommé | voir ci-dessous |

**Sur `quota_exceeded`** : la revérification de nuit **s'arrête** au premier logement en
refus (les suivants sont listés « non tenté », code de sortie 1) — rien n'est écrit, ils
seront repris quand le quota reviendra. Les enrichissements interactifs échouent palier
par palier (catégories `failed`, ré-enrichissables). Options : attendre le
renouvellement mensuel, ou passer à une formule supérieure chez overpass.ch. **Ne pas**
retirer la clé pour « repasser en public » : c'est précisément l'usage que les serveurs
publics refusent. Les `429 rate_limited` / `concurrency_limit` et `503 server_busy` sont
transitoires : `Retry-After` est respecté (plafond `CASAGUIDE_OVERPASS_RETRY_AFTER_MAX`,
120 s).

**Recette de l'instance à clé contre nos données** (lecture seule, ~15 requêtes de
quota par logement) : `ops/overpass_compare.py --all --include-guest` ; réponse réelle à
une clé refusée : `--check-auth` — voir `docs/ops.md` § 5.

---

### 1.17 Mémoire par lieu (V2-99b)

**Migration 052** (`db/migrations/052_place_memory.sql`, idempotente, rejouée par
`deploy.sh` comme les autres) : tables `place_memory` (une ligne par lieu : description
courte française, empreinte de l'entrée du prompt, version du prompt, modèle, date,
invalidation) et `place_memory_translations` (une ligne par lieu et par langue), plus un
index sur `pois.completion_meta->'_place_memory'->>'id'` (trace sur la fiche). Aucune
donnée existante n'est modifiée ; la mémoire se remplit au premier guide voyageur généré.

Ce qu'elle fait : un guide **voyageur** reprend la description (et ses traductions) d'un
lieu déjà décrit par un guide précédent — même lieu = même référence OSM/Overture et même
catégorie, ou, pour un lieu trouvé sur le web, même pays, catégorie, nom normalisé et
position à moins de 100 m. Les guides de **logement** ne la lisent ni ne l'alimentent ; la
revérification nocturne **invalide** la mémoire d'un lieu constaté fermé, disparu ou
requalifié. Seule la sortie des appels de génération y entre, jamais un texte humain.

Réglages (`backend/.env`, tous facultatifs) :

| Variable | Défaut | Rôle |
| --- | --- | --- |
| `CASAGUIDE_PLACE_MEMORY` | `1` | Interrupteur. `0` = chemin d'avant V2-99b, à l'identique (ni lecture ni écriture de la mémoire) |
| `CASAGUIDE_PLACE_MEMORY_COMMERCE_DAYS` | `21` | Âge maximal d'une description de commerce (`restaurant`, `market`, et toute catégorie non classée) |
| `CASAGUIDE_PLACE_MEMORY_STABLE_DAYS` | `90` | Âge maximal d'une description de lieu stable (`beach`, `sight`, `family_activity`, `sport`) |
| `CASAGUIDE_PLACE_MEMORY_NAME_RADIUS_M` | `100` | Rayon « même lieu » pour un lieu web (comptage prod du 3/12) |

Une description est aussi redemandée si le prompt change de version
(`claude_enrich.DESCRIBE_PROMPT_V`), si le nom, la catégorie, le sous-type ou la localité
du lieu ont changé à la source, ou au lancement avec `--refresh-sector`. Une traduction
est reprise si elle porte sur le texte exact de la description de la fiche et sur la
version du jour du prompt de traduction (`translate.TRANSLATE_PROMPT_V`).

Lecture : la recette affiche la section « Mémoire par lieu » (lieux, âge, périmés, et ce
que le dernier guide voyageur a repris). Purge d'une erreur mémorisée :
`ops/purge_place_memory.py` (`docs/ops.md` § 9).

### 1.18 Coups de cœur traduits (V2-99c)

**Migration 053** (`db/migrations/053_editorial_pick_translations.sql`, idempotente,
rejouée par `deploy.sh`) : table `editorial_pick_translations` (une ligne par pick
éditorial et par langue : phrase traduite, empreinte de la phrase source, version du
prompt de traduction), plus un index sur `pois.completion_meta->'_editorial'->>'pick_id'`.
Aucune donnée existante n'est modifiée. Les traductions d'un pick sont supprimées avec lui
(cascade) ; aucun code ne supprime de pick aujourd'hui.

Ce qu'elle fait : dans un guide **voyageur**, le coup de cœur d'une fiche est la phrase de
réputation d'un pick éditorial du secteur ; sa traduction est reprise d'un guide voisin si
la phrase de la fiche et celle du pick sont exactement celles qui ont été traduites, avec
la version du jour du prompt. Une phrase réécrite par la collecte est retraduite. Un coup
de cœur retouché par un humain n'entre jamais et ne reçoit rien. Même interrupteur que
§ 1.17 (`CASAGUIDE_PLACE_MEMORY=0` coupe aussi cette mémoire) ; aucun réglage propre.

Démarrage : les fiches des guides générés avant V2-99c ne portent pas l'identifiant de leur
pick ; la mémoire se remplit au premier guide voyageur généré après le déploiement.

Lecture : recette, section « Mémoire par lieu » (traductions de coups de cœur en mémoire ;
pour le dernier guide voyageur, coups de cœur repris / envoyés).

### 1.19 Collectes web en simultané (V2-100)

**Aucune migration.** Réglage `CASAGUIDE_WEB_PARALLEL` (défaut **4**) dans
`backend/.env` : nombre d'appels de collecte web (adresses réputées, marchés, commerces de
village, activités, estancos, loueurs, baby-sitting, livraison de repas, faits
réglementaires) en cours au plus. Dès la fin de l'étape `sector`, chaque collecte qui doit
appeler lance son appel en arrière-plan ; l'étape le consomme à sa place habituelle. Le
contenu d'un guide ne change pas.

**`CASAGUIDE_WEB_PARALLEL=1` = le chemin d'avant V2-100** : aucun fil, aucun appel
anticipé, les appels partent l'un après l'autre, à leur place. C'est le retour arrière :
modifier la valeur dans `.env` puis `sudo systemctl restart casaguide`.

Les appels avec recherche web passent désormais, comme le juge et la traduction, par
l'attente sur 429/529 (`CASAGUIDE_AI_RATE_LIMIT_*`, § V2-97b). Un appel lancé d'avance et
jamais consommé (job en échec, mémoire devenue valable entre-temps) a son coût dans
`api_costs` sous l'opération de sa collecte et figure dans `steps.web_ahead.unconsumed`.

Lecture : recette, section « Dernière génération de guide voyageur » — ligne « collectes
web » (plafond, lancées d'avance, attente du fil principal) et, par collecte, la durée de
l'appel / celle de l'étape (`call_s` / `duration_s`) : l'écart est la part restée
séquentielle (géocodage, appariement, écritures).

### 1.20 Moisson pendant l'attente des adresses réputées (V2-101)

**Aucune migration.** Réglage `CASAGUIDE_HARVEST_REORDER` (défaut **1**) dans
`backend/.env`. Pendant que l'appel anticipé des adresses réputées tourne (guide voyageur,
secteur sans mémoire éditoriale valable), la boucle de moisson traite d'abord les
catégories qui ne partagent aucun lieu OSM avec restaurant, bar ou café, directement ou
par rebond (loueurs, laveries et leurs règles de service, santé, commerces…), puis les
« sorties » et les catégories qui leur sont liées, dans l'ordre habituel. Le guide produit
est identique : seul l'ordre du travail change. Uniquement à la première génération d'une
fiche (aucun lieu en base au début du job) ; sinon, ordre habituel.

**`CASAGUIDE_HARVEST_REORDER=0` = l'ordre d'avant V2-101** : modifier la valeur dans
`.env` puis `sudo systemctl restart casaguide`. `CASAGUIDE_WEB_PARALLEL=1` (§ 1.19) coupe
aussi le réordre (aucun appel anticipé, donc rien à attendre).

Filet « trop de requêtes » : une collecte lancée d'avance qui finit en 429/529 malgré ses
nouveaux essais est refaite une fois, seule, dans le fil principal. Aucun réglage.

Lecture : recette, section « Dernière génération de guide voyageur » — ligne « moisson
pendant l'attente des adresses réputées » (catégories avancées, catégories retenues ; le
motif de chacune est dans `steps.web_ahead.reordered`) et ligne « collectes refaites après
« trop de requêtes » ». Une collecte refaite apparaît aussi dans « À REGARDER » : c'est le
signe que `CASAGUIDE_WEB_PARALLEL` est trop haut pour le compte Anthropic.

**Rappel (4/12)** : `CASAGUIDE_AI_PARALLEL=8` est posé dans le `backend/.env` de
production depuis le 4/12 (essai Sierre `a54e2e7f`, 196 s). Défaut du code : 4.

### 1.21 Livraison en deux temps du guide voyageur (V2-102a)

**Migration 054** (`db/migrations/054_guest_stage.sql`, rejouée par `deploy.sh`) : colonne
`properties.guest_stage` (`preview` | `complete`, NULL sinon) ; tout guide voyageur
publié existant passe à `complete`. Idempotente (vérifiée trois fois de suite).

Réglages dans `backend/.env` (puis `sudo systemctl restart casaguide`) :

| Variable | Défaut | Rôle |
|---|---|---|
| `CASAGUIDE_GUEST_PREVIEW` | **0** | 1 = publier un APERÇU pendant l'attente des adresses réputées. 0 = chemin d'avant, strictement (le guide est publié à la fin, étape `complete`). |
| `CASAGUIDE_GUEST_PREVIEW_CATEGORIES` | vide | Liste (virgules) des catégories admises dans l'aperçu ; vide = toutes les catégories avancées par V2-101. |
| `CASAGUIDE_GUEST_PREVIEW_EXCLUDE` | `market` | Catégories jamais dans l'aperçu. |
| `CASAGUIDE_GUEST_PREVIEW_EXCLUDE_LATER` | 1 | Exclut aussi toute catégorie qu'une étape à venir peut compléter (4d baby-sitting, 4e marchés, 4g commerces de village, 4h estancos / boutiques de tabac / chicha). |
| `CASAGUIDE_GUEST_PREVIEW_TRANSLATE` | 1 | Traduire l'aperçu avant de le publier (reporté à la fin, et journalisé, si l'appel réputé a déjà rendu). Valeurs depuis V2-102a2 : voir ci-dessous. |
| `CASAGUIDE_GUEST_PREVIEW_AREA_FACTS` | 1 | Consommer les faits réglementaires (urgences, tri, bruit) avant l'aperçu — même appel, même décision de mémoire. |

L'aperçu n'existe que si TOUT est vrai : guide voyageur, interrupteur à 1, réordre V2-101
appliqué (première génération, appel réputé en attente). Sinon `steps.preview =
{applied: false, reason}`. Déroulé : faits réglementaires, descriptions, juge et
traduction des fiches des catégories admises, publication à l'étape `preview` ; à la fin
du job, le reste est décrit et jugé (signal rural/urbain recalculé sur TOUTES les fiches),
la fiche passe à `complete`. Chaque fiche est décrite, jugée et traduite une fois.

Ce qui suit l'étape : `/g/<token>` et `/data` répondent `Cache-Control: no-store` à
l'étape `preview` et `/data` porte `property.guest_stage` et `preview = {categories,
facts}` (rubriques en préparation) ; `GET /api/guest-guides/orders/{token}` ajoute
`preview_url` tant que la commande est `generating` (`guide_url`, `done` et l'e-mail
inchangés) ; un aperçu n'est jamais copié (`find_recent_guest_guide_near` : `complete`
seulement) ; un échec de la commande, la reprise du chien de garde et toute relance
dépublient un aperçu resté publié.

Lecture : `SELECT steps->'preview' FROM enrichment_jobs WHERE trigger = 'guest' ORDER BY
created_at DESC LIMIT 1;` — `at_s` (aperçu publié, secondes depuis le début du job),
`complete_at_s`, `categories`, `pending`, `described`, `judged`, `rejected`,
`translated`, `translate_deferred`. Recette : ligne « aperçu à X s (N fiches), complet à
Y s (M fiches) ». `steps.judge` et `steps.describe_pois` portent `passes.preview` /
`passes.complete` et leurs totaux.

**Retour arrière** : `CASAGUIDE_GUEST_PREVIEW=0` (la colonne reste, sans effet).

**V2-102a2 — l'aperçu plus tôt.** Deux réglages (dans `backend/.env`, puis
`sudo systemctl restart casaguide`) :

| Variable | Défaut | Rôle |
|---|---|---|
| `CASAGUIDE_GUEST_PREVIEW_AFTER` | les catégories de `CASAGUIDE_SERVICE_RULE_CATEGORIES` (`rental,taxi,laundry`) | Catégories qui passent APRÈS l'aperçu, avec toute catégorie qui partage un lieu avec elles : leurs recherches web (~20 s chacune) ne retardent plus l'aperçu ; elles sont « en préparation » (`pending`, motif dans `later`). Variable posée **à vide** = ordre de V2-102a. Pour remettre les laveries avant l'aperçu : `CASAGUIDE_GUEST_PREVIEW_AFTER=rental,taxi`. |
| `CASAGUIDE_GUEST_PREVIEW_TRANSLATE` | `1` | **Sens changé.** `0` = aucune traduction de l'aperçu ; `1` = la seule langue du client (`guest_guide_orders.lang`), les autres à la fin ; `all` = toutes les langues (comportement V2-102a). Langue inconnue (ligne de commande `ops/make_guest_guide.py`) ou hors registre publié → toutes. Langue du client = langue source → rien avant la fin. |

Pendant l'aperçu, `published_langs` ne contient que la langue du client (`translate.run`
remplace la liste) ; la traduction de fin la remet au registre complet, comme avant. Le
guide de démonstration n'a jamais d'aperçu (`reason` : « guide de démonstration »).

Journal (`steps.preview`) : `started_s` (début de la passe), `area_facts_s`,
`describe_s`, `judge_s`, `translate_s`, `reputed_done_s` (instant où l'appel réputé a
rendu ; null s'il tournait encore à la publication), `service_rules_after`,
`translate_langs`, `zone_hint` (signal rural/urbain du juge de l'aperçu) puis, à la fin,
`zone_hint_complete` et `zone_hint_changed`. `steps.judge.passes.*` et
`steps.describe_pois.passes.*` portent `duration_s`. Recette : ligne « passe de l'aperçu
commencée à X s (faits, descriptions, juge, traduction) ; adresses réputées rendues à
Y s » et, si le signal a changé entre l'aperçu et la fin, une ligne « signal du juge »
(sans alerte : écart accepté par l'architecte le 5/12 — une laverie, ou une catégorie
liée, plus proche que tout autre commerce du quotidien n'est plus vue par le juge de
l'aperçu).

**V2-102b — l'écran de l'aperçu.** Trois réglages (dans `backend/.env`, puis
`sudo systemctl restart casaguide`) ; aucune migration :

| Variable | Défaut | Rôle |
|---|---|---|
| `CASAGUIDE_GUEST_PREVIEW_POLL_S` | `5` | Intervalle (s) auquel la page d'un guide à l'étape `preview` interroge `/g/<jeton>/data` pour passer d'elle-même au guide complet. |
| `CASAGUIDE_GUEST_PREVIEW_POLL_MAX_S` | `1800` | Au-delà (s), la page cesse d'interroger et affiche « rechargez la page ». |
| `CASAGUIDE_GUEST_PREVIEW_AUTO_OPEN` | `0` | `0` = la page d'attente du tunnel PROPOSE l'aperçu (bouton « Voir l'aperçu ») ; `1` = elle l'ouvre d'elle-même, une fois. Choix d'André pour la phase de test : `0`. |

Le service worker passe en `v59` : une réponse `no-store` (aperçu : page et `/data`)
n'entre plus jamais en cache ; `/secrets` garde son exception (wifi hors ligne).

**V2-102a3 — l'aperçu n'attend plus les faits de secteur.** Deux réglages (dans
`backend/.env`, puis `sudo systemctl restart casaguide`) ; aucune migration, aucun
changement de contenu (mêmes appels, mêmes arguments, même nombre d'appels) :

| Variable | Défaut | Rôle |
|---|---|---|
| `CASAGUIDE_WEB_AHEAD_FIRST` | `area_facts` | Collectes anticipées soumises EN TÊTE de file, seulement quand un aperçu est attendu : guide voyageur, aperçu allumé, faits dans l'aperçu (`CASAGUIDE_GUEST_PREVIEW_AREA_FACTS=1`), hors démo, et conditions du réordre connues au lancement (`CASAGUIDE_HARVEST_REORDER=1`, première génération, appel réputé lancé) — l'aperçu allumé hors condition reste identique à l'aperçu éteint. Les autres gardent l'ordre « du plus long au plus court ». Variable posée **à vide** = ordre de `243ad62`. L'ordre effectif est dans `steps.web_ahead.launched`. |
| `CASAGUIDE_GUEST_PREVIEW_FACTS_LAST` | `1` | Dans la passe de l'aperçu, les faits réglementaires sont consommés APRÈS les descriptions et le juge (qui ne les lisent pas), avant traduction et publication. `0` = ordre de `243ad62` (faits d'abord). |

Constat (5/12, Southampton `c01a016d`) : l'appel `area_facts` dure 7 s mais partait en
dernier (4 fils) ; la passe l'attendait 32 s avant de décrire. Rejoué en simulation
(`tests/test_preview_facts_first.py::test_southampton_replay`) : aperçu à ~104 s avant,
~72 s après. L'appel des adresses réputées part toujours immédiatement (2e soumis, au
moins 2 fils) ; seule la collecte en 4e position attend que `area_facts` libère son fil
(~7 s), sans effet sur l'aperçu. **Écart assumé** : si l'appel des faits échoue (étape
non best-effort, le job échoue comme avant, aucun aperçu publié), dans le nouvel ordre
les descriptions et le juge de l'aperçu ont déjà tourné et sont payés (comptés dans
`api_costs`). Journal `steps.preview` : `area_facts_call_s` (durée propre de l'appel),
`area_facts_done_s` (instant de son rendu), `area_facts_wait_s` (attente réelle de la
passe) — null quand les faits viennent de la mémoire (aucun appel).

**Rappel (5/12)** : sont posés dans le `backend/.env` de production
`CASAGUIDE_GUEST_PREVIEW=1` (depuis le déploiement de V2-102a, le 5/12) et
`CASAGUIDE_AI_PARALLEL=8` (depuis le 4/12).

### 1.22 Pays refusé par la recherche web (V2-104)

**Aucune migration.** Constat du 6/12 (guide `7fc8b72b`, Grangegorman, Dublin) : les neuf
appels avec recherche web refusés par le fournisseur (`400 invalid_request_error —
tools.0.web_search_20250305: Country code IE is not supported.`), neuf collectes perdues,
guide livré comme un guide normal. Le fournisseur ne publie pas la liste des pays qu'il
accepte dans `user_location.country` : aucune liste n'est codée en dur.

**Relance.** Un appel refusé pour ce motif (et lui seul, `enrich/web_location.
refused_country`) est refait UNE fois, à l'identique, sans `user_location.country` (la
commune reste ; prompt inchangé). Pays accepté : requête identique à `fa5218f`.

**Mémoire du refus.** Fichier JSON partagé par tous les processus du serveur (application,
scripts `ops/`, sondage) : `CASAGUIDE_WEB_SEARCH_COUNTRIES_FILE` (défaut
`/opt/casaguide/backend/var/web_search_countries.json`, hors dépôt, survit aux
déploiements) ; doublée d'une mémoire du processus si le fichier est inécrivable. **Durée
: `CASAGUIDE_WEB_SEARCH_COUNTRY_REFUSAL_DAYS` (30 jours)**. Pendant cette durée, tout
appel (même guide, guides suivants) part directement sans le pays ; à l'échéance, le
premier appel retente avec (un refus ne coûte rien ; il est relancé et re-mémorisé). Un
sondage qui voit le pays accepté efface le refus. Avec des collectes en simultané
(`CASAGUIDE_WEB_PARALLEL=4`), les appels déjà partis avant le premier refus sont chacun
refusés puis relancés une fois (simulé : 1 à 2 refus sur 8 appels).
`CASAGUIDE_WEB_SEARCH_KEEP_CITY=0` : sans le pays, retirer `user_location` en entier (à
poser seulement si le contrôle du sondage voit la commune seule refusée).

**Le dire.** `steps.web_failures` (toujours présent : `{count, failures}`, liste vide si
tout va bien) liste les collectes web en échec avec un motif court ; chaque collecte partie sans pays porte
`location_dropped: "IE"` et `steps.web_location` résume (pays, appels partis sans lui,
relances après refus). Un guide voyageur terminé avec au moins une collecte web en échec
envoie **un** e-mail à `CASAGUIDE_OPS_EMAIL` (même canal que le watchdog et la copie hors
site ; absent → journalisé seulement). La recette liste, sous « À REGARDER », les guides
des 7 derniers jours dont la dernière GÉNÉRATION a perdu une collecte (section « Collectes
web en échec (7 jours) » ; lit aussi les jobs d'avant V2-104 — le guide de Dublin y
apparaîtra ; les jobs de traduction, copie, revérification et rattrapage sont ignorés depuis
V2-104b, cf. § 1.23).
Ce que reçoit le client ne change pas (statut, publication, courriel).

**Rattrapage** (rien ne part tout seul) :

```bash
sudo -u casaguide /opt/casaguide/.venv/bin/python /opt/casaguide/ops/web_failures.py
sudo -u casaguide /opt/casaguide/.venv/bin/python /opt/casaguide/ops/web_failures.py --rerun 7fc8b72b        # à blanc
sudo -u casaguide /opt/casaguide/.venv/bin/python /opt/casaguide/ops/web_failures.py --rerun 7fc8b72b --run  # relance
```

La relance re-génère le guide **sur sa fiche** (même jeton, même lien) par le
ré-enrichissement existant (`pipeline.run_with_retries`, puis traduction avec reprise),
sans e-mail au client. Jamais par le tunnel de commande : il créerait une nouvelle fiche,
que le cache de proximité remplirait en recopiant le guide dégradé.

**Sondage des pays** (lancé à la main, une fois, puis à volonté) :

```bash
sudo -u casaguide /opt/casaguide/.venv/bin/python /opt/casaguide/ops/probe_web_search_countries.py        # à blanc
sudo -u casaguide /opt/casaguide/.venv/bin/python /opt/casaguide/ops/probe_web_search_countries.py --run  # sonde
```

Une requête minimale par code ISO 3166-1 alpha-2 (249) + un appel de contrôle « commune
seule, sans pays » ; même modèle et même version d'outil que les collectes, `max_tokens`
5, `max_uses` 1, 1,5 s entre deux appels (`--interval`), sur 429 attente puis un essai.
Classement accepté / refusé / erreur (une erreur n'est jamais « refusé » ; `--run`
suivant la retente). Reprise après interruption (`backend/var/ops/web_search_probe.json`).
Le résultat alimente la mémoire du refus : un pays refusé part sans le champ dès le premier
appel. **Coût estimé d'un sondage complet : 250 appels, au plus ~0,8 ct chacun d'après le
plafond d'entrée retenu (3 000 jetons au tarif de `claude-sonnet-4-6`), soit ≈ 2 € au
maximum ; un refus ne coûte rien ; durée ≈ 12 min.** Coût réel affiché à la fin. La clé
`ANTHROPIC_API_KEY` est lue dans `backend/.env`, jamais affichée. Le sondage ne remplace
pas la relance à la volée (la liste du fournisseur peut changer).

### 1.23 Pays refusé : le nommer, et le pays de rattachement (V2-104b)

**Aucune migration, aucune dépendance nouvelle** (Babel était déjà là, V2-33/V2-59).
Sondage du 6/12 : le fournisseur n'accepte `user_location.country` que pour 36 pays sur
249. Les prompts des collectes situent le lieu par « {commune} ({code}) » : sans le champ
`country`, un code de deux lettres seul (ambigu : GE, AL, CO, LA, PA, MD, ME, IL sont aussi
des États américains) situait la recherche.

**Pays accepté : rien ne change** (requête et prompt identiques à `a26dfc2`, à l'octet —
test contre le fichier du commit). Aucune version de prompt ni de schéma ne change, aucune
mémoire n'est invalidée.

**Pays retiré → nommé.** Un appel avec recherche web parti sans `country` (refus mémorisé
ou relance après refus) situe le lieu par « {commune} ({nom}, {code}) » : « Grangegorman,
Dublin (Irlande, IE) ». Nom français CLDR par Babel (la source de « Irlande » dans le
guide, `api/guide_page._country_name`). Code sans nom : prompt d'avant, journalisé une
fois. Appels sans recherche (descriptions, juge, traduction, `area_facts`) inchangés. Seul
le TEXTE change : les collectes reçoivent toujours le code d'origine (clés de la mémoire de
secteur, règles par pays).

**Territoire → pays de rattachement.** Territoire refusé dont le pays de rattachement est
connu ACCEPTÉ par la mémoire (sondage) : `country` = ce pays, le prompt nomme le
territoire (« Saint-Denis (La Réunion, RE) » avec `country: "FR"`). Table en dur
(géographie) : `enrich/web_location.PARENT_COUNTRY` — GP MQ GF RE YT PM BL MF WF PF NC TF →
FR ; PR GU VI AS MP UM → US ; GG JE IM GI BM KY VG TC AI MS FK SH PN GS → GB ; AW CW SX BQ →
NL ; FO GL → DK ; AX → FI ; SJ BV → NO ; CX CC NF HM → AU ; CK NU TK → NZ ; MO → CN. IO
écarté (souveraineté des Chagos en cours de rétrocession). Refus du pays de rattachement :
relance sans pays, une fois, et il est mémorisé refusé. Rattachement inconnu ou refusé :
comportement de V2-104. **`CASAGUIDE_WEB_SEARCH_PARENT_COUNTRY`** (1 par défaut ; 0 =
requête de V2-104, le prompt nomme toujours le pays retiré). Journal :
`location_parent: "FR"` sur l'étape, à côté de `location_dropped: "RE"` ;
`steps.web_location.parent` ; l'e-mail à l'exploitant le mentionne.

**« Dernier job » corrigé.** `ops/web_failures.py` (liste et `--rerun`) et la recette
examinent le dernier job de GÉNÉRATION de la fiche : la traduction crée un job plus récent,
sans collecte, qui rendait l'outil aveugle (le 6/12 : « Le dernier job de ce guide n'a
perdu aucune collecte web » pour `7fc8b72b`, neuf collectes perdues). Jobs ignorés :
`trigger` ∈ `translate`, `refresh`, `clone`, `backfill` (`web_location.
NON_GENERATION_TRIGGERS`, la liste des enrichissements hors quota). L'e-mail n'était pas
touché (il lit le job de la génération qui vient de finir).

**Recette.** Dernière ligne de « Collectes web en échec (7 jours) » : « pays de la
recherche web : 36 accepté(s), 213 refusé(s) — dernier sondage 06/12 … (N j) » ; rappel
sous « À REGARDER » si le sondage a plus de 30 jours ou n'a jamais eu lieu.

**Après déploiement.** Rien à reposer : la mémoire du 6/12 (36 / 213) sert telle quelle.
`ops/web_failures.py` liste à nouveau les guides traduits dont la dernière génération a
perdu des collectes ; une relance d'un guide irlandais part sans pays avec « (Irlande,
IE) ». Les faits de secteur déjà mémorisés pour un pays refusé (Dublin, régénéré le 6/12
avec « (IE) ») restent servis jusqu'à leur échéance habituelle : ni leur clé ni leur
version ne changent ; `--refresh-sector` à la relance pour les repayer si on le veut.

### 1.24 Registre des pays du guide voyageur (V2-106)

**Migration 055** (`db/migrations/055_guest_countries.sql`), aucune dépendance nouvelle.
Décision d'André (6/12) : on ne vend que là où l'on sait livrer un guide complet.

**Ce que la migration fait.** Trois tables : `guest_countries` (état d'un pays : `open`
vendu, `validating` en qualification et non vendu, `closed` non vendu ; un pays ABSENT est
fermé), `guest_country_events` (journal de chaque changement : date, ancien → nouvel état,
motif, origine `ops` | `migration` | `qualification` | `coupe-circuit`) et
`guest_country_requests` (« Mon pays n'est pas dans la liste »). Elle inscrit **ES et CH
ouverts**, une seule fois par pays (tant qu'aucun événement `migration` n'existe pour lui)
et jamais par-dessus une ligne existante : un rejeu ne rouvre jamais un pays fermé depuis,
même supprimé à la main.

**Effet visible dès la mise en ligne.** Le tunnel `#/voyageur/adresse` ne propose plus que
ES et CH (au lieu de 250 pays) ; la page de l'offre affiche « Disponible aujourd'hui :
Espagne et Suisse. » ; `/geocode`, `/neighborhoods` et `/checkout` refusent tout autre pays
(422 `country_not_open`) avant tout appel externe et toute commande. **Ce qui n'est PAS
touché** : les commandes déjà payées (génération, reprise, renvoi, chien de garde), les
guides existants (consultables quel que soit leur pays), `ops/make_guest_guide.py` (génère
dans n'importe quel pays — essais, futur banc de qualification), le parcours du
propriétaire.

**Ouvrir / fermer un pays (sans redéploiement).** À blanc par défaut, `--run` pour écrire,
chaque changement journalisé avec la note comme motif :

```bash
sudo -u casaguide /opt/casaguide/.venv/bin/python /opt/casaguide/ops/guest_countries.py
sudo -u casaguide /opt/casaguide/.venv/bin/python /opt/casaguide/ops/guest_countries.py \
    --validating FR --note "Banc en cours"            # à blanc
sudo -u casaguide /opt/casaguide/.venv/bin/python /opt/casaguide/ops/guest_countries.py \
    --open FR --note "Guide complet vérifié le 12/12" --run
```

Sans argument : pays par état (date, note) et demandes reçues par pays. La liste servie à
l'écran (`GET /api/guest-guides/countries`) est lue à chaque ouverture de page
(`Cache-Control: no-store`) : un pays ouvert ou fermé l'est au prochain chargement.

**Demandes de pays.** `POST /api/guest-guides/country-requests` (public) : pays, lieu
facultatif (200 caractères), e-mail, langue. Une adresse n'est enregistrée qu'une fois par
pays (réponse identique dans les deux cas). Plafond par adresse IP sur 24 h :
**`CASAGUIDE_COUNTRY_REQUEST_MAX_PER_IP_PER_DAY`** (20 ; 0 = illimité) → 429 au-delà.
L'IP est gardée sur la ligne pour cette seule limite. **Aucun e-mail n'est envoyé** aux
demandeurs par cette mission.

**Recette.** Section « Pays du guide voyageur » : pays ouverts, pays en validation,
demandes des 30 derniers jours par pays (les cinq premiers). « À REGARDER » si aucun pays
n'est ouvert.

### 1.25 Un guide incomplet n'est jamais livré comme complet (V2-107)

**Migration 056** (`db/migrations/056_guest_order_hold.sql`), aucune dépendance nouvelle,
aucune unité systemd nouvelle (le chien de garde `casaguide-recover-orders.timer`, toutes
les 5 min, porte les relances). Décision d'André (6/12) après Dublin (`7fc8b72b`, neuf
collectes web perdues, livré « complet »).

**Ce que la migration fait.** Sur `guest_guide_orders` : `held_at`, `hold_attempts`,
`hold_next_at`, `hold_reason`, `hold_email_at`, `hold_exhausted_at` + un index partiel des
commandes retenues ; nouvel état de commande **`held`** (la colonne `status` n'a pas de
contrainte de liste : rien à élargir). Sur `guest_countries` : `held_streak` (série du
coupe-circuit). `ADD COLUMN IF NOT EXISTS` : rejouable, aucune ligne réécrite.

**La règle.** Une *panne* = une collecte web en échec (`steps.web_failures`) ou une langue
encore manquante après la reprise de la traduction. Un guide avec au moins une panne :
1. **relance immédiate** ciblée, une fois : seules les collectes en panne sont rappelées
   (les autres sont en mémoire de secteur), puis ce qui en dépend (positionnement, juge
   des fiches nouvelles, descriptions, traduction) ; **jamais** la complétion 4c des
   fiches déjà retenues ;
2. réussie → guide `complete`, commande livrée, courriel « prêt » habituel (le client ne
   voit rien de la panne ; la trace est dans `steps.hold` du job) ;
3. échouée → **commande retenue** (`held`) : le guide est publié à l'étape **`preview`**
   (tout ce qui est retenu reste visible, bandeau « La préparation prend plus de temps
   que prévu… »), jamais `complete`, jamais source de copie pour un voisin ; un
   courriel d'information au client (une fois), une alerte à l'exploitant ; relances
   différées par le chien de garde (10, 20, 40, 80, 160, 320 min) ; dès qu'une réussit :
   `complete`, commande terminée, courriel « prêt » ;
4. après la dernière relance : la commande reste retenue, un courriel à l'exploitant,
   la main est à lui (`ops/web_failures.py`, ci-dessous).

Le plancher vital manquant SANS panne n'est pas une panne : livré comme avant (note de
qualité). Les guides de propriétaire ne sont pas concernés. **Changement de moment** :
sous la retenue, un guide sans panne passe `complete` après la traduction (avant :
dès le juge) — le client reçoit son courriel au même moment qu'avant.

**Coupe-circuit.** `N` guides consécutifs d'un pays OUVERT retenus après la relance
immédiate → le pays passe `validating` (origine `coupe-circuit`, journalisé), courriel à
l'exploitant. Un guide complet du pays remet la série à zéro. Le pays ne se rouvre
**jamais** seul. Les commandes déjà payées restent honorées.

**Réglages** (`backend/.env`, sans redéploiement de code ; redémarrer `casaguide-api`) :

| Variable | Défaut | Effet |
|---|---|---|
| `CASAGUIDE_GUEST_HOLD_ON` | `web,translate` | pannes qui retiennent ; **posée à vide = comportement d'avant V2-107** (le juge publie `complete`, alerte V2-104) |
| `CASAGUIDE_GUEST_HOLD_RETRY_DELAY_S` | `600` | 1re relance différée |
| `CASAGUIDE_GUEST_HOLD_RETRY_FACTOR` | `2` | facteur entre deux relances |
| `CASAGUIDE_GUEST_HOLD_RETRY_MAX` | `6` | relances différées au plus |
| `CASAGUIDE_GUEST_HOLD_LEASE_S` | `3600` | bail d'une relance en cours (processus mort → relançable) |
| `CASAGUIDE_GUEST_HOLD_EMAIL` | `1` | courriel d'information au client à la 1re retenue (0 = aucun) |
| `CASAGUIDE_GUEST_HOLD_POLL_S` | `60` | interrogation de la page d'un guide retenu (sans délai maximal) |
| `CASAGUIDE_GUEST_BREAKER_N` | `2` | coupe-circuit (0 = éteint) |

Les alertes vont à `CASAGUIDE_OPS_EMAIL` (sans adresse : journal seulement).

**Exploitation.**

```bash
# Commandes retenues + guides aux collectes perdues (lecture seule)
sudo -u casaguide /opt/casaguide/.venv/bin/python /opt/casaguide/ops/web_failures.py
# Relancer un guide à la main (à blanc, puis --run) : relance CIBLÉE ; s'il devient
# complet et qu'une commande y est retenue, elle est LIVRÉE (courriel « prêt »)
sudo -u casaguide /opt/casaguide/.venv/bin/python /opt/casaguide/ops/web_failures.py \
    --rerun 7fc8b72b --run
# Relances dues (ce que le timer fait toutes les 5 min) — à blanc
sudo -u casaguide /opt/casaguide/.venv/bin/python /opt/casaguide/ops/recover_orders.py --dry-run
# Rouvrir un pays coupé (après vérification)
sudo -u casaguide /opt/casaguide/.venv/bin/python /opt/casaguide/ops/guest_countries.py \
    --open IE --note "fournisseur rétabli, guide vérifié" --run
```

**Recette.** Section « Commandes retenues (guide voyageur) » : jeton court, pays, âge,
relances faites, prochaine relance (ou « main à l'exploitant ») — chacune dans
« À REGARDER ». Section « Pays du guide voyageur » : pays fermés par le coupe-circuit, dans
« À REGARDER » avec la commande de réouverture.

### 1.26 Banc de qualification par pays, partie A (V2-111)

Qualifier un pays = trois guides d'essai hors vente (grande ville, station, village choisis
par les données Overture), contrôlés automatiquement, et un rapport d'une page. **Le banc
n'ouvre ni ne ferme aucun pays** : c'est André qui décide, avec `ops/guest_countries.py`.

Migration **057** (appliquée par `deploy.sh`) : `guest_qualifications`,
`guest_qualification_sites`, `properties.qualification_id`. Rejouable sans effet.

```bash
# À blanc (par défaut) : lieux retenus et pourquoi, coût maximal et durée estimés.
# Aucun appel IA, aucune fiche. Le premier repérage d'un pays lit Overture sur S3
# (ES ≈ 5 min, FR ≈ 9 min, mémoire < 300 Mo) puis le garde en cache.
sudo -u casaguide /opt/casaguide/.venv/bin/python /opt/casaguide/ops/qualify_country.py ES

# Dérouler (≈ 3 guides, plafond 1500 ct par défaut — vérifié AVANT chaque guide)
sudo -u casaguide /opt/casaguide/.venv/bin/python /opt/casaguide/ops/qualify_country.py ES --run

# Lieux imposés (ville ; station ; village)
… qualify_country.py CH --run --sites "46.23,7.36,Sion;46.02,7.75,Zermatt;46.29,7.13,Ovronnaz"

# Reprise : relancer la même commande (au besoin --max-cost-cts plus haut) ;
# --restart abandonne le passage inachevé ; --rescan relit Overture.
```

Exige la retenue V2-107 (`CASAGUIDE_GUEST_HOLD_ON` non vide), sinon refus.
Plafond par défaut réglable par `CASAGUIDE_QUALIFY_MAX_COST_CTS`. Seuils des contrôles et du
choix des lieux : `backend/api/qualify_rules.py` (un seul fichier).

**Rapport** : affiché, stocké en JSON (`guest_qualifications.report`) et écrit dans
`backend/var/qualification/CC-AAAA-MM-JJ.md` (hors dépôt). Verdict vert / orange / rouge /
non concluant (moins de trois lieux, ou passage arrêté par le plafond). Limites dites dans
le rapport : exactitude des numéros d'urgence et existence réelle des lieux non vérifiées
(partie B, auditeur).

**Guides de qualification** : publiés (lien dans le rapport), jamais vendus, jamais source
de copie, sans commande. Recette : section « Qualification des pays » (À REGARDER si un pays
OUVERT a un dernier verdict rouge) ; « Collectes web en échec » les étiquette
`[qualification]` sans alerte.

### 1.27 Réponses tronquées et aéroports par ferry (V2-112)

Aucune migration. Un réglage nouveau, facultatif :

| Variable | Défaut | Rôle |
|---|---|---|
| `CASAGUIDE_JSON_RETRY_MAX_TOKENS` | `16000` | Plafond de sortie maximal d'un essai relancé après une réponse tronquée (`stop_reason=max_tokens`). Le plafond double à chaque essai tronqué, sans dépasser cette valeur. Le nombre d'essais reste `CASAGUIDE_WEB_SEARCH_ATTEMPTS` (2). |

Ce qui change à l'exploitation :

- Une collecte dont la réponse reste coupée garde les objets entiers reçus : l'étape est
  `ok` avec `truncated: true` et `truncated_kept: N` dans `steps.<étape>`, la ligne
  « ⚠ réponse(s) tronquée(s) au plafond » s'affiche dans la progression. **Ce n'est pas
  une panne** : le guide n'est pas retenu. Le fait de secteur mémorisé porte
  `truncated: true` ; `ops/sector_memory.py` l'affiche « TRONQUÉ ».
- Les aéroports : un appel de plus au service de routage (`OSRM_DRIVE_URL`, route
  détaillée) par aéroport retenu. `steps.airports` dit `ferry`, `ferry_excluded`,
  `ferry_kept`.

Mesure de l'existant, lecture seule, sans réseau :

```bash
sudo -u casaguide /opt/casaguide/.venv/bin/python /opt/casaguide/ops/airports_abroad.py
```

Liste les guides publiés (voyageur et logement séparément) dont un aéroport retenu est dans
un autre pays que le guide. **Ce n'est pas la preuve d'un ferry** (Genève, Bâle-Mulhouse
sont légitimes) : c'est la liste à regarder. Aucun rattrapage n'est fait.

### 1.28 Point rabattu = injoignable par la route (V2-112b)

Aucune migration. Un réglage nouveau, facultatif :

| Variable | Défaut | Rôle |
|---|---|---|
| `CASAGUIDE_OSRM_MAX_SNAP_M` | `1000` | Distance (m) entre le point demandé et le point de route où OSRM s'est rabattu, au-delà de laquelle la destination est INJOIGNABLE par la route (ni temps ni distance). `0` = contrôle éteint (comportement d'avant V2-112b, à l'identique). |

Ce qui change à l'exploitation :

- **Aéroports** : un aéroport rabattu au-delà du seuil est écarté avant la règle.
  `steps.airports.unreachable` liste `iata`, `name`, `snap_m` ; la progression dit
  « injoignables par la route : TNG (rabattu de 41004 m) ». Zahora (Barbate) donnerait
  Gibraltar (principal) et Séville (second) ; **aucun rattrapage n'est fait** : le guide
  existant garde Tanger/Tétouan tant qu'il n'est pas régénéré (geste d'André).
- **Autres fiches** : un lieu injoignable n'a plus de temps inventé (« – » dans le guide) ;
  hors du rayon de préférence d'une catégorie plafonnée (pharmacie, supermarché…), il est
  retiré comme un lieu trop loin.
- Journal Python (`casaguide.distance`) : `WARNING` à chaque destination injoignable ou
  origine rabattue, `INFO` si le service ne renvoie pas les distances de rabattement.
- La détection de ferry de V2-112 reste en place mais **n'est pas validée sur une réponse
  réelle** : le cas de Barbate n'était pas un ferry.

Sonde du service réel, lecture seule (aucune écriture en base ; `--save` écrit un fichier
local) :

```bash
PY=/opt/casaguide/.venv/bin/python; P=/opt/casaguide/ops/osrm_probe.py
# Zahora : les aéroports candidats, avec les modes de l'itinéraire
sudo -u casaguide $PY $P --origin 36.206,-6.0334 --airports --route
# Échantillons de VRAI ferry à enregistrer (à rapporter pour en faire des fixtures)
sudo -u casaguide $PY $P --origin 28.0880,-16.7290 --dest "28.0916,-17.1133:La Gomera" --route --save /tmp/osrm_adeje_gomera.json
sudo -u casaguide $PY $P --origin -8.6913,115.1682 --dest "-8.2192,114.3691:Banyuwangi" --route --save /tmp/osrm_seminyak_banyuwangi.json
# Toutes les fiches d'un guide (jeton ou lien /g/…), en voiture puis à pied
sudo -u casaguide $PY $P --token <jeton> --profile drive
sudo -u casaguide $PY $P --token <jeton> --profile walk
```

Par destination : rabattement (m), verdict au seuil (`ok` / `INJOIGNABLE`), durée,
distance, et avec `--route` les kilomètres par mode (`driving`, `ferry`…). À regarder en
priorité sur un guide côtier ou rural : les **grandes plages, parcs et pistes** rabattus
entre quelques centaines de mètres et quelques kilomètres — c'est là que le seuil de
1 000 m pourrait écarter un lieu légitime (non mesuré à ce jour).

### 1.29 Lieux web placés près du logement ; estancos bornés (V2-113)

Aucune migration. Quatre réglages nouveaux, facultatifs (les défauts sont la règle voulue) :

| Variable | Défaut | Rôle |
|---|---|---|
| `CASAGUIDE_WEB_PLACE_MAX_HOME_M` | `10000` | Distance maximale (m) entre le LOGEMENT et la position d'un lieu trouvé sur le web (commerces de village, estancos, chicha, boutiques de tabac). Être près du centre de la commune ne suffit plus. Le rayon élargi des boutiques de tabac (`CASAGUIDE_TOBACCO_SHOP_RADIUS_M`) reste prioritaire. |
| `CASAGUIDE_LOCAL_CENTRE_FALLBACK_MAX_HOME_M` | `3000` | Le repli « au centre de la commune » (adresse non placée d'un commerce de village) n'est permis que si ce centre est à moins de cette distance du logement. Au-delà, l'adresse est abandonnée. |
| `CASAGUIDE_ESTANCO_MAX_ITEMS` | `8` | Nombre maximal d'estancos demandés au modèle (les plus proches du lieu du guide) ET gardés par guide (qualifiés + créés, les plus proches du logement d'abord). |
| `CASAGUIDE_ESTANCO_MAX_GEOCODE` | `12` | Nombre maximal d'adresses d'estancos géocodées par guide. |

Ce qui change à l'exploitation :

- **Plus de fiche posée au centre d'une grande commune** : La Zenia (Orihuela) recevait
  sept tabacs d'Orihuela-ville au centroïde administratif (38.02756, -0.91310), à 30 km.
  Désormais : « trop loin » ou « sans position », jamais posé.
- **Jamais deux fiches d'une même catégorie à moins de 50 m**, fiches déjà en base
  comprises (commerces de village et passes web).
- **Journal** : `steps.local_commerces` gagne `skipped_far` et `skipped_stacked` (à côté
  de `skipped_position`) ; `steps.estancos` (et chicha, boutiques de tabac) gagne
  `skipped_far`, et pour les estancos `max_items`, `skipped_capped`, `max_geocode`,
  `geocoded`, `skipped_geocode_budget`, `merged_memory`.
- **Mémoire de secteur des estancos** : version 3. Un fait de version 2 (la centaine de
  Barcelone) n'est PAS fusionné dans la nouvelle collecte : à la première génération du
  secteur, la ligne est réécrite avec la collecte bornée (une collecte web payée par
  secteur, comme à chaque changement de version).
- **Rien n'est supprimé ni déplacé dans les guides existants.** Le décompte ci-dessous dit
  ce qu'ils contiennent ; leur sort est une décision séparée.

Décompte à blanc, lecture seule (transaction READ ONLY, aucun appel réseau, distances à vol
d'oiseau par PostGIS) — à lancer après déploiement :

```bash
PY=/opt/casaguide/.venv/bin/python; P=/opt/casaguide/ops/far_web_pois.py
sudo -u casaguide $PY $P --stacked                 # tous les guides, seuil 10 km
sudo -u casaguide $PY $P --max-m 5000              # seuil plus strict
sudo -u casaguide $PY $P --token 1ae56a453526715ea98fea754598432c --stacked   # La Zenia
```

Par guide (voyageur ou logement) : les fiches `claude:` au-delà du seuil (distance,
catégorie, nom, statut, `source_ref`, `approx`), avec `--stacked` les groupes de fiches à
moins de 50 m (toutes catégories, toutes sources) ; en fin de sortie, le total par
catégorie et par passe (`local` = commerces de village, `estancos`, `market`…).

## 2. Déploiement courant (à chaque mise à jour)

**Une seule commande**, en tant que `casaguide` :

```bash
sudo -u casaguide /opt/casaguide/deploy.sh
```

`deploy.sh` (idempotent) : `git pull` → `pip install` **si** `requirements.txt`
a changé → migrations SQL nouvelles (idempotentes) → `seed.sql` (idempotent) →
calcule la **version d'assets** (SHA git court) écrite dans `backend/.env.deploy`
→ `systemctl restart casaguide` → **healthcheck** (`/health`, `/docs`, `/` → 200,
échoue bruyamment sinon) → unités systemd (installées si sudo, sinon commandes
EXACTES imprimées) → **recette** (OPS-8, § 2sexies).


### 1.30 Rubrique en échec ≠ rubrique vide ; commerces de village bornés (V2-114)

Aucune migration. Deux réglages nouveaux, facultatifs (les défauts sont la règle voulue) :

| Variable | Défaut | Rôle |
|---|---|---|
| `CASAGUIDE_LOCAL_COMMERCE_MAX_PER_CAT` | `3` | Nombre maximal de commerces demandés au modèle PAR CATÉGORIE (les plus proches du lieu du guide) ET gardés par catégorie et par guide (créés + déjà créés par un passage précédent, les plus proches du logement d'abord). |
| `CASAGUIDE_LOCAL_COMMERCE_MAX_GEOCODE` | `20` | Nombre maximal d'adresses de commerces de village géocodées par guide (même priorité que les estancos : indices code postal / localité, puis ordre de la mémoire). |

Ce qui change à l'exploitation :

- **Une catégorie dont la moisson échoue n'est plus « vide »** (La Zenia, 17/10 : Overpass
  en 502 sur toutes les catégories → quatre rubriques lues vides, 25 fiches web créées à
  ~20 km, puis la reprise a ramené six pharmacies de la carte à moins de 4,2 km). Elle est
  exclue de la collecte des commerces de village pour ce passage ; la reprise
  (`retry_N`) refait sa moisson comme avant. **La collecte web n'est PAS rejouée après la
  reprise** : un guide rural dont la reprise réussit sans commerce proche reste sans
  fiche web jusqu'à la prochaine génération (voir la dette du rapport V2-114).
- **Les fiches déjà en base comptent** : une catégorie qui a, pour ce guide, une fiche
  NON rejetée dans le rayon de proximité (`CASAGUIDE_LOCAL_COMMERCE_PROXIMITY_M`, 5 km)
  n'est pas vide, quelle que soit la moisson du jour. Une régénération ne relance donc
  plus la collecte pour une rubrique déjà couverte.
- **Demande** : « les commerces et services essentiels les plus PROCHES » du libellé du
  point, avec la commune officielle quand elle diffère, au plus N par catégorie ; la
  proximité décide, pas la limite communale (comme les estancos).
- **Mémoire de secteur des commerces de village** : version 5. Un fait de version 4 (les
  commerces d'Orihuela-ville) n'est PAS fusionné : à la première génération du secteur
  qui a besoin de la collecte, la ligne est réécrite avec la collecte bornée (une
  collecte web payée par secteur). Un secteur dont aucune rubrique n'est vide garde son
  fait v4, jamais lu.
- **Journal** : `steps.local_commerces` gagne `excluded_failed` (rubriques exclues pour
  échec de moisson), `max_per_cat`, `skipped_capped` (au-delà du plafond),
  `max_geocode`, `geocoded`, `skipped_geocode_budget` (non géocodées, borne atteinte),
  `merged_memory` (collecte fraîche seulement). Quand aucune rubrique n'est vide mais
  qu'une a été exclue pour échec, l'étape est écrite quand même (`source: skipped`,
  `void: []`, `excluded_failed`). `void` reste la liste des rubriques jugées vides.
- **Rien n'est supprimé ni déplacé dans les guides existants.**

Décompte `ops/far_web_pois.py` corrigé (toujours lecture seule, sans réseau) :

- `--stacked` ne groupe plus que des fiches de la MÊME catégorie à moins de 50 m, ou des
  fiches au même point exact (1 m) quelle que soit la catégorie — le compte du 9/12
  (1 059 groupes, 2 990 fiches) mélangeait des voisins de catégories différentes ;
- une fiche est « lointaine » au-delà du rayon de SA passe : `--max-m` (10 km) pour les
  passes de proximité, 25 km pour les marchés (`MARKET_MAX_DIST_M`), 30 km pour les
  boutiques de tabac (`CASAGUIDE_TOBACCO_SHOP_RADIUS_M`) ; chaque ligne affiche
  « (rayon X km) » et le total rappelle les rayons appliqués.

### 1.31 Ce qu'un autre géocodeur sauverait — mesure en lecture seule (V2-115)

Aucune migration, aucun réglage, **aucun changement de comportement** : un script de
mesure, `ops/geocode_compare.py`. Il rejoue, adresse par adresse, le chemin de placement
ACTUEL de chaque passe web (fonctions du pipeline appelées telles quelles, rien n'est
écrit) et interroge les géocodeurs candidats du pays : **CartoCiudad** (ES), **GeoAdmin**
(CH, 1 requête / 3 s), **Géoplateforme** (FR), **Photon** (tous pays — instance publique
réservée à un usage « très occasionnel » ; injoignable depuis le poste de dév le 9/12).
Base ouverte en transaction **lecture seule**, refermée avant tout appel réseau ; aucun
appel au modèle (coût nul) ; User-Agent du dépôt.

```bash
PY=/opt/casaguide/.venv/bin/python; P=/opt/casaguide/ops/geocode_compare.py
sudo -u casaguide $PY $P --country ES --limit 50                # faits en vigueur, ES
sudo -u casaguide $PY $P --country ES --types rental_web,markets --save /tmp/gc.json
$PY $P --addresses /opt/casaguide/ops/data/v2115_adresses_refusees.txt   # sans base
$PY $P --country CH --services geoadmin                         # un service seulement
```

- **Entrée** : les faits de secteur EN VIGUEUR (`area_facts`, `superseded_at IS NULL`)
  des passes à adresses — `rental_web`, `markets`, `estancos`, `tobacco_shops`,
  `local_commerces`, `activities` (`--types`). Le baby-sitting n'est pas rejoué : il ne
  géocode rien. Repère = point de collecte du fait (`area_facts.geom`), commune =
  `admin_area`.
- **`--addresses`** : une adresse par ligne, `adresse | passe | lat,lon | commune | pays`
  (champs facultatifs). Sans point, le repère est le centre de la commune (Nominatim),
  signalé sur chaque ligne.
- **Sortie** : une ligne par adresse (chemin actuel : placée + précision, ou PERDUE + motif ;
  chaque service : précision, distance au repère, écart avec l'actuel, verdict), puis un
  total par pays · passe · service : placées par l'actuel, **GAIN** (perdue, placée par le
  service à la rue ou au numéro à moins de 15 km du repère), **DÉSACCORD** (placée par les
  deux à plus de 500 m — à lire à l'œil), perdues par les deux, erreurs du service ; et par
  pays · passe, les adresses placées par **personne**.
- **`--save`** : réponses BRUTES de chaque service (url, paramètres, statut, corps) + trace
  Nominatim du chemin actuel, prêtes pour des fixtures.
- Un service en erreur est noté et n'arrête pas le passage ; trois erreurs de suite le
  mettent hors jeu pour le reste du passage.
- **Non rejoué** (il faudrait la moisson du guide) : l'appariement par nom aux POI
  moissonnés, le repli OSM par tag des activités, l'anti-empilement, plafonds et budgets.
  Une adresse « perdue » ici a donc pu être sauvée en production par un jumeau OSM.

Durée : environ 10 s par adresse (Nominatim 1 req/s, un à deux appels par service).

### 1.32 Second recours de géocodage (Espagne) et loueurs gardés (V2-116)

Aucune migration. **Second recours COUPÉ par défaut** : sans réglage, le placement des
marchés, estancos, boutiques de tabac, commerces de village et activités est identique à
`c47a0b7` (positions, motifs et requêtes Nominatim — test d'équivalence).

**Ce qui change dès le déploiement (partie B, sans réglage) — les loueurs web** : l'adresse
d'un loueur passe par le découpage (`geocode_place`) au lieu de la recherche libre, et
n'est posée que si la position est précise (rue/toit, jamais « city » ni autre commune) et
à moins du rayon maximal de la rubrique `rental` (`poi_categories.max_radius_m`, 25 km).
`steps.rental_web` porte `radius_m` et, s'il y a des refus, `skipped_by_reason`
(`far` / `imprecise` / `unplaced`). Un loueur jusqu'ici posé à tort (centroïde, rue
homonyme lointaine) n'est plus proposé aux PROCHAINES générations ; rien n'est supprimé ni
déplacé dans les guides existants.

**Activer le second recours** (`backend/.env`, puis redémarrage) — après mesure :

```bash
# 1. Mesurer en production le chemin NOUVEAU (rien n'est écrit, aucun appel au modèle)
PY=/opt/casaguide/.venv/bin/python; P=/opt/casaguide/ops/geocode_compare.py
sudo -u casaguide $PY $P --country ES --limit 150 --with-fallback
#    → par passe : « actuel N » (= chemin nouveau), « dont K par le second recours »,
#      et pour chaque adresse sauvée la ligne « second recours : numero|rue « … »
#      (commune par nom|code postal) » à lire à l'œil.
# 2. Activer
CASAGUIDE_GEOCODE_FALLBACK=ES
```

| Réglage | Défaut | Rôle |
|---|---|---|
| `CASAGUIDE_GEOCODE_FALLBACK` | *(vide)* | pays où le second recours s'applique (`ES` = CartoCiudad) ; vide = aucun |
| `CASAGUIDE_GEOCODE_FALLBACK_TIMEOUT` | `5` | délai d'attente d'une requête (s) |
| `CASAGUIDE_GEOCODE_FALLBACK_INTERVAL` | `1.0` | au plus une requête par intervalle (file du processus) |
| `CASAGUIDE_GEOCODE_FALLBACK_MAX_ERRORS` | `3` | échecs de suite avant hors jeu pour le guide |
| `CASAGUIDE_CARTOCIUDAD_URL` | `https://www.cartociudad.es/geocoder/api/geocoder` | point d'accès |

- **Quand** : seulement si le chemin actuel ne rend AUCUNE position acceptable (repli au
  centre d'un village compris) — jamais à la place d'une position trouvée.
- **Gardes** (toutes) : précision « numero » ou « rue » du premier candidat ; commune du
  service = commune de l'adresse ou commune officielle du guide (formes officielles
  « Xàbia/Jávea », « Alacant/Alicante », trait d'union « Teulada-Moraira », lieu-dit en
  `poblacion`), ou code postal de l'adresse parmi ceux du résultat (« 03710 Calpe » ↔ Calp) ;
  distance au logement dans le rayon de la passe (loueurs 25 km, marchés et activités
  25 km, estancos et commerces de village 10 km, boutiques de tabac 30 km).
- **Fiche** : `completion_meta._geocode` = `{service, precision, approx, commune, label,
  on, attribution}` (activités : clé `geocode` de l'entrée). « rue » = approximative
  (cercle sur la carte). Compter : `SELECT count(*) FROM pois WHERE completion_meta ?
  '_geocode';`. Revenir en arrière : réglage vide (les fiches déjà créées restent ; les
  trouver par cette clé).
- **Journal** : `steps.<passe>.geocode_fallback` = `{asked, placed, not_found, errors,
  out_of_play, refused_precision, refused_commune, refused_distance}` (clés à zéro omises ;
  absent si rien n'a été demandé) ; ligne de progression « second recours : … ».
- **Bornes** : `estanco_max_geocode` et `local_commerce_max_geocode` comptent aussi ces
  requêtes (une adresse qui passe au second recours consomme deux unités ; borne atteinte
  → pas de requête).
- **Mention de la source** : « CC-BY 4.0 scne.es » ajoutée au pied du guide (« … données
  OpenStreetMap ») seulement si une position affichée en vient.

### 1.33 Banc de qualification calibré ; rejeu des contrôles (V2-117)

Aucune migration, aucun réglage nouveau, aucun changement de la fabrication des guides.
Seuls changent les contrôles du banc, son rapport, `ops/qualify_country.py` et
`ops/airports_abroad.py`.

```bash
# Rejouer les contrôles d'aujourd'hui sur un passage existant (rien régénéré, rien payé ;
# seuls les sites web sont relevés de nouveau, deux essais espacés de 20 s) :
sudo -u casaguide /opt/casaguide/.venv/bin/python /opt/casaguide/ops/qualify_country.py ES --recheck ae0e522f
sudo -u casaguide /opt/casaguide/.venv/bin/python /opt/casaguide/ops/qualify_country.py ES --recheck 030d60ee
sudo -u casaguide /opt/casaguide/.venv/bin/python /opt/casaguide/ops/qualify_country.py ES --recheck c203868b
```

Le rejeu écrit `backend/var/qualification/ES-AAAA-MM-JJ-reverif-<passage>-HHMMSS.md` (le
rapport d'origine reste), et en base seulement `report`, `report_path` et `verdict` du
passage (`report.recheck` garde le verdict et le fichier d'origine). Il ne se combine pas
avec `--run`, `--sites` ni `--restart`.

Ce que dit désormais le rapport :

- **Numéros d'urgence** : vert si chaque guide a un numéro vraisemblable et qu'un numéro au
  moins est commun aux guides ; orange si aucun n'est commun ; rouge si un guide n'en a
  aucun. Les numéros propres à une commune sont listés sous « À vérifier par l'auditeur ».
- **Sites web** : seuls les MORTS (404, 410, nom de domaine inexistant, aux deux essais)
  comptent dans le pourcentage ; les INDÉTERMINÉS (refus d'automate, 5xx, délai, connexion
  refusée) sont listés à l'auditeur.
- **Distance à l'ancre** : une fiche créée par une passe web est jugée sur la borne de sa
  passe, lue dans les réglages du pipeline (`CASAGUIDE_WEB_PLACE_MAX_HOME_M` pour les
  estancos, etc.).
- **Aéroports** (nouveau) : liste par guide (pays, rôle, temps) ; rouge sans aéroport ;
  orange si le principal est dans un autre pays, ou si un temps dépasse la borne du
  pipeline pour son rôle ; écartés « injoignables par la route » rappelés.
- **Pannes techniques** : l'alerte « incohérence mémoire/coût » est un orange expliqué
  (collecte partielle des règles de service étiquetée « mémoire » par le pipeline ; coût
  réel — étiquette corrigée en V2-118, § 1.34, pour les guides fabriqués depuis).
- **Estimation à blanc** : médiane des derniers guides du pays, et la phrase « le coût
  réel dépend de ce qui est déjà en mémoire ».

`ops/airports_abroad.py` compte à part les aéroports de pays inconnu (« ? »).

### 1.34 Liens morts retirés à la fabrication ; étiquette « mémoire + collecte partielle » (V2-118)

Aucune migration. **Rien n'est retiré des guides existants.** Tout est COUPÉ par défaut :
`CASAGUIDE_DEAD_LINKS=0` = fabrication d'avant à l'octet près (prouvé contre `233beb7`,
guide voyageur et guide de logement, `tests/test_dead_links_off_golden.py`).

```bash
# 1. Décompte à blanc (LECTURE SEULE, réseau borné) : ce qui serait retiré, par guide.
sudo -u casaguide /opt/casaguide/.venv/bin/python /opt/casaguide/ops/dead_links.py --limit 3
sudo -u casaguide /opt/casaguide/.venv/bin/python /opt/casaguide/ops/dead_links.py --token <guide_token>

# 2. Activation (décision d'André), dans backend/.env, puis redémarrage du service :
CASAGUIDE_DEAD_LINKS=1
# Réglages (défauts) :
# CASAGUIDE_DEAD_LINKS_TIMEOUT_S=5        délai d'attente d'un essai
# CASAGUIDE_DEAD_LINKS_PARALLEL=16        essais simultanés
# CASAGUIDE_DEAD_LINKS_RETRY_GAP_S=20     écart minimal entre les deux essais d'un mort
# CASAGUIDE_DEAD_LINKS_MAX_WAIT_S=4       budget de l'attente ajoutée en fin de guide
# CASAGUIDE_DEAD_LINKS_WITNESS=https://www.wikipedia.org/   site témoin (vide = aucun)

# 3. Rétablir un lien retiré (fiche retenue OU suggérée ; auteur « support ») :
sudo -u casaguide /opt/casaguide/.venv/bin/python /opt/casaguide/ops/revert_changes.py --dead-link <poi_id> --dry-run
sudo -u casaguide /opt/casaguide/.venv/bin/python /opt/casaguide/ops/revert_changes.py --dead-link <poi_id>
```

Règle (la même que le banc, `enrich/dead_links.py`) : MORT = 404, 410 ou nom de domaine
inexistant, aux DEUX essais ; tout le reste est indéterminé et ne change rien. Le lien
part, la fiche reste. Jamais une saisie humaine (`website` dans `human_fields` : ni
essayée ni retirée), jamais un lien rétabli à la main. **Réseau en panne** (plus de la
moitié des sites sans aucune réponse au premier essai, ou témoin muet à l'un des deux
essais) : rien n'est retiré pour ce guide, l'étape le dit (`network_down`).

Trace : `pois.completion_meta._dead_link` (ancienne adresse, motif, date, les deux
réponses, job) — toujours ; en plus une ligne `content_changes` (auteur `system`, lot et
job du guide) quand la fiche est retenue au moment du retrait (guide voyageur : le retrait
se fait après le juge, avant la publication). Journal du job : étape `dead_links` (essayés,
vivants, indéterminés, morts retirés, épargnés, réseau en panne, attente ajoutée) ; la
recette l'affiche avec la dernière génération.

Durée : les premiers essais partent à la fin de la moisson et pendant le juge ; en fin de
guide, l'attente ajoutée ne dépasse jamais le budget (mesure sur 200 fiches simulées :
1,9 s ; pire cas, tout lancé au dernier moment : 2,0 s et rien retiré — les premiers essais encore en cours n’ont droit qu’à la moitié du budget, les seconds essais au reste).

Étiquette mémoire : une passe de règles de service servie en partie par la mémoire, qui
paie les lieux inconnus, s'écrit désormais `source: memory_partial` (« mémoire + collecte
partielle », `asked`, `cost_cts`) ; l'alerte « incohérence mémoire/coût » ne se lève plus
pour elle, et se lève toujours pour une passe « mémoire » qui paie sans lieu demandé. Les
guides fabriqués avant gardent leur alerte enregistrée (non réécrite).

### 1.35 Téléphone privé de son indicatif ; décompte des liens morts qui attend (V2-118b)

Aucune migration. **Nouvelle dépendance** : `phonenumberslite==9.0.45` (portage Python de
libphonenumber, Apache-2.0, pur Python, sans dépendance ; 474 Ko, 5,3 Mo installé — la
version « lite » n'a ni géocodeur ni opérateurs). `deploy.sh` l'installe de lui-même
(empreinte de `requirements.txt` changée). **Rien n'est réécrit dans les guides
existants.** Tout est COUPÉ par défaut : `CASAGUIDE_PHONE_REPAIR=0` = fabrication de
`841ed84` à l'octet près (voyageur et logement, `tests/test_phone_repair_off_golden.py`).

```bash
# 1. Décompte à blanc (LECTURE SEULE, SANS RÉSEAU), par pays ouvert :
sudo -u casaguide /opt/casaguide/.venv/bin/python /opt/casaguide/ops/phone_repair.py
sudo -u casaguide /opt/casaguide/.venv/bin/python /opt/casaguide/ops/phone_repair.py --country CH --list 200

# 2. Activation (décision d'André), dans backend/.env, puis redémarrage du service :
CASAGUIDE_PHONE_REPAIR=1

# 3. Rétablir un numéro réécrit (fiche retenue OU suggérée ; auteur « support ») :
sudo -u casaguide /opt/casaguide/.venv/bin/python /opt/casaguide/ops/revert_changes.py --phone-repair <poi_id> --dry-run
sudo -u casaguide /opt/casaguide/.venv/bin/python /opt/casaguide/ops/revert_changes.py --phone-repair <poi_id>
```

Règle (`enrich/phone_repair.py`), pour un numéro écrit avec « + » ou « 00 », dans un guide
d'un pays OUVERT du registre : non valable en international ET valable en national du pays
du guide → réécrit au format international de la bibliothèque (`+956437122` →
`+34 956 43 71 22`) ; valable des DEUX façons (`+956437122` est aussi un numéro valable du
Myanmar) → réécrit seulement si le pays de la FICHE est connu et égal à celui du guide,
sinon intact et listé « ambigu » ; valable en international seulement → intact (vrai
numéro étranger) ; valable d'aucune façon → intact. Une fiche dont le pays est connu et
différent n'est jamais réparée. Jamais une saisie humaine, jamais une fiche d'urgence ou
de santé, jamais un numéro rétabli à la main.

Pays de la fiche, lu dans la base sans réseau : aéroport (pays gardé, sinon OurAirports),
`source_tags.addr:country` (OSM, rare), second recours de géocodage (`_geocode`,
CartoCiudad → ES), fiche créée par une passe web et placée (`source` web/claude : géocodage
restreint au pays du guide). Une fiche OSM ou Overture sans adresse de pays reste
« inconnu » : ses numéros ambigus ne sont pas réparés.

Trace : `pois.completion_meta._phone_repair` (ancienne et nouvelle valeur, classe, pays de
la fiche et sa provenance, date, job) + une ligne `content_changes` quand la fiche est
retenue. Journal du job : étape `phone_repair` (compte par classe, réécrits, laissés) ;
la recette l'affiche.

Banc : le contrôle « Téléphones au format du pays » ignore une fiche dont le pays est
connu et différent de celui du guide (aéroport : pays d'OurAirports) — Malpensa
`+39 02 232323` dans le guide de Grächen n'est plus signalé ; pays inconnu : inchangé.

**Décompte des liens morts** (`ops/dead_links.py`) : il prend désormais son propre budget
(`dead_links.unhurried_budget` : premiers essais, écart de 20 s, second essai — sans
réglage à passer) au lieu des 4 s de la fabrication, et affiche les liens « trop tôt pour
juger » s'il en reste. La fabrication garde ses 4 s ; son étape `dead_links` portait déjà
`second_try_too_soon`, la ligne de progression et la recette le disent maintenant
(« N indéterminé(s) dont M trop tôt pour juger »). Durée du décompte : de l'ordre de
20 à 30 s par guide quand un mort doit attendre son second essai.

### 2sexies. Recette en une commande (OPS-8)

À la fin de chaque `deploy.sh`, et à la demande :

```bash
sudo -u casaguide /opt/casaguide/ops/recette.sh
```

Rapport court, **lecture seule** (base ouverte en transaction READ ONLY, aucun
fichier écrit, aucun appel payant, aucun secret, quelques secondes), à coller tel quel
à l'architecte : version (commit + migrations rejouées), services `casaguide` /
`caddy` / `postgresql` + timers sauvegarde et watchdog, `/health` (code + version
servie), disque, mémoire, démarrage système, dernière sauvegarde locale, dernière copie
hors site, dernière revérification nocturne, dernière génération de guide voyageur
(durée, coût, étapes > 5 s, collectes fraîches et leur raison, lots du juge), watchdog
(**deux lignes distinctes**, OPS-9 : les relances automatiques — dernière, nombre sur 7
jours — et les épisodes « injoignable de l'extérieur » — dernier, durée, nombre et durée
cumulée sur 7 jours). Le bloc final **« À REGARDER »** ne liste que
l'anormal (service arrêté, `/health` ≠ 200 ou autre version que le dépôt, sauvegarde
ou copie hors site > 26 h ou absente, disque > 80 %, mémoire > 90 %, lot du juge en
échec, logement en échec à la revérification, redémarrage automatique récent —
`watchdog : …` —, épisode injoignable récent — `réseau : …`, signalé à part : ce n'est
pas l'application), sinon « rien à signaler ».

### 2septies. Le site injoignable mais l'application saine (OPS-9)

Constat des 9 et 10/12 : cinq relances de `casaguide` (« injoignable (ConnectError) »)
alors que l'application n'était jamais tombée ; la machine avait perdu son adresse
(`systemd-networkd` : « ens3: DHCPv4 address … acquired » à 07:16:57 le 10/12, juste
après la fin des mises à jour automatiques à 06:47). Une sonde par l'adresse publique ne
distingue pas une panne de l'application d'une coupure du réseau, et une relance
interrompt ce qui tourne.

Depuis OPS-9, le watchdog (`docs/ops.md` § 2) sonde aussi l'application **en local**
(`CASAGUIDE_WATCHDOG_APP_URL`, défaut `http://127.0.0.1:8000/health` — l'adresse
d'écoute d'uvicorn dans `ops/casaguide.service` ; aucun port ouvert, aucune unité
modifiée) et ne relance que sur panne **locale** (mêmes seuil et délai qu'avant).
Application et Caddy sains en local + sonde publique en échec = **épisode « injoignable
de l'extérieur »** : aucune relance, un e-mail à l'ouverture (souvent reçu au retour du
réseau), un à la fermeture avec la durée, une ligne dans
`/var/lib/casaguide/watchdog-restarts.jsonl` :

```json
{"type": "unreachable", "at": 1796887017.0, "start": 1796885217.0, "end": 1796887017.0, "duration_s": 1800.0, "detail": "injoignable (ConnectError)"}
```

Les lignes d'avant OPS-9 (sans `type`) restent lues comme des relances. Un épisode en
cours au moment d'un redémarrage de la machine est perdu (l'état vit en `/run`). La
**cause** de la perte du réseau (DHCP après les mises à jour) se traite sur le serveur,
hors dépôt. À regarder pendant un épisode : `journalctl -u systemd-networkd`,
`ip addr show ens3`, `journalctl -u casaguide-watchdog`.

Code de sortie : 0 rien à signaler, 1 anomalie(s), 2 erreur de la recette. Dans
`deploy.sh`, le déploiement est déjà fait : la recette ne l'annule jamais (code 0),
mais la dernière ligne dit « déploiement OK — version … — RECETTE : anomalie(s) » ou
« RECETTE EN ÉCHEC ». Ajouter une vérification : `docs/ops.md` § 8.

### 2bis. Rattrapages post-migration (une fois par migration concernée)

Une migration ajoute une colonne/table **vide** ; le **contenu applicatif** posé
par le code à la création d'un logement (règles d'entretien, catalogue de demandes)
n'existe donc pas sur les logements **antérieurs**. Après un `deploy.sh` qui
introduit un tel état, lancer **une fois** le script de rattrapage idempotent
correspondant (à blanc d'abord avec `--dry-run`) :

```bash
# V2-23b (volet 1) — care_rules par défaut + catalogue de demandes sur l'existant.
# Réutilise les mêmes fonctions que la création (jamais une copie du JSON en SQL).
sudo -u casaguide /opt/casaguide/.venv/bin/python \
     /opt/casaguide/ops/backfill_care.py --dry-run   # compte sans écrire
sudo -u casaguide /opt/casaguide/.venv/bin/python \
     /opt/casaguide/ops/backfill_care.py             # applique + commit
```

Idempotent : ne touche que les logements où `care_rules = {}` et saute les codes de
catalogue déjà présents → ré-exécutable sans risque. (Voir CLAUDE.md, « Migrations
& amorçage » : tout état amorcé à la création exige un backfill.)

### 2ter. Activer la fusion Overture (V2-52 volet 1)

Décision de sources (benchmark 2026-09-09) : **OSM le factuel, Overture le
commercial**. La fusion (banques pour les distributeurs, comblement des catégories
commerciales vides, enrichissement tél/site par appariement) est **désactivée par
défaut** — l'extraction bbox DuckDB/S3 est un flux réseau sortant supplémentaire à
allumer sciemment. Pour l'activer sur le serveur, ajouter à `backend/.env` puis
redémarrer :

```ini
CASAGUIDE_OVERTURE=1
# CASAGUIDE_OVERTURE_RELEASE=      # vide → dernière release détectée sur S3
```

`duckdb` est installé par `deploy.sh` (via `ops/requirements.txt`). Best-effort
**absolu** : un échec S3/duckdb est tracé dans `enrichment_jobs.steps.overture`
(`ok:false`) et le job **termine sur OSM seul** (jamais un job cassé par la source
secondaire). Aucune migration, aucun backfill (les POI existants ne sont pas
retouchés ; l'apport Overture arrive au prochain (ré)enrichissement). Recette :
enrichir une fiche jetable urbaine (distributeurs = banques nommées avec téléphone)
et une fiche rurale (une catégorie vide au run OSM seul est comblée). Le benchmark
lecture seule reste `ops/source_benchmark.py`.

### 2ter-bis. Cache Overture par zone (V2-84)

Sans cache, chaque génération lit Overture **en ligne sur S3** : 15 à 92 s (69 s mesurées
sur La Zenia), et une panne S3 prive le guide de ses contacts commerciaux. Avec le cache
de la zone, la même lecture prend **0,2 s** et rend **exactement les mêmes lieux** (21 723
sur 21 723, recette du 06/10). Le pipeline lit le cache **seulement si la zone couvre
entièrement** la requête (logement ± 25 km) ; sinon il lit S3 comme avant.

**Zones** : `ops/overture_zones.json` (Costa Blanca, Bali, Gironde au départ). Ajouter une
destination = ajouter une zone (id, nom, bbox avec ~0,3° de marge) — aucun code.

**Construire / reconstruire** (sur le serveur, utilisateur `casaguide`) :

```bash
sudo -u casaguide /opt/casaguide/.venv/bin/python /opt/casaguide/ops/overture_cache.py --list
sudo -u casaguide /opt/casaguide/.venv/bin/python /opt/casaguide/ops/overture_cache.py --all
sudo -u casaguide /opt/casaguide/.venv/bin/python /opt/casaguide/ops/overture_cache.py --zone bali
sudo -u casaguide /opt/casaguide/.venv/bin/python /opt/casaguide/ops/overture_cache.py --stale
```

Mesure de référence (Costa Blanca, 06/10) : 134 230 lieux, **15,5 Mo**, 133 s,
**pic mémoire 513 Mo** (plafond DuckDB 1 Go). Les fichiers vivent dans
`backend/var/overture/` (hors git) : `<zone>.parquet` + `<zone>.json` (release d'origine,
date de construction). Écriture **atomique** : reconstruire pendant une génération est sans
risque.

**Mémoire (VPS 3,8 Go)** : DuckDB est plafonné et déborde **en flux sur disque**
(`backend/var/overture/duckdb_tmp/`). Réglages dans `backend/.env` :

```ini
# CASAGUIDE_DUCKDB_MEMORY_LIMIT=1GB        # plafond DuckDB (défaut 1 Go)
# CASAGUIDE_DUCKDB_THREADS=2
# CASAGUIDE_OVERTURE_CACHE_MAX_AGE_DAYS=60 # au-delà : steps.overture.stale + avertissement
# CASAGUIDE_OVERTURE_CACHE_DIR=            # défaut backend/var/overture
# CASAGUIDE_OVERTURE_ZONES=                # défaut ops/overture_zones.json
```

**Fraîcheur** : un cache de plus de 60 jours reste utilisé mais est **signalé** dans le
journal du job (`steps.overture.stale`, avec la commande de reconstruction). Chaque job dit
d'où il a lu : `steps.overture.read_from` = « cache local (zone X, release Y, âge N j) » ou
« lecture S3 (release Y) ».

**Timer : proposé, pas imposé.** `ops/optionnel/casaguide-overture-cache.{service,timer}`
(hebdomadaire, `--stale` : ne reconstruit que les zones absentes ou périmées, `MemoryMax`
1,8 Go). `deploy.sh` **n'installe pas** ce dossier ; pour l'activer :

```bash
sudo cp /opt/casaguide/ops/optionnel/casaguide-overture-cache.{service,timer} /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now casaguide-overture-cache.timer
```

### 2quater. Déploiement pendant une génération de guide voyageur (V2-64)

`deploy.sh` fait un `systemctl restart casaguide` **franc** : il n'attend pas la fin
des tâches de fond en vol. Une **génération de guide voyageur** (achat payant) en cours
au moment du restart est donc **tuée** — c'est la cause de l'incident Remaufens (14/09 :
commande figée en `generating`, client sur une roue éternelle, aucun e-mail).

C'est **acceptable** parce qu'un **chien de garde** rattrape :

1. **Au démarrage** (lifespan de l'app) : TOUTE commande payée orpheline (`generating`
   ou `paid`) est reprise **immédiatement** et sa génération **relancée** (les
   `BackgroundTasks` ne survivent pas au restart → après un reboot, tout `generating`
   est par définition orphelin). C'est le rattrapage du cas « restart de déploiement ».
2. **Périodiquement** (`casaguide-recover-orders.timer`, §1.14) : backstop pour une
   tâche morte **sans** redémarrage — reprend au-delà du seuil d'ancienneté.

La relance est **sûre** : une commande bloquée en `generating` signifie toujours un
processus mort (une **erreur** de pipeline est rattrapée et passe la commande en
`failed`, jamais bloquée), donc relancer ne boucle jamais sur un pipeline fautif. Le
**verrou atomique** de génération garantit qu'une commande n'est jamais générée deux
fois (app + timer). Rien à faire à la main ; vérifier au besoin
`journalctl -u casaguide | grep orpheline` et `journalctl -u casaguide-recover-orders`.

---

## 3. Versionnage des assets (cache-busting automatique)

Dette connue traitée : plus besoin de `Cmd+Option+R` ni de bump manuel du
service worker. À chaque déploiement, `deploy.sh` stampe `CASAGUIDE_ASSET_VERSION`
= SHA git court. L'API (`backend/api/assets.py`) :

1. sert `index.html` et les pages guide/staff avec `?v=<sha>` sur les balises
   JS/CSS locales (busting positif) ;
2. sert tous les fichiers statiques du front en `Cache-Control: no-cache`
   (revalidation ETag → un module ES modifié est toujours re-téléchargé, même
   les imports relatifs sans `?v`) ;
3. injecte `<sha>` dans le **nom des caches du service worker** (`/guide/sw.js`,
   placeholder `__ASSET_VERSION__`) → chaque déploiement réactive le SW et purge
   les anciens caches.

En local/dev (variable absente), la version vaut `dev` (comportement stable).

---

## 4. Bascule vers un nom de domaine (Let's Encrypt) — FAIT le 17/07/2026 (M-27)

**Domaine technique provisoire** : `guide.holaquetalimmo.es` (sous-domaine créé
chez Infomaniak → `A` vers `179.237.85.250` ; **aucun** autre enregistrement du
domaine touché — le site immobilier `holaquetalimmo.es` vit dessus). Le jour où la
**marque définitive** sera choisie, elle redirigera ici de la même façon (le bloc
« domaine définitif » est décrit en tête de `ops/Caddyfile`).

Déroulé réellement appliqué (le runbook théorique tenait, à deux améliorations près
notées ci-dessous) :

1. **DNS** : vérifier la propagation avant tout — `dig +short guide.holaquetalimmo.es`
   doit renvoyer `179.237.85.250` (confirmé aussi via `@8.8.8.8` / `@1.1.1.1`).
2. **Caddyfile** (`ops/Caddyfile`, copié dans `/etc/caddy/Caddyfile`) :
   - bloc de site `guide.holaquetalimmo.es { … }` → Caddy obtient et renouvelle le
     cert Let's Encrypt **automatiquement** (challenge `tls-alpn-01`), et active la
     redirection **http→https** automatiquement (plus besoin de la gérer à la main) ;
   - `email av@weemo.ch` dans le bloc global (contact Let's Encrypt) ;
   - `auto_https disable_redirects` **supprimé** ;
   - HSTS **activé** dans le snippet `(securite)` : `max-age=15552000; includeSubDomains`
     (180 j pour commencer, **sans preload** — le preload est irréversible) ;
   - **[écart au runbook, amélioration]** l'ancienne adresse par IP est **conservée**
     en **redir 301** (`http://` **et** `https://179.237.85.250 { tls internal }`) vers
     `https://guide.holaquetalimmo.es{uri}` : les liens/QR déjà partagés (l'ancien
     `CASAGUIDE_PUBLIC_BASE_URL`) continuent de mener au guide sans page morte.
   - Validation + normalisation : `sudo caddy validate --config … --adapter caddyfile`
     puis `sudo caddy fmt --overwrite /etc/caddy/Caddyfile` (le dépôt est resynchronisé
     sur cette version formatée).
3. **Reload + obtention du cert** : `sudo systemctl reload caddy`, puis vérifier les
   logs (`sudo journalctl -u caddy`) : `certificate obtained successfully`. Un
   avertissement `failed to install root certificate` peut apparaître : il concerne
   **uniquement** la CA locale du `tls internal` (IP), pas Let's Encrypt — cosmétique.
4. **`backend/.env`** : `CASAGUIDE_PUBLIC_BASE_URL=https://guide.holaquetalimmo.es`
   et `CASAGUIDE_CORS_ORIGINS=https://guide.holaquetalimmo.es`, puis
   `sudo systemctl restart casaguide`. (Au passage, un doublon de la ligne
   `CASAGUIDE_PUBLIC_BASE_URL` a été nettoyé ; permissions `600` / propriété
   `casaguide` reconfirmées.) Les futurs QR PDF et liens copiés portent le domaine.
5. **Validation curl** (toutes vertes le 17/07/2026) :
   - cert : `openssl s_client -connect guide.holaquetalimmo.es:443 -servername
     guide.holaquetalimmo.es | openssl x509 -noout -subject -issuer -dates` →
     `issuer=Let's Encrypt`, `subject=CN=guide.holaquetalimmo.es`, `notAfter=Oct 15 2026` ;
   - `curl -s -w '%{http_code} ssl_verify=%{ssl_verify_result}' https://guide.holaquetalimmo.es/health`
     → `200 ssl_verify=0` (chaîne de confiance OK) ; `/docs` → `200` ;
   - en-têtes sur `/` : `strict-transport-security`, `x-content-type-options`,
     `x-frame-options`, `referrer-policy` présents, `Server` masqué ;
   - guide publié réel : `GET /g/{token}` → `200` (titre `Villa Ballarin — Guide du
     logement`), `/g/{token}/data` → `200 application/json; charset=utf-8` ;
   - redirections : `http://guide.holaquetalimmo.es/…` → `308` vers `https://…` ;
     `http(s)://179.237.85.250/…` → `301` vers `https://guide.holaquetalimmo.es{uri}`.

**Renouvellement automatique** : géré **en interne par Caddy** (pas de cron/timer à
prévoir) ; cert + clé + méta ACME persistés sous
`/var/lib/caddy/.local/share/caddy/certificates/…/guide.holaquetalimmo.es/`.

HTTPS de confiance → le prérequis du **mode hors-ligne PWA (service worker, M-10)**
est désormais **levé**.

### 4bis. Bascule vers la marque **Holaguia** — FAIT le 19/07/2026 (M-28)

`holaguia.com` devient l'adresse **canonique** du produit ; tout le reste y redirige
en 301. Le domaine technique `guide.holaquetalimmo.es` (M-27) devient une simple
redirection — les liens/QR déjà partagés survivent.

**DNS (Infomaniak, `A` → `179.237.85.250`)** — au moment de la bascule, RÉSOLVAIENT :
`holaguia.com`, `www.holaguia.com`, `holaguia.ch`, `guide.holaquetalimmo.es`.
**Ne résolvait PAS encore** : `holaguia.es` (délégation .es non publiée par le
registrar) → laissé **prêt-commenté** dans le Caddyfile (voir plus bas).

Déroulé appliqué :
1. **Caddyfile** (`ops/Caddyfile`) : bloc de site canonique `holaguia.com { … }`
   (reverse_proxy `127.0.0.1:8000`) ; un bloc de redir 301 groupé
   `www.holaguia.com, holaguia.ch, guide.holaquetalimmo.es` ; l'IP (http+https)
   redirige aussi vers `holaguia.com`. Chaque nom qui résout obtient son cert
   Let's Encrypt (tls-alpn-01) automatiquement.
2. **Déploiement** : `git pull` sur `/opt/casaguide`, puis
   `sudo cp /opt/casaguide/ops/Caddyfile /etc/caddy/Caddyfile`,
   `sudo caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile`,
   `sudo systemctl reload caddy`. Vérifier `journalctl -u caddy` :
   `certificate obtained successfully` pour chaque nom.
3. **`backend/.env`** : `CASAGUIDE_PUBLIC_BASE_URL=https://holaguia.com` et
   `CASAGUIDE_CORS_ORIGINS=https://holaguia.com`, puis
   `sudo systemctl restart casaguide`.
4. **Validation** : cert `subject=CN=holaguia.com`, `issuer=Let's Encrypt` ;
   `https://holaguia.com/health` → `200 ssl_verify=0` ; chaque redirection
   (`www`, `.ch`, `guide.holaquetalimmo.es`, IP) → `301` vers `https://holaguia.com`.

**`holaguia.es` — geste restant (délégation .es en attente)** : son bloc est
**prêt-commenté** en bas de `ops/Caddyfile`. Tant que `holaguia.es` ne résout pas,
le **laisser commenté** — activé, Caddy échouerait en boucle sur le challenge
tls-alpn-01 (aucun cert possible sans DNS pointant sur ce serveur). Dès que
`dig +short holaguia.es` renvoie `179.237.85.250` :

```bash
# décommenter le bloc `holaguia.es { … }` dans ops/Caddyfile, puis :
sudo cp /opt/casaguide/ops/Caddyfile /etc/caddy/Caddyfile
sudo caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
sudo systemctl reload caddy   # Caddy obtient le cert .es automatiquement
```

Aucune autre modif : `.es` n'est qu'une redirection de plus, pas de changement de
`CASAGUIDE_PUBLIC_BASE_URL`.

---

## 5. Sauvegarde & restauration

- **Quoi** : `pg_dump -Fc` (base) + `tar` des médias, dans `/opt/casaguide/backups`,
  **rotation 14 jours** (`ops/casaguide-backup.sh`, timer 03:30), puis **copie hors
  site** vers Swiss Backup (§ 5.1).
- **Restauration testée** dans une base **neuve et temporaire** (ne touche aucune base
  existante). Le script s'exécute **avec `sudo`** : postgis n'étant pas une extension
  « trusted », seul le superutilisateur `postgres` peut la (re)créer ; la restauration
  elle-même se fait ensuite en tant que `casaguide` (propriétaire des objets).

```bash
sudo /opt/casaguide/ops/casaguide-restore.sh \
     /opt/casaguide/backups/casaguide-AAAAMMJJ-HHMMSS.dump
# → demande « OUI », crée la base NEUVE « casaguide_restore_AAAAMMJJHHMMSS », restaure,
#   affiche les compteurs (section_templates, poi_categories, plans, properties, owners).
# Le seul avertissement attendu (COMMENT ON EXTENSION postgis / spatial_ref_sys)
# est cosmétique : l'extension pré-créée fournit déjà ces objets.
# Ensuite : sudo -u postgres dropdb casaguide_restore_AAAAMMJJHHMMSS
```

Garde-fous (OPS-8) : une base **existante** n'est remplacée qu'avec `--replace` ; la
**production** `casaguide` exige `--replace` **et** « OUI » tapé au clavier (`--yes`
ne suffit pas) ; toute autre restauration demande « OUI » (ou `--yes`).

- **Restauration en production** (sinistre) — arrêter l'API, restaurer, redémarrer :

```bash
sudo systemctl stop casaguide
sudo /opt/casaguide/ops/casaguide-restore.sh <fichier.dump> casaguide --replace   # tapez « OUI »
# Médias : tar -xzf backups/media-AAAAMMJJ-HHMMSS.tar.gz -C /opt/casaguide/backend/
sudo systemctl start casaguide
```

### 5.1 Copie hors site (OPS-8)

**Pourquoi** : incident du 03/12 (réseau public du VPS perdu ~1 h 30, redémarrage non
demandé, cause chez Infomaniak, aucune donnée touchée). Les sauvegardes étaient sur le
disque du serveur : machine perdue = base **et** sauvegardes perdues ensemble.

**Où** : espace Swiss Backup « SAUVEGARDE CASAGUIDE » (200 Go, OpenStack Swift), par
`rclone`. Remote rclone : `sb_project_SBI-AV275104`.

**Comment** : `casaguide-backup.service` a deux `ExecStart` (oneshot) — la sauvegarde
locale, puis `ops/offsite_copy.py`, qui ne tourne que si la première a réussi :

1. `rclone copy` (**jamais** `sync`) du dossier de sauvegarde vers
   `CASAGUIDE_OFFSITE_REMOTE` — seuls `casaguide-*.dump` et `media-*.tar.gz`. Une copie
   ne supprime rien à distance : un dossier local vidé laisse le distant intact.
2. **Vérification** : la sauvegarde du jour (dump + médias du même horodatage) existe à
   distance avec la même taille, et la même empreinte MD5 quand Swift la fournit (pas
   pour un objet segmenté > 5 Go). Sinon : échec.
3. Trace de la dernière copie réussie (date, nom, taille) dans
   `backend/var/ops/offsite.json`, lue par la recette.
4. **Rétention distante** `CASAGUIDE_OFFSITE_KEEP_DAYS` (60 j), seulement après une
   copie vérifiée, jamais le dernier fichier de chaque sorte, jamais un fichier au nom
   inconnu.

**Échec** (rclone absent, configuration illisible, réseau, authentification, quota,
vérification) : code de sortie 1 → unité `failed`, journal en clair **sans** la sortie
brute de rclone (seulement la classe d'erreur et son code), **e-mail** à
`CASAGUIDE_OPS_EMAIL` (mailer existant, patron watchdog). La sauvegarde locale reste
valable.

**Secret** : `/etc/casaguide/rclone.conf` (root:casaguide, 640) n'est jamais dans le
dépôt ; nos scripts le désignent par son chemin (`--config`) et ne l'ouvrent pas.

Réglages (`backend/.env`) : `CASAGUIDE_OFFSITE_REMOTE` (absent → copie sautée),
`CASAGUIDE_OFFSITE_RCLONE_CONFIG` (`/etc/casaguide/rclone.conf`),
`CASAGUIDE_OFFSITE_KEEP_DAYS` (60).

**Mise en service** (une fois, après le déploiement d'OPS-8 ; rclone installé et
configuration déposée au préalable) :

```bash
# 1. La configuration est lisible par casaguide (sans l'afficher) :
sudo -u casaguide test -r /etc/casaguide/rclone.conf && echo "configuration lisible"
# 2. Destination dans le .env de l'app (ajouter la ligne) :
#      CASAGUIDE_OFFSITE_REMOTE=sb_project_SBI-AV275104:casaguide-backups
sudo -u casaguide nano /opt/casaguide/backend/.env
# 3. Unité de sauvegarde mise à jour (deploy.sh imprime aussi ces commandes) :
sudo cp /opt/casaguide/ops/casaguide-backup.service /etc/systemd/system/
sudo systemctl daemon-reload
# 4. Passage à blanc (lit le distant, n'écrit rien) :
sudo -u casaguide /opt/casaguide/.venv/bin/python /opt/casaguide/ops/offsite_copy.py --dry-run
# 5. Premier passage réel (sauvegarde + copie), puis son journal :
sudo systemctl start casaguide-backup.service
sudo journalctl -u casaguide-backup -n 30 --no-pager
# 6. Contrôle :
sudo -u casaguide /opt/casaguide/ops/recette.sh
```

Lister / rapatrier à la main :

```bash
sudo -u casaguide /opt/casaguide/.venv/bin/python /opt/casaguide/ops/offsite_copy.py --list
sudo /opt/casaguide/ops/casaguide-restore.sh --remote-list
sudo /opt/casaguide/ops/casaguide-restore.sh --remote-fetch casaguide-AAAAMMJJ-HHMMSS.dump
#   → rapatrie dans /opt/casaguide/backups, vérifie taille + MD5, puis restaure dans une
#     base NEUVE temporaire (confirmation « OUI »).
```

### 5.2 Le serveur est perdu — repartir d'une machine neuve

**À conserver HORS du serveur, dès aujourd'hui** (gestionnaire de mots de passe
d'André) : le contenu de `/etc/casaguide/rclone.conf` (ou les identifiants Swiss
Backup permettant de le refaire), le fichier `/opt/casaguide/backend/.env` complet
(surtout `CASAGUIDE_SECRET_KEY` : sans elle, les codes de boîte à clés, wifi et URL
iCal chiffrés de la base restaurée sont **illisibles** ; `CASAGUIDE_JWT_SECRET`,
SMTP, Stripe, Anthropic, Overpass), la clé SSH du serveur, l'accès au compte GitHub
(nouvelle deploy key), l'accès au DNS de `holaguia.com`.

1. **Nouvelle machine** (Ubuntu 24.04) : § 1.1 à 1.6 (système, utilisateur
   `casaguide`, PostgreSQL + PostGIS, deploy key, clone, venv). Créer la base vide
   (§ 1.3) mais **ne pas** jouer schéma/seed/migrations.
2. **Secrets** : redéposer `/opt/casaguide/backend/.env` (casaguide, 600) depuis la
   copie conservée ; `sudo apt-get install rclone` ; redéposer
   `/etc/casaguide/rclone.conf` (`sudo install -d -m 750 -o root -g casaguide
   /etc/casaguide`, puis fichier root:casaguide 640).
3. **Lister** les sauvegardes distantes :
   `sudo /opt/casaguide/ops/casaguide-restore.sh --remote-list`.
4. **Rapatrier + restaurer en base de contrôle** (base neuve temporaire), regarder les
   compteurs : `sudo /opt/casaguide/ops/casaguide-restore.sh --remote-fetch
   casaguide-AAAAMMJJ-HHMMSS.dump`.
5. **Restaurer en production** : `sudo /opt/casaguide/ops/casaguide-restore.sh
   /opt/casaguide/backups/casaguide-AAAAMMJJ-HHMMSS.dump casaguide --replace` (« OUI »).
6. **Médias** : `sudo -u casaguide /opt/casaguide/.venv/bin/python
   /opt/casaguide/ops/offsite_copy.py --fetch media-AAAAMMJJ-HHMMSS.tar.gz` puis
   `sudo -u casaguide tar -xzf /opt/casaguide/backups/media-AAAAMMJJ-HHMMSS.tar.gz -C
   /opt/casaguide/backend/`.
7. **Service, Caddy, unités** : § 1.9 à 1.11 et suivants (sudoers, `casaguide.service`,
   Caddyfile, timers), puis `sudo -u casaguide /opt/casaguide/deploy.sh` (rejoue les
   migrations sur la base restaurée — idempotent) qui finit par la recette.
8. **DNS** : pointer `holaguia.com` (et redirections) vers la nouvelle IP ; Caddy
   obtient le certificat. Mettre à jour la supervision externe (UptimeRobot) si elle
   vise l'IP.
9. Vérifier un guide `/g/…` (secrets lisibles = bonne `CASAGUIDE_SECRET_KEY`).

---

## 6. Exploitation courante

| Besoin | Commande |
|---|---|
| État du service | `sudo systemctl status casaguide` |
| Logs applicatifs | `sudo journalctl -u casaguide -f` |
| Logs d'accès Caddy | `sudo tail -f /var/log/caddy/access.log` |
| Redémarrer l'API | `sudo systemctl restart casaguide` |
| Recharger Caddy | `sudo systemctl reload caddy` |
| Déployer | `sudo -u casaguide /opt/casaguide/deploy.sh` |
| Sauvegarde manuelle (+ copie hors site) — **aussi la sauvegarde d'avant déploiement** (depuis le 3/12) | `sudo systemctl start casaguide-backup.service` |
| Banc d'essai du juge de tri (V2-99a, lecture seule, ≤ 1 €) | `sudo -u casaguide /opt/casaguide/.venv/bin/python /opt/casaguide/ops/poi_judge_benchmark.py --cases /opt/casaguide/ops/data/poi_judge_cases.json` |
| Copie hors site à blanc | `sudo -u casaguide /opt/casaguide/.venv/bin/python /opt/casaguide/ops/offsite_copy.py --dry-run` |
| Recette (lecture seule) | `sudo -u casaguide /opt/casaguide/ops/recette.sh` |
| Bannissements fail2ban | `sudo fail2ban-client status sshd` |
| MàJ auto en attente | `sudo unattended-upgrade --dry-run` |

---

## 7. Sécurité — points clés

- PostgreSQL **jamais exposé** (socket local, peer auth, aucun mot de passe).
- ufw : seuls 22/80/443 ouverts ; fail2ban sur SSH ; unattended-upgrades.
- Secrets applicatifs (`.env`, 600, propriété `casaguide`) hors dépôt ;
  clé de chiffrement des `property_secrets` distincte, hors base.
- Deploy key GitHub en **lecture seule**.
- `casaguide` a un sudo **restreint** (restart de son service, reload Caddy).
- Guide public : `noindex`, tokens ≥ 128 bits, secrets jamais exposés (invariants).
