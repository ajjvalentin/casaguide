# Aéroports utiles au voyageur (V2-96)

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

## 2. Fichier réduit versionné

`ops/data/airports.csv` : seulement les lignes à **code IATA** (9 054 le 30/11/2026), et
les colonnes `iata,type,scheduled,name,lat,lon,country,municipality,ident`. La première
ligne dit la source et la **date d'extraction**. Le pipeline ne lit QUE ce fichier :
aucune génération de guide n'appelle OurAirports.

Rafraîchir (geste d'André, puis commit du fichier) :

```bash
python ops/airports_refresh.py --dry-run   # télécharge, affiche le différentiel, n'écrit rien
python ops/airports_refresh.py             # écrit ops/data/airports.csv
```

Garde : une source à moins de 5 000 lignes à code IATA (ou sans les colonnes
attendues) est **refusée** (code 2), le fichier existant reste intact.

## 3. La règle (`backend/enrich/airports.py`, `select_airports`, PURE)

Seuls les candidats à vols réguliers, non militaires (étiquettes OSM, exclusion V2-44),
de type `large_airport`, `medium_airport` ou `small_airport` sont éligibles. Temps de
route : OSRM (une requête table par logement) vers l'**aérogare** OSM la plus proche du
centre de l'aérodrome — le centre tombe sur les pistes et OSRM s'y accroche à une voie
de service (Alicante depuis La Zenia : 74 min vers le centre, 50 vers l'aérogare).

| Règle | Choix | Réglage (défaut) |
|---|---|---|
| 1 — principal | grand aéroport le plus rapide dans le rayon ; à défaut, le moyen le plus rapide | `CASAGUIDE_AIRPORT_MAJOR_RADIUS_KM` (250) |
| 2 — second | un autre grand aéroport si son temps ≤ ratio × celui du principal | `CASAGUIDE_AIRPORT_SECOND_RATIO` (1,3) |
| 3 — régional | le moyen/petit le plus proche, s'il n'est pas déjà retenu et à ≤ N min | `CASAGUIDE_AIRPORT_REGIONAL_MAX_MIN` (60) |
| 4 — repli | si rien de ce qui précède : le plus proche à vols réguliers dans le rayon | `CASAGUIDE_AIRPORT_FALLBACK_RADIUS_KM` (400) |
| 5 — plafond | trois aéroports au plus ; chacun porte son motif dans `completion_meta._airport` | — |

Chaque aéroport retenu reste une **fiche OSM** (`source='osm'`, `source_ref`) : son objet
est retrouvé par code IATA dans un petit cercle autour du point OurAirports (UNE requête
Overpass par logement). **Aéroport absent d'OSM** : il est abandonné, la règle est
rejouée sans lui, et la trace le dit (`enrichment_jobs.steps.airports.not_in_osm`) —
jamais une position inventée. La fiche se pose sur l'aérogare quand OSM en connaît une
(`completion_meta._airport.position = "terminal"`).

Le **juge ne peut pas rejeter l'aéroport principal** (`judge.protected_reason`).

## 4. Guides existants

- **Guides propriétaires** : la revérification nocturne compare la fiche à la règle du
  jour ; un aérodrome sans vols réguliers ouvre UNE demande `criteria`, règle
  `airport_no_scheduled`, libellé « Cet aéroport n'a pas de vols réguliers. »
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

Sion n'est donc plus proposé (Ardon → Genève seul). À La Zenia, Murcie (44 min) est plus
proche par la route qu'Alicante (50 min) : Murcie est principal, Alicante second.
