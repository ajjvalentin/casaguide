# Aéroports utiles au voyageur (V2-96, V2-96c, V2-96d)

**Proche ≠ utile.** Jusqu'à V2-96, le guide proposait les trois aérodromes les plus
proches en temps de route (V2-44). À La Zenia, cela donnait six terrains inutiles au
voyageur (bases militaires, aéroclubs, l'ancien aéroport fermé de San Javier) à côté
de Murcie et d'Alicante. Désormais, un aéroport n'est proposé que s'il a des **vols
réguliers**, d'après OurAirports.

## 1. Source : OurAirports

- Fichier : `https://davidmegginson.github.io/ourairports-data/airports.csv` (miroir
  officiel des données de ourairports.com).
- **Licence** : domaine public. Texte relevé sur `https://ourairports.com/data/`
  (instantané Web Archive du 14/01/2026, le site présentant un certificat TLS invalide
  le 30/11/2026) : « *All data is released to the Public Domain, and comes with no
  guarantee of accuracy or fitness for use.* » Aucune attribution n'est exigée ; on
  la donne quand même (en-tête du fichier réduit, présente page).
- Champ utilisé : `scheduled_service` — « *"yes" if the airport currently has
  scheduled airline service; "no" otherwise* » (dictionnaire de données, instantané
  du 09/10/2026). C'est une donnée **communautaire, sans garantie** : un aéroport
  peut gagner ou perdre ses lignes avant que la source ne suive.

## 1 bis. Source de la fréquentation : Wikidata (V2-96c)

Le type OurAirports ne dit pas l'importance d'un aéroport : Murcie (RMU, < 1 M de
passagers) est `large_airport` comme Alicante (ALC, ~20 M). La fréquentation vient de
**Wikidata**, **licence CC0** (aucune attribution exigée ; on la donne quand même).

- Propriété **P3872** « patronage » (*number of passengers, patrons or visitors in
  specified time period*, type quantité) des éléments portant **P238** (code IATA),
  qualificatif **P585** « point in time » à la précision **année** (9). Vérifié le
  30/11/2026 sur `wikidata.org/wiki/Special:EntityData/P3872.json`.
- **UNE requête SPARQL groupée** à `query.wikidata.org` (POST, ~50 Mo de JSON, ~40 s),
  User-Agent `Holaguia-ops/1.0`, uniquement dans `ops/airports_refresh.py`.
- Règles de lecture (`best_measure`, `attach_pax`) :
  - mesures **mensuelles** ignorées (≈ la moitié des mesures de P3872 ; Calcutta n'a
    que des mois), comme les mesures sans date (Dublin) et celles restreintes à une
    partie du trafic (P518 autre que « everything », par ex. « reste du monde ») ;
  - année **antérieure à 2015** ou **non achevée** (≥ année d'extraction) : ignorée ;
  - ordre de grandeur impossible (< 100 ou > 200 M passagers par an : des 0, 2, 4…
    saisis pour 874 aéroports, surtout de petits terrains américains) : ignoré et listé ;
  - l'année la plus récente gagne ; à année égale, le rang *preferred*, puis la plus
    grande valeur ;
  - code IATA porté par plusieurs éléments : départagé par le code OACI (P239 =
    `ident`), sinon laissé vide (5 cas le 30/11/2026 : CAL, LEA, PAS, SWA, ZHA).
- Couverture au 30/11/2026 : **955 des 1 150** `large_airport` à vols réguliers
  (83,0 %) ; 3 580 aéroports en tout.
- **Limite** : l'année retenue varie d'un aéroport à l'autre (Denpasar 2018, Murcie et
  Bordeaux 2022, Alicante 2025) ; une mesure de 2020-2021 sous-estime un aéroport face
  à un voisin mesuré en 2024. Sans effet sur les cas réels testés (écarts d'un facteur
  2 à 20).

## 2. Fichier réduit versionné

`ops/data/airports.csv` : seulement les lignes à **code IATA** (9 054 le 30/11/2026), et
les colonnes `iata,type,scheduled,name,lat,lon,country,municipality,ident,pax,pax_year`
(`pax` = passagers annuels, `pax_year` = année de la mesure, vides si inconnus ; un
ancien fichier sans ces colonnes reste lisible). La première ligne dit les sources,
leurs licences et la **date d'extraction**. Le pipeline ne lit QUE ce fichier : aucune
génération de guide n'appelle OurAirports ni Wikidata.

Rafraîchir (geste d'André, puis commit du fichier) :

```bash
python ops/airports_refresh.py --dry-run   # télécharge, affiche le différentiel, n'écrit rien
python ops/airports_refresh.py             # écrit ops/data/airports.csv
```

Garde : une source à moins de 5 000 lignes à code IATA (ou sans les colonnes
attendues) est **refusée** (code 2), le fichier existant reste intact. De même si
Wikidata ne répond pas, répond une réponse illisible (tronquée) ou moins de 2 000
aéroports dotés d'une fréquentation. `--pax-source fichier.json` rejoue une réponse
SPARQL locale.

Premier rafraîchissement réel (30/11/2026) : téléchargement OurAirports **identique**
au fichier versionné (0 ajouté, 0 retiré, 0 modifié sur les colonnes OurAirports) ;
3 580 aéroports ont reçu une fréquentation.

## 3. La règle (`backend/enrich/airports.py`, `select_airports`, PURE)

Seuls les candidats à vols réguliers, non militaires (étiquettes OSM, exclusion V2-44),
de type `large_airport`, `medium_airport` ou `small_airport` sont éligibles. Temps de
route : OSRM (une requête table par logement) vers l'**aérogare** OSM la plus proche du
centre de l'aérodrome — le centre tombe sur les pistes et OSRM s'y accroche à une voie
de service (Alicante depuis La Zenia : 74 min vers le centre, 50 vers l'aérogare).

| Règle | Choix | Réglage (défaut) |
|---|---|---|
| 1 — fenêtre (V2-96c) | grands aéroports du rayon à ≤ N min de route : le plus **fréquenté** est principal, le suivant second (fréquentation inconnue après les connues, puis temps de route) ; seul dans sa fenêtre, il peut encore avoir un second par le ratio | `CASAGUIDE_AIRPORT_MAJOR_WINDOW_MIN` (90) |
| 1 — principal (fenêtre vide) | grand aéroport le plus rapide dans le rayon ; à défaut, le moyen le plus rapide | `CASAGUIDE_AIRPORT_MAJOR_RADIUS_KM` (250) |
| 2 — second (fenêtre vide) | un autre grand aéroport si son temps ≤ ratio × celui du principal | `CASAGUIDE_AIRPORT_SECOND_RATIO` (1,3) |
| 3 — régional | le moyen/petit le plus proche, s'il n'est pas déjà retenu et à ≤ N min | `CASAGUIDE_AIRPORT_REGIONAL_MAX_MIN` (60) |
| 4 — repli | si rien de ce qui précède : le plus proche à vols réguliers dans le rayon | `CASAGUIDE_AIRPORT_FALLBACK_RADIUS_KM` (400) |
| 5 — plafond | trois aéroports au plus ; chacun porte son motif dans `completion_meta._airport` | — |

Liste courte (`shortlist`) : les 6 grands aéroports les plus proches à vol d'oiseau,
**plus** ceux à portée de la fenêtre (≤ 1,5 km à vol d'oiseau par minute de fenêtre,
soit 135 km), 10 au plus. Pourquoi : à Ontario (Californie), LAX est le 7e grand à vol
d'oiseau (92 km) mais à moins de 90 min. Recherche systématique (chaque grand aéroport et
chaque milieu de paire à < 120 km pris pour origine) : c'est le seul secteur au monde où
le 7e grand tombe à moins de 100 km.

Chaque aéroport retenu reste une **fiche OSM** (`source='osm'`, `source_ref`) : son objet
est retrouvé par code IATA dans un petit cercle autour du point OurAirports (UNE requête
Overpass par logement). **Aéroport absent d'OSM** : il est abandonné, la règle est
rejouée sans lui, et la trace le dit (`enrichment_jobs.steps.airports.not_in_osm`) —
jamais une position inventée. La fiche se pose sur l'aérogare quand OSM en connaît une
(`completion_meta._airport.position = "terminal"`).

Le **juge ne peut pas rejeter l'aéroport principal** (`judge.protected_reason`).

## 3 bis. Ordre d'affichage (V2-96d)

Le motif du choix (`completion_meta._airport.reason`) décide aussi de l'ORDRE à
l'écran : principal, second, régional, repli ; à motif égal ou absent, l'ordre d'avant
(temps de route). Constat du 30/11 : la règle avait choisi Alicante principal, mais la
section d'arrivée de La Zenia montrait Murcie (44 min) avant Alicante (52 min).

Une seule fonction, `enrich/airports.order_airports` (tri stable ; seules les places
occupées par des aéroports sont permutées, gares et gares routières ne bougent pas ;
une fiche sans motif, antérieure à V2-96, passe après celles qui en ont un). Appelée
par :

- `api/repo.guide_pois` : section d'arrivée et `/g/{token}/data` ;
- `api/guide_page._render_transport` : blocs de trajet de la section d'arrivée ;
- `api/guide_page._render_pois` : cartes de chapitre en repli (section d'arrivée masquée) ;
- `api/repo.list_pois` : espace propriétaire (lieux suggérés ; le front garde l'ordre
  de l'API).

Les requêtes exposent le motif en colonne `airport_reason`. Aucun PDF ni export ne
liste d'aéroports (l'affiche `poster.py` ne porte que le QR).

## 4. Guides existants

- **Guides propriétaires** : la revérification nocturne compare la fiche à la règle du
  jour ; un aérodrome sans vols réguliers ouvre UNE demande `criteria`, règle
  `airport_no_scheduled`, libellé « Cet aéroport n'a pas, ou presque pas, de vols
  réguliers. » (V2-96c : Sion a quelques vols saisonniers vers Majorque)
  (militaire : `airport_not_public`). Rien n'est retiré sans le propriétaire.
- **Guides voyageur** : figés (hors revérification, comme depuis V2-93).
- L'aéroport manquant n'est PAS ajouté aux guides existants par cette mission (il le
  sera au prochain enrichissement de l'aéroport).

## 5. Ce que dit la source (30/11/2026)

| IATA | Aéroport | Type | Vols réguliers |
|---|---|---|---|
| SIR | Sion | medium_airport | **non** |
| RMU | Région de Murcie | large_airport | oui |
| ALC | Alicante-Elche | large_airport | oui |
| GVA | Genève | large_airport | oui |
| MVV | Megève | small_airport | non |
| AOT | Aoste | medium_airport | non |

Sion n'est donc plus proposé (Ardon → Genève seul).

## 6. Avant / après V2-96c (rejeu réel du 30/11/2026, OSRM public, vers l'aérogare)

| Lieu | V2-96 | V2-96c | Temps de route et fréquentation |
|---|---|---|---|
| Ardon | GVA principal | GVA principal | GVA 106 min, 17,8 M (2024) — fenêtre vide |
| La Zenia | RMU principal, ALC second | **ALC principal, RMU second** | ALC 50 min, 20,0 M (2025) ; RMU 44 min, 0,84 M (2022) |
| Seminyak | DPS principal | DPS principal | DPS 10 min, 25,4 M (2018) |
| Bégadan | BOD principal | BOD principal | BOD 71 min, 5,7 M (2022) |
| Tokyo | HND principal | **HND principal, NRT second** | HND 21 min, 85,9 M (2024) ; NRT 60 min, 39,8 M (2024) ; IBR 90,4 min (hors fenêtre) |

## 7. Gare et MÉTRO à l'aéroport ; rattrapage des fiches existantes (V2-96e)

Dans la même requête Overpass que l'aérodrome (aucune requête de plus), à ≤ 800 m
d'une aérogare (ou du point de l'aérodrome s'il n'en a pas) :

- OSM dit **train** (`railway=station|halt`, ni `station=subway`, ni tram, monorail,
  métro léger, funiculaire ; `train=yes` l'emporte) → « Gare ferroviaire à l'aéroport :
  <nom> » + lien du planificateur ferroviaire du pays (`ops/data/rail_planners.json`) ;
- OSM dit **métro** (`station=subway`, `enrich/airports.is_metro_station`) → « Métro à
  l'aéroport : <nom> », **sans** planificateur ferroviaire ;
- les deux présents → les deux mentions ; fret, lignes touristiques ou préservées :
  toujours écartés. Jamais une phrase promettant une liaison vers le logement.

Fait gardé dans `completion_meta._airport.metro_station` (même convention que
`rail_station` : la clé présente à null dit « cherché, absent »).

Rejeu réel du 30/11/2026 (instance overpass.ch, une requête par aéroport) :

| IATA | Gare ferroviaire | Métro |
|---|---|---|
| HND | — | Haneda Airport Terminal 3 (羽田空港第3ターミナル), 198 m |
| NRT | Narita Airport Terminal 2·3 (空港第2ビル), 21 m | — |
| GVA | Genève-Aéroport, 250 m (+ lien CFF / SBB) | — |
| ALC | — | — |
| MAD | Aeropuerto T4, 198 m (+ lien Renfe) | Aeropuerto T4, 155 m |

À Haneda, les stations Keikyu sont étiquetées `station=subway` dans OSM : le guide dit
« Métro », ce que dit la source. Le monorail de Tokyo reste écarté.

**Rattrapage** des fiches existantes (guides propriétaires et voyageur) :
`ops/backfill_airport_stations.py` — UNE requête Overpass par guide (aucune pour un
guide déjà à jour, aucune pour un jeu de codes déjà résolu dans le passage), sans IA ;
fusionne `country`, `rail_station`, `metro_station` dans `_airport` et rien d'autre ;
job `trigger='backfill'` (hors quota) avec l'avant/après ; instance à clé seulement.
Lancer d'abord `--dry-run` ; options `--property <uuid>`, `--max-properties N`.
