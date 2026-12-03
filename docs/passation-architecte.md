# Holaguia — Passation de l'architecte

État au jeudi 3 décembre 2026, 14 h 30 (heure de Berne). HEAD déployé : `276deed`.

Ce document est la mémoire « en dur » du projet côté architecte. Une nouvelle session
de Claude le lit EN PREMIER, avant toute réponse. Il se met à jour à chaque fin de
session et vit à trois endroits : le dépôt (`docs/passation-architecte.md`, donc GitHub
et le serveur), le projet claude.ai « LIVE IT EASY », et le dossier de résumés d'André.

Il complète sans les remplacer : `CLAUDE.md` (doctrine de développement, lue par Claude
Code), `project_tracker.html` (suivi mission par mission), `docs/` (exploitation).

---

## 1. Le projet en dix lignes

- **Holaguia** : guides d'accueil multilingues pour locations saisonnières. Ligne
  d'activité de **Holaquetal Immo, S.L.U.** (NIF B23850613). Fondateur solo : André.
- Deux produits : le **guide de logement** (propriétaire, abonnement) et le **guide
  voyageur** (acheté à l'unité, 2,90 €, sans propriétaire derrière).
- Site : holaguia.com. Dépôt : `ajjvalentin/casaguide`, branche `main`, local
  `~/Projects/casaguide`.
- Pile : FastAPI, PostgreSQL/PostGIS, SPA en modules ES, PWA, Caddy.
- Sources de lieux : OpenStreetMap (Overpass), Overture, recherches web par l'IA.

## 2. Cahier des charges à ne jamais perdre de vue

- Deux acteurs seulement agissent sur le contenu : **le système et le propriétaire**.
  L'exploitant, jamais.
- **Le système n'écrase jamais une saisie humaine** (`pois.human_fields`).
- Chaque mise à jour est datée, rattachée à sa source, **réversible** (journal
  `content_changes`, lots annulables par `ops/revert_changes.py`, toujours d'abord en
  `--dry-run`).
- L'automatisation doit être **démontrable** : tout passe par des journaux.
- « La pertinence d'une information à jour prime sur l'économie » : une mémoire n'est
  consommée que si elle est assez récente ET écrite par le prompt du jour.
- Fiscal : tout au nom de Holaquetal Immo ; **aucune vente avant l'alta censale
  (modelo 036)** ; prévenir André avant d'ouvrir les paiements ; taux d'IVA non arrêté
  (4 % ou 21 %), **aucun taux en dur** ; connaître le pays du client (guichet unique) ;
  Verifactu à demander au gestor.
- Retrait automatique de lieux **désactivé** (`CASAGUIDE_REVIEW_AUTO_APPLY=0`) jusqu'à
  décision séparée d'André.

## 3. Rôles et méthode

- **Claude** (cette session) : architecte, relecteur, scribe. Lit le dépôt local en
  lecture, lit les pages publiques. **Aucun accès au serveur de production.**
- **Claude Code** : exécuteur. Un commit par mission, hash en première ligne du
  rapport, ne propose jamais de déploiement, ne touche à rien hors du dépôt sans accord.
- **André** : seul habilité à `git push`, SSH, `deploy.sh`, création de comptes,
  saisie de secrets.

Déroulé d'une mission :
1. Claude rédige un brief (fichier `mission_<nom>.md`) : constat mesuré, règle, tests
   attendus, cas réel à rejouer, scribe.
2. André fait `/clear` dans Claude Code et colle le brief. Si Claude Code s'arrête sur
   une question, André la colle à Claude.
3. Claude relit le rapport ET le commit (diff, migration, règle), puis accepte ou non.
4. André pousse, sauvegarde, déploie ; la **recette** s'affiche en fin de déploiement ;
   André colle cette sortie.
5. Claude conclut, note les dettes, met à jour ce document.

Séquence de déploiement :

```bash
# Mac
cd ~/Projects/casaguide && git push origin main
# Serveur
sudo systemctl start casaguide-backup.service     # sauvegarde locale + copie hors site
sudo -u casaguide /opt/casaguide/deploy.sh         # rejoue TOUTES les migrations, finit par la recette
```

Règles de travail acquises (souvent à mes dépens) :
- Expliquer l'erreur avant la solution. Dire ce qui a été vérifié, comment, et ce qui
  ne l'a pas été. Tutoiement.
- Ne rien supposer sur le code : lire le dépôt avant d'affirmer.
- Toute la marche à suivre d'une étape tient dans UN message.
- Un test sur données fabriquées ne remplace pas un essai réel : exiger le cas réel
  dans le brief.
- **Une règle qui rejette ou masque des données se valide par un comptage à blanc sur
  la base de production AVANT déploiement.**
- Mesurer avant de calibrer (densités, durées, coûts).
- Secrets : jamais dans la conversation, jamais dans Claude Code, jamais dans le dépôt.
  Claude ne lit pas `backend/.env`. Masquer les mots de passe dans les captures.

## 4. Infrastructure

- **Serveur** : VPS Lite Infomaniak (Plan-les-Ouates), hôte `ov-44b2cb`,
  179.237.85.250, Ubuntu 24.04, 2 CPU, 4 Go, 60 Go. Horloge en **UTC** (Berne et
  Madrid = UTC + 1 en hiver). Application dans `/opt/casaguide`, utilisateur `casaguide`.
- **Services** : `casaguide`, `caddy`, `postgresql`.
- **Tâches planifiées** (systemd) :
  - revérification des lieux : 02 h 15 Europe/Madrid, cadence 7 jours par logement ;
  - sauvegarde : 03 h 30, base + médias dans `/opt/casaguide/backups` (14 jours),
    **puis copie hors site** vers Swiss Backup (`rclone copy`, vérifiée par empreinte,
    60 jours, e-mail en cas d'échec) ;
  - **watchdog** : chaque minute, sonde `https://holaguia.com/health` depuis le
    serveur ; après des échecs consécutifs, redémarre le service (jamais la machine),
    envoie un e-mail, attend 10 min. Historique dans `/var/lib/casaguide/`.
- **Swiss Backup** : espace « SAUVEGARDE CASAGUIDE », 200 Go, Swift ; configuration
  dans `/etc/casaguide/rclone.conf` (secret) ; remote
  `sb_project_SBI-AV275104:casaguide-backups`.
- **Overpass** : instance payante overpass.ch (Starter, 100 000 requêtes/mois, 2 en
  parallèle), clé en en-tête, jamais de miroir public quand la clé est présente.
- **Recette** : `sudo -u casaguide /opt/casaguide/ops/recette.sh`, lecture seule,
  affichée en fin de `deploy.sh`. Bloc final « À REGARDER ».
- **Contrôle de la mémoire d'un point** (gratuit) :
  `ops/sector_memory.py LAT LON PAYS --density N`.
- **En cas de sinistre** : procédure dans `docs/deploiement.md` § 5.2. Indispensables
  hors du serveur : le mot de passe Swiss Backup et le fichier `.env` complet (sans sa
  clé secrète, les secrets chiffrés d'une base restaurée sont illisibles). À confirmer
  avec André qu'ils sont bien rangés dans son gestionnaire de mots de passe.
- Réglages utiles : `CASAGUIDE_AI_PARALLEL` (4 ; mettre 1 pour revenir en file
  indienne), `CASAGUIDE_SHISHA_ENABLED=0`, `CASAGUIDE_REVIEW_AUTO_APPLY=0`,
  `CASAGUIDE_OFFSITE_REMOTE`.

Incident du 3/12 : réseau public coupé de 7 h 31 à 9 h 05 environ, redémarrage non
demandé à 7 h 49, cause chez l'hébergeur (le défaut persistait en mode de secours).
Aucune donnée touchée. Ticket ouvert ; cause non encore communiquée.
**Ne jamais cliquer « Réinitialiser le serveur » dans le Manager : cela efface tout.**

## 5. Ce qui est en production

| Mission | Commit | Objet |
| --- | --- | --- |
| V2-91 à V2-95b | `5b1faef` … `f33185d` | Verrou par champ, journal, revérification nocturne, file « À vérifier », juge des retraits, fusion, critères |
| V2-96 | `c7a997b` | Aéroports à vols réguliers (OurAirports), chicha suspendue |
| V2-96c | `65a4fa7` | Aéroports classés par fréquentation (Wikidata), fenêtre de 90 min |
| V2-96d | `8fba867` | Ordre d'affichage des aéroports |
| V2-96b | `07cdb2a` | Guide voyageur : onglet « Arriver », liens depuis l'aéroport (migration 048) |
| V2-96e | `127d6eb` | Une fiche par acheteur (copie), métro d'aéroport, planificateurs (049) |
| V2-96f | `496c9a6` | Services sans adresse : ni pastille ni itinéraire (050) |
| V2-97 | `da69d74` | Mémoire de secteur retrouvée par le lieu, durée des étapes (051) |
| V2-97b | `348c50a` | Juge et traduction en parallèle |
| V2-97c | `a8a53ae` | Préférer une mémoire valable à une mémoire plus proche |
| OPS-8 | `b3d3929` | Sauvegardes hors site, restauration, recette |
| V2-98 | `c363cac` | Nom local, téléphones, marchés, noms peu parlants |
| V2-98b | `276deed` | Règle des téléphones corrigée |

Mécanismes à connaître :
- **Mémoire de secteur** (`area_facts`) : faits réglementaires par commune officielle ;
  faits géographiques retrouvés par la distance, rayon selon la densité :
  5 km × √(700 / N), borné entre 1 et 5 km, 10 km si N < 60 (La Zenia 4,9 km, Ardon
  5 km, Barcelone 1,2 km). Le plus proche **valable** l'emporte. Fraîcheur : 21 jours
  pour les commerces, 90 pour les lieux stables, et version du prompt.
- **Copie d'un guide voyageur** : un achat à moins de 100 m d'un guide généré de moins
  de 30 jours, même pays, crée une fiche propre à l'acheteur (0 €, 3 s).
- **Ancrage** : adresse trouvée, point placé par le client (il prime), ou quartier
  (« vers le secteur », pas d'adresse).
- **Contenu** : nom en écriture locale seulement dans un pays d'écriture non latine ;
  téléphone refusé seulement s'il est une suite de 6 chiffres ou un seul chiffre
  répété, jamais en urgence et santé ; `amenity=marketplace` écarté si son nom désigne
  un étal ou une supérette (liste `content_rules.MARKET_NAME_WORDS`).

## 6. Mesures de référence (guide voyageur, La Zenia)

| | 30/11 | 2/12 au soir |
| --- | --- | --- |
| Durée totale | 13 min 30 | 3 min 40 |
| Coût IA | plus de 3 € | 0,60 € mesurés, environ 0,35 € attendus depuis V2-97c |

Reste du temps : traduction environ 50 s, juge 40 s, descriptions 25 s, relocalisation
des estancos et marchés mémorisés environ 40 s. Densités mesurées (lieux de sortie dans
5 km) : Barcelone 11 495, Seminyak 5 177, Elche 905, La Zenia 726, Le Grau-du-Roi 225,
Ardon 200, Nendaz 153.

## 7. Identifiants de référence

- Villa Ardon `3b5443ca-0ac3-443b-82e1-6d48cb6b91e6` ; Chalet Sous les étoiles
  `10a4bc1a-6fcd-46ac-8f73-bb0fa7526571` ; Villa Ballarin
  `77294c04-57a7-4aeb-b681-994730f72b43` ; TEST-52 Murcia
  `e1761e89-da02-473d-8518-c95233e0fec2`.
- Guides voyageur d'essai à La Zenia (jetons) : `7630f52d…` (hôtel), `36e60c1f…`,
  `40bb9b31…` (copie), `8238ee3d…`, `ca40cc59…`. Tous les guides voyageur existants
  sont des essais.

## 8. Points ouverts, par priorité

### Prochaine mission : le juge
Il coûte environ 21 centimes et 40 s par guide et n'a rien rejeté sur 144 lieux
(125 sur 125 à Ardon). Sa consigne dit que le doute profite au maintien, seuil de
rejet 0,9. Dans un guide voyageur, personne ne valide après lui. Il a laissé passer
« OL International Estate Agents » et « Aguada Minimarket » classés « marché », cas
que sa consigne cite comme exemple à rejeter. **Mesurer d'abord** ce qu'il répond sur
des cas connus (outil existant : `ops/poi_judge_benchmark.py`), puis décider : seuil
propre au guide voyageur, consigne, ou mémorisation des verdicts.

### Ensuite
1. **Mémoire par lieu** : position, description, verdict, traduction (guide voisin
   sous la minute, estimation non mesurée).
2. **Horaires dans la langue du guide** (« Aug We 14:00-22:00 », `PH off`, saisons).
3. **Nouveaux lieux, lieux rejetés à rouvrir, alertes par e-mail au propriétaire.**
4. Rafraîchissement des fiches web/IA et des faits de zone ; signalement par le
   voyageur ; vente (IVA paramétrable, pays du client, facture, remboursement) ; pages
   légales ; attribution Overture ; suppression de compte ; pilote.

### Avant d'ouvrir les paiements
- Chemin Stripe réel jamais essayé de bout en bout.
- Les guides voyageur ne sont pas revérifiés la nuit : décider si c'est acceptable.
- Contraintes fiscales de la section 2.

### Jamais vu en production
- « Gare ferroviaire à l'aéroport » avec lien de planificateur, « Métro à l'aéroport »
  (il faut un guide neuf près d'un aéroport doté d'une gare, par exemple Ardon → Genève).
- `ops/backfill_airport_stations.py` jamais lancé.
- Onglet « Arriver » à 390 px de large ; écran propriétaire dans un navigateur.
- Refus « trop de requêtes » du fournisseur d'IA avec 4 appels simultanés.

### Dettes
- « Playa Flamenca » (pharmacie) reste affichée telle quelle : un nom de quartier n'est
  reconnu que s'il figure ailleurs dans le guide.
- Recette : ligne « déploiement du … » encore en UTC ; « dernier passage » à vérifier
  après la première nuit.
- Sauvegardes hors site non chiffrées, et chez le même hébergeur que le serveur.
- Sonde extérieure de disponibilité (le watchdog regarde depuis l'intérieur).
- Rayon du cache de copie (100 m) court ; temps de trajet non recalculés à la copie.
- Estancos et marchés mémorisés sans position (relocalisés à chaque guide).
- Cinq mémoires héritées pour La Zenia, conservées, sans effet depuis V2-97c.
- Durée du cache HTTP des pages de guide ; OPS-6 (registre des migrations) ; OPS-7
  (passage à blanc des doublons) ; `CLAUDE.md` de plus de 150 000 caractères.
- Défauts dans OSM à corriger à la source si André le souhaite : relation/9743932
  (marché couvert de Torrevieja nommé comme un étal), node/10923649779 (supérette
  étiquetée marché), node/5838430286 (« Coffe del mar », faux téléphone).
- Questions restées sans réponse d'André : « Coffe del mar » existe-t-il ; y a-t-il une
  pharmacie à Playa Flamenca et un tabac à Dehesa de Campoamor.
- Facture overpass.ch au nom de la société ; question fiscale du fournisseur suisse
  pour le gestor.

## 9. Erreurs de l'architecte à ne pas refaire

- Affirmer sans avoir lu : « personne n'a été prévenu » (le watchdog existait), « la
  sauvegarde manuelle part aussi hors site » (faux), hébergeur supposé à tort.
- Accepter une règle de rejet après simple lecture : la règle des téléphones a masqué
  de vrais numéros, dont la police, pendant quarante minutes.
- Écrire un brief sur une supposition : précision `manual`, « le plus proche » au lieu
  de « le plus proche valable », paliers de densité sans mesure, échec d'un lot du juge.
- Prendre une capture d'un guide ancien pour un guide neuf.
- Lire une page par un outil qui la trie ou la garde en mémoire, et conclure.
- Demander les vérifications une par une.

## 10. Pour démarrer une nouvelle session

Dire à Claude, dans le projet « LIVE IT EASY » :

> Lis d'abord `passation-architecte.md` dans le projet, puis vérifie dans le dépôt
> local que le HEAD correspond à ce qu'il annonce. Nous reprenons à la section 8,
> « Prochaine mission : le juge ».

Puis lui coller la dernière recette du serveur.
