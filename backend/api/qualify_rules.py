"""Réglages du BANC DE QUALIFICATION PAR PAYS (V2-111) — UN seul fichier.

Tout seuil du banc vit ici, sous un nom : choix des trois lieux d'essai (§ 2.2), plafond
de coût, contrôles automatiques (§ 2.4). Aucun seuil n'est écrit ailleurs ; les tests
lisent ces mêmes constantes. Changer un réglage = changer ce fichier (et le dire dans le
rapport de mission).

Les valeurs marquées « mission » sont celles de la mission V2-111 ; les autres sont des
choix de l'implémentation, justifiés en commentaire.
"""
from __future__ import annotations

# ── Choix des lieux d'essai (§ 2.2) ──────────────────────────────────────────

# Maille de la grille du pays (degrés). 0,05° ≈ 5,5 km nord-sud, 4 km est-ouest en
# Europe : la taille d'un centre-ville ou d'une station, sans fondre deux communes.
SITE_CELL_DEG = 0.05

# Racines de la taxonomie Overture (`taxonomy.hierarchy[1]`, schéma ≥ 2026-09).
LODGING_ROOTS = ("lodging",)                    # hôtels, locations, chambres, campings
OUTING_ROOTS = ("food_and_drink",)               # restaurants, bars, cafés (« sorties »)
SHOP_ROOTS = ("shopping",)                       # commerces

# (a) GRANDE VILLE : la maille la plus riche en sorties, parmi celles qui logent
# réellement des vacanciers.
CITY_MIN_LODGING = 30

# (b) STATION : la plus forte densité d'hébergements rapportée aux commerces
# (lodging / (commerces + lissage)), parmi les mailles d'au moins N hébergements. Le
# lissage évite qu'une maille sans commerce recensé l'emporte sur un vrai pôle.
RESORT_MIN_LODGING = 30
RESORT_SHOP_SMOOTHING = 10

# (c) VILLAGE : une petite zone d'hébergements (entre MIN et MAX) avec peu de
# commerces (au plus MAX_SHOPS). Parmi elles, la plus fournie en hébergements.
VILLAGE_MIN_LODGING = 5
VILLAGE_MAX_LODGING = 25
VILLAGE_MAX_SHOPS = 15

# Distance minimale entre deux lieux retenus (mission : 30 km « quand le pays le
# permet » — sinon la contrainte est levée ET dite dans le rapport).
SITE_MIN_DISTANCE_KM = 30.0

# Garde de coût du repérage (mission : au-delà, s'arrêter et proposer une autre voie).
SCAN_MAX_SECONDS = 600
SCAN_MAX_MEMORY_MB = 1024

# ── Plafond de coût et estimations (§ 2.1) ───────────────────────────────────

DEFAULT_MAX_COST_CTS = 1500          # mission
SITES_PER_COUNTRY = 3                # mission
# Estimation À BLANC : le coût et la durée les plus élevés des derniers guides voyageur
# RÉELLEMENT générés (base), à défaut ces valeurs de repli.
ESTIMATE_HISTORY_N = 20
ESTIMATE_FALLBACK_COST_CTS = 400
ESTIMATE_FALLBACK_DURATION_S = 900

# ── Contrôles automatiques (§ 2.4) ───────────────────────────────────────────

GREEN, ORANGE, RED, NOT_MEASURABLE = "vert", "orange", "rouge", "non mesurable"

# Nombre maximal de cas en défaut gardés par contrôle (la liste est BORNÉE ; le total
# est toujours dit).
MAX_DEFECTS_LISTED = 10              # mission (« dix au plus par contrôle »)

# Technique — durée et coût d'UN guide : information, orange hors bornes, jamais rouge.
GUIDE_MAX_DURATION_S = 1800
GUIDE_MAX_COST_CTS = 600

# Complétude — rubriques essentielles : une catégorie au moins par rubrique.
ESSENTIALS = {
    "pharmacie": ("pharmacy",),
    "supermarché ou épicerie": ("supermarket",),   # l'épicerie est rangée en supermarket
    "restaurant": ("restaurant",),
    "accès (aéroport ou gare)": ("airport", "train_station"),
}
# Rubriques pour lesquelles le VILLAGE est jugé avec tolérance (orange, pas rouge).
VILLAGE_TOLERANT = frozenset({"restaurant", "marchés", "activités", "adresses réputées"})

# Cohérence — distance plausible à l'ancre. Borne d'une catégorie = son plus grand
# rayon de collecte (`poi_categories.default_radius_m` / `max_radius_m`) × tolérance :
# une fiche plus loin que ce que la collecte cherche est suspecte. Aéroports à part.
DIST_TOLERANCE = 1.2
DIST_AIRPORT_MAX_M = 400_000         # repli de la règle des aéroports (V2-96 : ≤ 400 km)
DIST_FALLBACK_MAX_M = 30_000         # catégorie sans rayon connu
DIST_RED_PCT = 5.0                   # mission
DIST_ORANGE_PCT = 2.0

# Cohérence — téléphone au format du pays (indicatif seulement : aucune bibliothèque de
# validation n'est installée, cf. rapport).
PHONE_RED_PCT = 5.0                  # mission
PHONE_ORANGE_PCT = 2.0

# Cohérence — sites web qui répondent. Échantillon borné, une requête par site, délai
# court, rythme limité. « Répond » = 2xx/3xx, ou un refus d'automate (401/403/405/429 :
# le serveur est vivant) ; « en erreur » = 404/410/5xx, délai dépassé, connexion refusée.
WEB_SAMPLE_MAX = 20
WEB_TIMEOUT_S = 5.0
WEB_PACE_S = 0.5
WEB_ALIVE_REFUSALS = frozenset({401, 403, 405, 429})
WEB_RED_PCT = 15.0                   # mission
WEB_ORANGE_PCT = 5.0                 # mission

# Lisibilité — nom affiché en écriture lisible (latine).
NAMES_RED_PCT = 2.0                  # mission
NAMES_ORANGE_PCT = 0.0               # un seul nom illisible suffit à regarder

# Urgences — plausibilité d'un numéro (chiffres seulement, longueur bornée).
EMERGENCY_MIN_DIGITS = 2
EMERGENCY_MAX_DIGITS = 15
