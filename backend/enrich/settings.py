"""Configuration du pipeline d'enrichissement CasaGuide.

Tout est surchargeable par variable d'environnement — aucun secret en dur.
"""
from __future__ import annotations

import os
from pathlib import Path
from dataclasses import dataclass, field


def _parse_targets(spec: str) -> dict:
    """Parse « restaurant:10,bar:8,cafe:6 » en {code: n} (V2-56). Ignore les
    entrées mal formées (jamais de crash au démarrage sur une variable d'env)."""
    out: dict[str, int] = {}
    for part in (spec or "").split(","):
        if ":" not in part:
            continue
        code, _, num = part.partition(":")
        code = code.strip()
        try:
            if code:
                out[code] = int(num.strip())
        except ValueError:
            continue
    return out


def _preview_translate_mode(spec: str) -> str:
    """`CASAGUIDE_GUEST_PREVIEW_TRANSLATE` (V2-102a2) → `'0'` | `'1'` | `'all'`. Les
    valeurs booléennes d'avant restent comprises (« true » = 1, « false » = 0) ; toute
    autre valeur = 1 (défaut), jamais de crash au démarrage."""
    v = (spec or "").strip().lower()
    if v == "all":
        return "all"
    if v in ("0", "false", "no", "off"):
        return "0"
    return "1"


# Overpass à clé (V2-93b). Lu une fois ici : le défaut de `overpass_url` en dépend.
_OVERPASS_API_KEY = (os.getenv("CASAGUIDE_OVERPASS_API_KEY") or "").strip()
OVERPASS_KEYED_DEFAULT_URL = "https://api.overpass.ch/v1/interpreter"


@dataclass
class Settings:
    # Base de données — sans utilisateur explicite : psycopg prend l'utilisateur
    # système (comportement standard sur macOS/Homebrew où le rôle 'postgres'
    # n'existe pas par défaut).
    db_dsn: str = os.getenv("CASAGUIDE_DB", "postgresql://localhost/casaguide")

    # Géocodage — Nominatim (OSM). Politique d'usage : 1 req/s max, User-Agent requis.
    nominatim_url: str = os.getenv("NOMINATIM_URL", "https://nominatim.openstreetmap.org/search")
    # User-Agent identifiant, conforme aux politiques Nominatim/Overpass (contact
    # réel joignable). Surchargé par CASAGUIDE_UA. NB (OPS-4) : le 406 d'overpass-api.de
    # ne venait PAS de l'UA (A/B : placeholder et UA réel reçoivent tous deux des 406)
    # mais de l'en-tête `Accept` — voir overpass._post_overpass.
    user_agent: str = os.getenv(
        "CASAGUIDE_UA", "Holaguia/1.0 (+https://holaguia.com; contact@holaguia.com)")

    # POI — Overpass API (OSM). Le 406 « Not Acceptable » d'overpass-api.de venait de
    # l'en-tête `Accept: application/json` (négociation Apache), pas d'un blocage des
    # clients automatisés — corrigé dans overpass.py (Accept: */*). On garde plusieurs
    # serveurs (bascule + backoff) pour la charge/les pannes ponctuelles.
    #
    # V2-93b — INSTANCE À CLÉ (usage commercial). Les serveurs publics sont saturés et
    # leur règle d'usage renvoie l'usage commercial vers un serveur payant : avec
    # `CASAGUIDE_OVERPASS_API_KEY` (secret, `backend/.env` UNIQUEMENT), un SEUL serveur
    # est interrogé (`OVERPASS_URL`, défaut l'instance overpass.ch), clé dans l'en-tête
    # `X-API-Key` (jamais dans l'URL), miroirs publics IGNORÉS (aucun repli silencieux).
    # Sans clé : comportement historique (serveur public + miroirs). Le défaut d'URL
    # suit la clé : une clé posée sans `OVERPASS_URL` ne part JAMAIS vers un serveur
    # public.
    # `repr=False` : `repr(settings)` ne doit JAMAIS montrer la clé.
    overpass_api_key: str = field(default=_OVERPASS_API_KEY, repr=False)
    overpass_url: str = os.getenv("OVERPASS_URL") or (
        OVERPASS_KEYED_DEFAULT_URL if _OVERPASS_API_KEY
        else "https://overpass.kumi.systems/api/interpreter")
    overpass_mirrors: tuple = (
        "https://overpass.private.coffee/api/interpreter",
        "https://z.overpass-api.de/api/interpreter",
        "https://overpass-api.de/api/interpreter",
    )
    overpass_timeout_s: int = 15
    # Rayon aéroport (100 km) : requête lourde → timeout dédié plus long (M-18).
    overpass_timeout_far_s: int = int(os.getenv("CASAGUIDE_OVERPASS_TIMEOUT_FAR", "60"))
    overpass_far_bucket_m: int = 50000  # au-delà : requête « lointaine » (timeout long)
    # Backoff sur 406/429/503… (OPS-4) : nb de passes sur la liste URL principale +
    # miroirs, et délai croissant entre passes (× n° de passe). Un 406 transitoire
    # d'overpass-api.de sous charge est ainsi rattrapé sans faire échouer le palier.
    overpass_max_attempts: int = int(os.getenv("CASAGUIDE_OVERPASS_ATTEMPTS", "2"))
    overpass_backoff_s: float = float(os.getenv("CASAGUIDE_OVERPASS_BACKOFF", "2.0"))
    # `Retry-After` (429/503) respecté avant la tentative suivante, PLAFONNÉ (V2-93b).
    overpass_retry_after_max_s: float = float(
        os.getenv("CASAGUIDE_OVERPASS_RETRY_AFTER_MAX", "120"))
    politeness_delay_s: float = float(os.getenv("CASAGUIDE_DELAY", "1.0"))
    # Nominatim (V2-79b) : FILE D'ATTENTE partagée par le processus — au plus une requête
    # par intervalle (politique d'usage OSM : 1 req/s ; un peu de marge), et sur 429/503
    # attente + reprise (Retry-After respecté, sinon backoff exponentiel plafonné) au lieu
    # de faire échouer le job. Au-delà des essais : `GeocodeRateLimited` (un GeocodeError,
    # que tous les appelants du pipeline savent absorber).
    nominatim_min_interval_s: float = float(os.getenv("CASAGUIDE_NOMINATIM_INTERVAL", "1.1"))
    nominatim_max_attempts: int = int(os.getenv("CASAGUIDE_NOMINATIM_ATTEMPTS", "5"))
    nominatim_backoff_s: float = float(os.getenv("CASAGUIDE_NOMINATIM_BACKOFF", "5.0"))
    nominatim_backoff_max_s: float = float(os.getenv("CASAGUIDE_NOMINATIM_BACKOFF_MAX", "60"))
    # V2-116 — SECOND RECOURS de géocodage (`enrich/geocode_fallback.py`) : pays où un
    # géocodeur national est interrogé quand le chemin actuel ne place PAS une adresse
    # trouvée sur le web (« ES » = CartoCiudad). Vide (défaut) = aucun second recours,
    # comportement d'avant à l'identique. Délai court, au plus une requête par intervalle,
    # trois échecs de suite dans un guide = service hors jeu pour ce guide.
    geocode_fallback_countries: frozenset = field(default_factory=lambda: frozenset(
        c.strip().upper() for c in os.getenv("CASAGUIDE_GEOCODE_FALLBACK", "").split(",")
        if c.strip()))
    geocode_fallback_timeout_s: float = float(
        os.getenv("CASAGUIDE_GEOCODE_FALLBACK_TIMEOUT", "5"))
    geocode_fallback_min_interval_s: float = float(
        os.getenv("CASAGUIDE_GEOCODE_FALLBACK_INTERVAL", "1.0"))
    geocode_fallback_max_errors: int = int(
        os.getenv("CASAGUIDE_GEOCODE_FALLBACK_MAX_ERRORS", "3"))
    cartociudad_url: str = os.getenv(
        "CASAGUIDE_CARTOCIUDAD_URL", "https://www.cartociudad.es/geocoder/api/geocoder")
    max_pois_per_category: int = int(os.getenv("CASAGUIDE_MAX_POIS", "8"))
    # Collecte adaptée à la ruralité (V2-44) : minimum de lieux garanti par
    # catégorie. Si le rayon de PRÉFÉRENCE (default_radius_m) n'en trouve pas
    # autant, on complète avec les plus proches jusqu'au rayon MAXIMAL
    # (max_radius_m). En zone dense, la préférence est déjà pleine → aucune escalade.
    min_results_per_category: int = int(os.getenv("CASAGUIDE_MIN_RESULTS", "3"))

    # Distances — OSRM (profils séparés voiture / piéton)
    osrm_drive_url: str = os.getenv("OSRM_DRIVE_URL", "https://router.project-osrm.org")
    osrm_walk_url: str = os.getenv("OSRM_WALK_URL", "https://routing.openstreetmap.de/routed-foot")
    # V2-112b — distance de RABATTEMENT au-delà de laquelle une destination (ou
    # l'origine) est injoignable par le réseau : OSRM se rabat sans le dire sur le point
    # de route le plus proche de son graphe (Zahora → aéroport de Tanger : rabattu de
    # 41 km sur la côte espagnole, 49 min « jusqu'à Tanger »). Mètres ; 0 = contrôle
    # éteint (comportement d'avant V2-112b).
    osrm_max_snap_m: float = float(os.getenv("CASAGUIDE_OSRM_MAX_SNAP_M", "1000"))

    # IA — API Claude
    anthropic_model: str = os.getenv("CASAGUIDE_MODEL", "claude-sonnet-4-6")
    anthropic_max_tokens: int = 2000
    # Descriptions (V2-37 1bis) : plafond de SORTIE relevé — l'éditorial peut compter
    # ~40 POI (5 catégories × max 8), chacun jusqu'à 25 mots ⇒ ~7 000 caractères ≈
    # ~2 400 tokens de sortie, au-dessus du défaut 2000 (troncature possible).
    describe_max_tokens: int = int(os.getenv("CASAGUIDE_DESCRIBE_MAX_TOKENS", "6000"))
    # Traduction du guide (M-09, §9) : modèle dédié, moins cher que Sonnet —
    # la qualité de Haiku est largement suffisante en traduction FR→EN/ES.
    translate_model: str = os.getenv("CASAGUIDE_TRANSLATE_MODEL",
                                     "claude-haiku-4-5-20251001")
    translate_max_tokens: int = 4000
    # Traduction par LOTS bornés (V2-70) : un guide dense (115 POI + noms japonais)
    # dépassait `translate_max_tokens` en un seul appel → réponse tronquée
    # (JSONDecodeError). On découpe en lots d'au plus N segments — un lot casse sans
    # emporter les autres (comme le juge, lots de 15).
    translate_batch_size: int = int(os.getenv("CASAGUIDE_TRANSLATE_BATCH", "20"))
    # Langues cibles MVP du guide voyageur (la langue source vient de
    # properties.default_lang et n'est jamais dans cette liste). DE/NL en V2.
    translate_langs: tuple = tuple(
        l.strip() for l in os.getenv("CASAGUIDE_TRANSLATE_LANGS", "en,es").split(",")
        if l.strip())
    # Tarifs $/MTok (input, output) pour la comptabilité api_costs — à tenir à jour
    model_prices_usd: dict = field(default_factory=lambda: {
        "claude-sonnet-4-6": (3.0, 15.0),
        "claude-haiku-4-5-20251001": (1.0, 5.0),
    })
    usd_to_eur: float = float(os.getenv("CASAGUIDE_USD_EUR", "0.86"))

    # Livraison de repas par zone (V2-07 volet 1) : cadence de rafraîchissement
    # PROPRE (les plateformes évoluent lentement) + plafond de recherches web par
    # appel (coût maîtrisé). Mutualisé par (pays, commune) via area_facts.
    # ── FRAÎCHEUR DE LA MÉMOIRE DE SECTEUR (V2-78) ─────────────────────────────
    # « La pertinence d'une information à jour prime sur l'économie : une donnée périmée
    # est un guide qui trompe » (André, 18/09). Le délai suit donc la NATURE de
    # l'information, jamais le coût de la passe :
    #   · 21 j — ce qui BOUGE : commerces, réputés, services (un commerce ferme, un
    #     loueur change de numéro, un bar à chicha ouvre ou disparaît) ;
    #   · 90 j — ce qui NE bouge pas : activités du secteur, sites et coordonnées.
    # Tous configurables ; la décision elle-même vit dans `enrich/sector.py`.
    food_delivery_max_age_days: int = int(
        os.getenv("CASAGUIDE_FOOD_DELIVERY_MAX_AGE_DAYS", "21"))
    food_delivery_max_searches: int = int(
        os.getenv("CASAGUIDE_FOOD_DELIVERY_MAX_SEARCHES", "5"))

    # Complétion des fiches de service (V2-07 volet 2) : téléphone/site/horaires par
    # Claude + recherche web, avec preuve. Coût MAÎTRISÉ — un appel PAR
    # catégorie/commune (les N fiches incomplètes en un lot), plafond de recherches
    # web par appel, et re-vérification d'une fiche au plus tous les N jours
    # (marqueur `_checked_on` → jamais de re-appel en boucle sur un champ introuvable).
    service_complete_max_age_days: int = int(
        os.getenv("CASAGUIDE_SERVICE_COMPLETE_MAX_AGE_DAYS", "90"))
    service_complete_max_searches: int = int(
        os.getenv("CASAGUIDE_SERVICE_COMPLETE_MAX_SEARCHES", "6"))
    # Baby-sitting (V2-07 volet 2) : POI créés par Claude+web (validation
    # propriétaire), cadence de re-recherche PROPRE (par logement — le vide est un
    # résultat valide qu'on mémorise via api_costs pour ne pas re-appeler).
    babysitter_max_age_days: int = int(
        os.getenv("CASAGUIDE_BABYSITTER_MAX_AGE_DAYS", "21"))
    babysitter_max_searches: int = int(
        os.getenv("CASAGUIDE_BABYSITTER_MAX_SEARCHES", "5"))
    # Plafond de plateformes/agences de baby-sitting RETENUES (V2-44) : la règle
    # V2-07 « local d'abord » avait glissé (6 plateformes nationales au benchmark).
    # On garde les 3 premières (le prompt les ordonne du plus local au plus national).
    babysitter_max_results: int = int(
        os.getenv("CASAGUIDE_BABYSITTER_MAX_RESULTS", "3"))
    # Location par découverte web (V2-44 volet 2) : loueurs (vélos d'abord, puis
    # bateaux/ski/voitures) INTROUVABLES par les tags OSM (cas Kassteele Tweewielers,
    # absent d'OSM) mais trouvés par une recherche web avec preuve — même famille que
    # le baby-sitting, mais GÉOCODÉS par adresse (position réelle, distances OSRM) et
    # FUSIONNÉS avec l'OSM (V2-40). Cadence propre par logement, plafond de recherches,
    # plafond de loueurs retenus (les plus proches).
    rental_web_max_age_days: int = int(
        os.getenv("CASAGUIDE_RENTAL_WEB_MAX_AGE_DAYS", "21"))
    rental_web_max_searches: int = int(
        os.getenv("CASAGUIDE_RENTAL_WEB_MAX_SEARCHES", "5"))
    rental_web_max_results: int = int(
        os.getenv("CASAGUIDE_RENTAL_WEB_MAX_RESULTS", "3"))
    # Règles de service (V2-50) : catégories dont un POI sans téléphone NI site NI
    # sous-type identifiable est du bruit (on tente le web AVANT de retirer). Le commerce
    # de passage et l'infrastructure sont HORS liste (leur position EST leur contact).
    # Ces catégories sont MOISSONNÉES par Overpass (babysitter/food_delivery sont créés
    # ailleurs avec leur propre contact). Configurable.
    service_rule_categories: tuple = tuple(
        c.strip() for c in os.getenv(
            "CASAGUIDE_SERVICE_RULE_CATEGORIES", "rental,taxi,laundry").split(",")
        if c.strip())
    # Marchés hebdomadaires (V2-07 volet 3) : découverte MUTUALISÉE par (pays,
    # commune), cache area_facts (fenêtre comme le volet 1) + plafond de recherches.
    market_max_age_days: int = int(
        os.getenv("CASAGUIDE_MARKET_MAX_AGE_DAYS", "21"))
    market_max_searches: int = int(
        os.getenv("CASAGUIDE_MARKET_MAX_SEARCHES", "6"))
    # Plafond de SORTIE relevé pour les marchés (V2-07 volet 3bis) : une commune
    # riche = réponse JSON longue ; 2000 (défaut) la tronquait (stop_reason=max_tokens).
    market_max_tokens: int = int(os.getenv("CASAGUIDE_MARKET_MAX_TOKENS", "8000"))
    # Retry BORNÉ des appels web_search sur JSON invalide (réponse RÉGÉNÉRÉE, pas
    # re-parsée) — motif commun, hérité par tous les volets. 2 = un seul retry.
    web_search_max_attempts: int = int(
        os.getenv("CASAGUIDE_WEB_SEARCH_ATTEMPTS", "2"))
    # V2-112 — une réponse TRONQUÉE (`stop_reason=max_tokens`) n'est jamais rejouée à
    # l'identique : l'essai suivant part avec un plafond de sortie DOUBLÉ, borné ici.
    # Motif commun `_json_retry` (toutes les collectes, avec ou sans recherche web).
    json_retry_max_tokens: int = int(
        os.getenv("CASAGUIDE_JSON_RETRY_MAX_TOKENS", "16000"))

    # Fusion de sources — Overture Maps (V2-52 volet 1). Décision de sources
    # (benchmark 2026-09-09) : OSM le factuel, Overture le commercial. Le fetch
    # DuckDB/S3 est un flux réseau sortant supplémentaire → gardé par un flag
    # d'activation (dark-launch ; André l'allume sur le serveur via `.env`). Défaut
    # DÉSACTIVÉ : aucun réseau Overture tant que le flag n'est pas posé (les tests
    # d'intégration ne l'activent qu'avec un fetcher injecté).
    overture_enabled: bool = os.getenv("CASAGUIDE_OVERTURE", "0").strip().lower() in (
        "1", "true", "yes", "on")
    # Release Overture (AAAA-MM-JJ.N). Vide → détection auto de la dernière sur S3.
    overture_release: str | None = os.getenv("CASAGUIDE_OVERTURE_RELEASE") or None
    # Rayon d'extraction bbox (garde-fou volume/disque) — plafonne le max des rayons
    # des catégories en périmètre.
    overture_bbox_max_radius_m: int = int(
        os.getenv("CASAGUIDE_OVERTURE_BBOX_MAX_M", "25000"))
    # V2-84 — CACHE PAR ZONE : un extrait parquet local par zone active, lu en
    # millisecondes au lieu de 15-92 s de lecture S3 (étude V2-83). Zones déclarées dans un
    # fichier de CONFIGURATION (`ops/overture_zones.json`, surchargeable), jamais en dur ;
    # cache reconstruit par `ops/overture_cache.py`. Hors zone couverte → lecture S3.
    overture_cache_dir: str = os.getenv(
        "CASAGUIDE_OVERTURE_CACHE_DIR",
        str(Path(__file__).resolve().parents[1] / "var" / "overture"))
    overture_zones_file: str = os.getenv(
        "CASAGUIDE_OVERTURE_ZONES",
        str(Path(__file__).resolve().parents[2] / "ops" / "overture_zones.json"))
    overture_cache_max_age_days: int = int(
        os.getenv("CASAGUIDE_OVERTURE_CACHE_MAX_AGE_DAYS", "60"))
    # ── Revérification planifiée des lieux (V2-93, ops/refresh_pois.py) ──
    # Âge maximal d'un contrôle : un logement est « dû » dès qu'une de ses fiches
    # revérifiables n'a pas été contrôlée depuis ce délai (le timer tourne chaque nuit,
    # la charge s'étale d'elle-même).
    refresh_max_age_days: int = int(os.getenv("CASAGUIDE_REFRESH_MAX_AGE_DAYS", "7"))
    # Taille des paquets d'identifiants par requête Overpass. Une requête par id est
    # quasi gratuite côté serveur (accès indexé, pas de recherche spatiale) : la borne
    # tient à la TAILLE de la réponse et au coût d'un paquet perdu (un échec réseau fait
    # rejouer tout le logement la nuit suivante). 100 = un logement typique (~125 fiches
    # retenues) en 2 requêtes, réponse de quelques dizaines de Ko.
    refresh_batch_size: int = int(os.getenv("CASAGUIDE_REFRESH_BATCH_SIZE", "100"))
    refresh_overpass_timeout_s: int = int(
        os.getenv("CASAGUIDE_REFRESH_OVERPASS_TIMEOUT", "25"))
    # Nouvelles tentatives PROPRES à la revérification (V2-93b) : la nuit, personne
    # n'attend — on insiste longtemps et poliment, au lieu des réglages courts de la
    # moisson interactive (`overpass_max_attempts` / `overpass_backoff_s`). Attente
    # doublée à chaque échec (30, 60, 120 s), `Retry-After` prioritaire s'il est fourni ;
    # pause entre deux logements.
    refresh_overpass_attempts: int = int(os.getenv("CASAGUIDE_REFRESH_OVERPASS_ATTEMPTS", "4"))
    refresh_overpass_backoff_s: float = float(
        os.getenv("CASAGUIDE_REFRESH_OVERPASS_BACKOFF", "30"))
    refresh_property_pause_s: float = float(
        os.getenv("CASAGUIDE_REFRESH_PROPERTY_PAUSE", "5"))
    # Retard maximal admis des données d'un miroir Overpass (`osm3s.timestamp_osm_base`)
    # pour la revérification : au-delà, la réponse est refusée (miroir suivant). Un
    # miroir à jour a quelques minutes de retard.
    refresh_max_source_lag_hours: float = float(
        os.getenv("CASAGUIDE_REFRESH_MAX_SOURCE_LAG_HOURS", "48"))
    # ── Lieux disparus ou requalifiés (V2-94, enrich/rematch.py + enrich/reviews.py) ──
    # Recherche d'un remplaçant autour de la fiche : rayon normal, et rayon LARGE pour
    # les objets étendus (le nœud d'un aéroport peut être à 1 km de son ancien contour).
    rematch_radius_m: int = int(os.getenv("CASAGUIDE_REMATCH_RADIUS_M", "300"))
    rematch_radius_large_m: int = int(os.getenv("CASAGUIDE_REMATCH_RADIUS_LARGE_M", "2000"))
    rematch_large_categories: tuple = tuple(
        c.strip() for c in os.getenv(
            "CASAGUIDE_REMATCH_LARGE_CATEGORIES",
            "airport,train_station,hospital,mall,beach").split(",") if c.strip())
    # Rattachement si et seulement si EXACTEMENT un candidat atteint ce score de nom.
    rematch_min_similarity: float = float(
        os.getenv("CASAGUIDE_REMATCH_MIN_SIMILARITY", "0.85"))
    # File de validation : un constat (disparu, fermé, requalifié) n'ouvre une demande
    # qu'après avoir duré ce nombre de jours (deux contrôles hebdomadaires).
    review_min_days: int = int(os.getenv("CASAGUIDE_REVIEW_MIN_DAYS", "7"))
    # Plafond d'appels au juge PAR PASSAGE (au-delà : demandes jugées une nuit suivante).
    review_max_ai_calls: int = int(os.getenv("CASAGUIDE_REVIEW_MAX_AI_CALLS", "20"))
    # Recherches web par appel du juge (coût maîtrisé).
    review_max_searches: int = int(os.getenv("CASAGUIDE_REVIEW_MAX_SEARCHES", "4"))
    review_max_tokens: int = int(os.getenv("CASAGUIDE_REVIEW_MAX_TOKENS", "2000"))
    # Seuil de confiance d'un verdict `remove` pour un retrait automatique.
    review_remove_threshold: float = float(
        os.getenv("CASAGUIDE_REVIEW_REMOVE_THRESHOLD", "0.90"))
    # V2-95 : verdict `keep` à confiance ≥ ce seuil ⇒ demande close par le juge
    # (`dismissed`, `resolved_by='judge'`), sans solliciter le propriétaire — quel que
    # soit AUTO_APPLY (rien n'est retiré), sauf garde liée à un remplaçant.
    review_keep_threshold: float = float(
        os.getenv("CASAGUIDE_REVIEW_KEEP_THRESHOLD", "0.90"))
    # Retrait automatique DÉSACTIVÉ par défaut : le verdict est enregistré
    # (`evidence.would_auto_apply`), rien n'est retiré tant que le propriétaire n'a pas
    # d'écran pour voir et annuler un retrait.
    review_auto_apply: bool = os.getenv("CASAGUIDE_REVIEW_AUTO_APPLY", "0").strip().lower() in (
        "1", "true", "yes", "on")
    # Contrainte MÉMOIRE (VPS 3,8 Go de RAM) : DuckDB plafonné, débordement EN FLUX sur
    # disque (`temp_directory`), parallélisme borné, ordre d'insertion non préservé (permet
    # au COPY de streamer au lieu de tout tamponner). Jamais de chargement intégral en RAM.
    duckdb_memory_limit: str = os.getenv("CASAGUIDE_DUCKDB_MEMORY_LIMIT", "1GB")
    duckdb_threads: int = int(os.getenv("CASAGUIDE_DUCKDB_THREADS", "2"))

    # Juge IA du flux POI (V2-45 → V2-54) : dans l'offre « Guide Voyageur », chaque POI
    # moissonné est jugé et un rejet à confiance ≥ seuil est écarté d'office (statut
    # 'rejected', motif tracé) ; le reste est approuvé (pas de triage humain sur cette
    # offre). Seuil validé sur trois corpus (décision André 11/09). Jamais en dur.
    judge_reject_threshold: float = float(
        os.getenv("CASAGUIDE_JUDGE_REJECT_THRESHOLD", "0.90"))
    judge_batch_size: int = int(os.getenv("CASAGUIDE_JUDGE_BATCH_SIZE", "15"))
    judge_max_tokens: int = int(os.getenv("CASAGUIDE_JUDGE_MAX_TOKENS", "4000"))

    # V2-97b — appels IA INDÉPENDANTS (lots du juge, lots de traduction) envoyés en
    # parallèle, au plus `ai_parallel` à la fois (1 = séquentiel, chemin d'avant V2-97b).
    # Les fils ne font que l'appel ; les écritures restent dans le fil principal.
    ai_parallel: int = int(os.getenv("CASAGUIDE_AI_PARALLEL", "4"))
    # 429/529 : en PLUS des 2 essais du SDK Anthropic, attente (Retry-After, sinon
    # backoff exponentiel plafonné) et nouveaux essais bornés (`enrich/parallel.py`).
    ai_rate_limit_retries: int = int(os.getenv("CASAGUIDE_AI_RATE_LIMIT_RETRIES", "3"))
    ai_rate_limit_backoff_s: float = float(
        os.getenv("CASAGUIDE_AI_RATE_LIMIT_BACKOFF", "5"))
    ai_rate_limit_max_wait_s: float = float(
        os.getenv("CASAGUIDE_AI_RATE_LIMIT_MAX_WAIT", "60"))
    # V2-100 — collectes web ANTICIPÉES (`enrich/web_ahead.py`) : dès que la mémoire de
    # secteur et le libellé du lieu existent, les appels des collectes qui doivent appeler
    # partent en arrière-plan, au plus `web_parallel` à la fois ; chaque étape consomme
    # son résultat À SA PLACE. 1 = aucun fil, aucun appel anticipé (chemin d'avant V2-100).
    web_parallel: int = int(os.getenv("CASAGUIDE_WEB_PARALLEL", "4"))
    # Ordre de mise en file : du plus long au plus court (mesure de production du 3/12,
    # guide 9088c77b, Torre de la Horadada). Une collecte absente passe en dernier.
    web_ahead_order: tuple = ("reputed_sorties", "markets", "local_commerces",
                              "activities", "estancos", "shisha_bars", "tobacco_shops",
                              "rental_web", "babysitter", "food_delivery", "area_facts")
    # V2-102a3 — collectes soumises EN TÊTE de file quand un aperçu du guide voyageur est
    # attendu (aperçu allumé + faits de secteur dans l'aperçu, hors démo) : l'appel des
    # faits réglementaires (~7 s) partait en dernier et l'aperçu l'attendait ~30-40 s.
    # Le reste de la file garde l'ordre de `web_ahead_order`. Vide = ordre de 243ad62.
    web_ahead_first: tuple = tuple(
        c.strip() for c in os.getenv("CASAGUIDE_WEB_AHEAD_FIRST", "area_facts").split(",")
        if c.strip())
    # V2-104 — PAYS REFUSÉ PAR LA RECHERCHE WEB (`enrich/web_location.py`). Le fournisseur
    # refuse certains codes pays dans `user_location.country` (Irlande, 6/12 : « Country
    # code IE is not supported ») sans en publier la liste. Un refus est MÉMORISÉ dans ce
    # fichier (partagé par tous les processus du serveur : application, scripts ops/,
    # sondage `ops/probe_web_search_countries.py`) pendant `…_REFUSAL_DAYS` jours : les
    # appels suivants partent sans le champ, puis un jour on retente avec.
    web_search_countries_file: str = os.getenv(
        "CASAGUIDE_WEB_SEARCH_COUNTRIES_FILE",
        str(Path(__file__).resolve().parents[1] / "var" / "web_search_countries.json"))
    web_search_country_refusal_days: int = int(
        os.getenv("CASAGUIDE_WEB_SEARCH_COUNTRY_REFUSAL_DAYS", "30"))
    # Sans le pays, la commune reste dans `user_location` (champ facultatif, accepté seul
    # d'après le schéma de l'outil). 0 = retirer `user_location` en entier — à poser si le
    # sondage (`--run`, appel de contrôle « commune seule ») la voit refusée.
    web_search_keep_city_without_country: bool = os.getenv(
        "CASAGUIDE_WEB_SEARCH_KEEP_CITY", "1").strip().lower() in ("1", "true", "yes", "on")
    # V2-104b — un territoire refusé (RE, PR, GG…) dont le pays de rattachement est connu
    # ACCEPTÉ part avec ce pays dans `user_location.country` au lieu de rien
    # (`web_location.PARENT_COUNTRY`). 0 = comportement de V2-104 (sans pays).
    web_search_parent_country: bool = os.getenv(
        "CASAGUIDE_WEB_SEARCH_PARENT_COUNTRY", "1").strip().lower() in (
            "1", "true", "yes", "on")
    # V2-101 — occuper l'attente des adresses réputées : tant que leur appel anticipé n'est
    # pas consommé, la boucle de moisson traite d'abord les catégories qui ne partagent
    # AUCUN élément avec les « sorties » (première génération seulement). 0 = ordre de
    # `wanted`, strictement le chemin d'avant V2-101.
    harvest_reorder: bool = os.getenv("CASAGUIDE_HARVEST_REORDER", "1").strip().lower() in (
        "1", "true", "yes", "on")

    # V2-102a — LIVRAISON EN DEUX TEMPS du guide voyageur. Pendant l'attente des adresses
    # réputées (réordre V2-101 appliqué), le fil principal décrit, juge, traduit et publie
    # un APERÇU (`properties.guest_stage='preview'`), puis le guide COMPLET à la fin du
    # job. Éteint par défaut : à 0, chemin d'avant la mission à l'identique.
    guest_preview: bool = os.getenv("CASAGUIDE_GUEST_PREVIEW", "0").strip().lower() in (
        "1", "true", "yes", "on")
    # Catégories admises dans l'aperçu. Vide (défaut) = toutes les catégories AVANCÉES par
    # `harvest_order`. Une liste explicite est intersectée avec les catégories avancées
    # (une catégorie retenue en seconde passe n'entre JAMAIS dans l'aperçu).
    guest_preview_categories: tuple = tuple(
        c.strip() for c in os.getenv("CASAGUIDE_GUEST_PREVIEW_CATEGORIES", "").split(",")
        if c.strip())
    # Catégories toujours écartées de l'aperçu (défaut : les marchés, complétés en 4e).
    guest_preview_exclude: tuple = tuple(
        c.strip() for c in os.getenv("CASAGUIDE_GUEST_PREVIEW_EXCLUDE", "market").split(",")
        if c.strip())
    # 1 (défaut) : écarter aussi toute catégorie qu'une collecte encore à venir doit
    # compléter (4d baby-sitting, 4e marchés, 4g commerces de village, 4h estancos et
    # boutiques de tabac). 0 : elles entrent dans l'aperçu et restent « en préparation ».
    guest_preview_exclude_later: bool = os.getenv(
        "CASAGUIDE_GUEST_PREVIEW_EXCLUDE_LATER", "1").strip().lower() in (
        "1", "true", "yes", "on")
    # Traduction des fiches de l'aperçu avant de le publier (reportée à la fin si l'appel
    # réputé est déjà fini à ce moment-là). V2-102a2 : `0` = aucune ; `1` (défaut) = la
    # seule langue du CLIENT (commande), les autres à la fin ; `all` = toutes les langues
    # (comportement V2-102a). Langue du client inconnue (ligne de commande) → `all`.
    guest_preview_translate: str = _preview_translate_mode(
        os.getenv("CASAGUIDE_GUEST_PREVIEW_TRANSLATE", "1"))
    # V2-102a2 — catégories qui passent APRÈS l'aperçu (avec les catégories qui leur sont
    # liées par un lieu partagé) : ses recherches web (~20 s chacune) ne retardent plus
    # l'aperçu. Défaut : toutes les catégories à règle de service. Liste vide (variable
    # posée à vide) = ordre V2-102a.
    guest_preview_after: tuple = tuple(
        c.strip() for c in (os.getenv("CASAGUIDE_GUEST_PREVIEW_AFTER")
                            if os.getenv("CASAGUIDE_GUEST_PREVIEW_AFTER") is not None
                            else os.getenv("CASAGUIDE_SERVICE_RULE_CATEGORIES",
                                           "rental,taxi,laundry")).split(",")
        if c.strip())
    # Consommer les faits réglementaires (4a : urgences, tri, bruit) AVANT l'aperçu, pour
    # qu'il les affiche. 0 : 4a reste à sa place et l'aperçu sort sans eux.
    guest_preview_area_facts: bool = os.getenv(
        "CASAGUIDE_GUEST_PREVIEW_AREA_FACTS", "1").strip().lower() in (
        "1", "true", "yes", "on")
    # V2-102a3 — dans la passe de l'aperçu, les faits réglementaires sont consommés APRÈS
    # les descriptions et le juge (qui ne les lisent pas), avant traduction et publication :
    # l'appel anticipé tourne pendant ce temps. 0 = ordre de 243ad62 (faits d'abord).
    guest_preview_facts_last: bool = os.getenv(
        "CASAGUIDE_GUEST_PREVIEW_FACTS_LAST", "1").strip().lower() in (
        "1", "true", "yes", "on")

    # Offre « Guide Voyageur » (V2-54) — anti-abus & cache. Une même adresse (point
    # géocodé à moins de `guest_cache_radius_m`) demandée à nouveau dans la fenêtre
    # `guest_cache_max_age_days` resert le guide existant (marge pure). Limites de
    # génération par e-mail et par IP sur 24 h (0 = illimité).
    guest_cache_radius_m: int = int(os.getenv("CASAGUIDE_GUEST_CACHE_RADIUS_M", "100"))
    guest_cache_max_age_days: int = int(
        os.getenv("CASAGUIDE_GUEST_CACHE_MAX_AGE_DAYS", "30"))
    guest_max_per_email_per_day: int = int(
        os.getenv("CASAGUIDE_GUEST_MAX_PER_EMAIL_PER_DAY", "5"))
    guest_max_per_ip_per_day: int = int(
        os.getenv("CASAGUIDE_GUEST_MAX_PER_IP_PER_DAY", "10"))

    # V2-107 — UN GUIDE INCOMPLET N'EST JAMAIS LIVRÉ COMME COMPLET (décision d'André,
    # 6/12). Pannes qui RETIENNENT un guide voyageur : `web` (collecte web en échec au
    # sens de `web_location.job_failures`) et `translate` (langues manquantes après la
    # reprise). Défaut : toutes. Variable posée À VIDE = chemin d'avant (le guide est
    # publié `complete` par le juge et livré quoi qu'il manque). Phase de test : tout
    # est réglable sans redéploiement de code.
    guest_hold_on: tuple = tuple(
        k.strip() for k in os.getenv("CASAGUIDE_GUEST_HOLD_ON", "web,translate").split(",")
        if k.strip())
    # Relances automatiques d'une commande retenue (chien de garde) : 1re après
    # `retry_delay_s`, puis délai × `retry_factor` à chaque essai, `retry_max` au plus.
    guest_hold_retry_delay_s: int = int(
        os.getenv("CASAGUIDE_GUEST_HOLD_RETRY_DELAY_S", "600"))
    guest_hold_retry_factor: float = float(
        os.getenv("CASAGUIDE_GUEST_HOLD_RETRY_FACTOR", "2"))
    guest_hold_retry_max: int = int(os.getenv("CASAGUIDE_GUEST_HOLD_RETRY_MAX", "6"))
    # Bail d'une relance en cours : passé ce délai sans conclusion (processus mort),
    # la commande redevient relançable.
    guest_hold_lease_s: int = int(os.getenv("CASAGUIDE_GUEST_HOLD_LEASE_S", "3600"))
    # UN courriel d'information au client à la première mise en retenue (0 = aucun).
    guest_hold_email: bool = os.getenv("CASAGUIDE_GUEST_HOLD_EMAIL", "1").strip().lower() in (
        "1", "true", "yes", "on")
    # Coupe-circuit par pays : N guides CONSÉCUTIFS d'un pays ouvert retenus après la
    # relance immédiate → pays `validating` (origine `coupe-circuit`). 0 = éteint.
    guest_breaker_n: int = int(os.getenv("CASAGUIDE_GUEST_BREAKER_N", "2"))

    # Sélection éditoriale « sorties » (V2-56) : passe web-discovery Claude qui
    # découvre les adresses RÉPUTÉES/incontournables du secteur (restaurant/bar/cafe)
    # — OSM est pauvre sur le commercial touristique, Overture est fermé. Réservée
    # aux GUIDES VOYAGEUR (guest_guide) ; les guides propriétaires gardent leurs
    # minimums (la curation humaine décide). Cadence/plafonds propres.
    # V2-56c : échantillonner large (12-15 candidats) — le positionnement strict
    # élague, la mémoire de secteur accumule. Plus de recherches web par appel.
    reputed_max_searches: int = int(os.getenv("CASAGUIDE_REPUTED_MAX_SEARCHES", "8"))
    reputed_max_age_days: int = int(os.getenv("CASAGUIDE_REPUTED_MAX_AGE_DAYS", "21"))
    reputed_max_tokens: int = int(os.getenv("CASAGUIDE_REPUTED_MAX_TOKENS", "4000"))
    # V2-81 — CIBLE ADAPTÉE À LA DENSITÉ. Une cible fixe (12-15) rendait 8 picks à
    # Seminyak (Bali), l'un des quartiers les plus denses en restauration d'Asie du
    # Sud-Est, et 13 à Jávea. La cible se calibre sur la densité CONSTATÉE : nombre de
    # restaurants/bars/cafés nommés dans `reputed_density_radius_m` (vivier OSM non
    # plafonné, ou Overture s'il en voit plus). Paliers « seuil:cible », croissants —
    # même principe que les paliers dense-first de V2-68. Recherches et jetons de sortie
    # suivent la cible (`settings.reputed_budget`).
    reputed_density_radius_m: int = int(os.getenv("CASAGUIDE_REPUTED_DENSITY_RADIUS_M",
                                                  "5000"))
    reputed_density_tiers: dict = field(default_factory=lambda: _parse_targets(
        os.getenv("CASAGUIDE_REPUTED_DENSITY_TIERS", "0:10,60:15,250:22,600:30")))

    # V2-97 — RAYON DE PARTAGE de la mémoire de secteur (décision André, 01/12, calibrée
    # sur les densités mesurées en production). Un fait GÉOGRAPHIQUE collecté à un point
    # sert un guide dont le point est à moins de R, R fonction de la densité N du guide
    # (lieux de sortie nommés dans 5 km, `_sorties_density`) :
    #   · N inconnue ou nulle → rayon de base ;
    #   · N < seuil rural → rayon rural ;
    #   · sinon base × √(pivot / N), borné entre le plancher et la base.
    # Barcelone (11 495) ≈ 1,2 km ; La Zenia (726) ≈ 4,9 km ; Ardon (200) 5 km ; un
    # village (20) 10 km. Règle pure : `enrich/sector.share_radius_m`.
    sector_share_base_m: int = int(os.getenv("CASAGUIDE_SECTOR_SHARE_BASE_M", "5000"))
    sector_share_pivot_density: int = int(
        os.getenv("CASAGUIDE_SECTOR_SHARE_PIVOT_DENSITY", "700"))
    sector_share_floor_m: int = int(os.getenv("CASAGUIDE_SECTOR_SHARE_FLOOR_M", "1000"))
    sector_share_rural_density: int = int(
        os.getenv("CASAGUIDE_SECTOR_SHARE_RURAL_DENSITY", "60"))
    sector_share_rural_m: int = int(os.getenv("CASAGUIDE_SECTOR_SHARE_RURAL_M", "10000"))

    def reputed_target(self, density: int) -> int:
        """Nombre d'adresses réputées à demander pour une densité donnée (V2-81) : la
        cible du plus haut palier atteint. PURE."""
        target = 10
        for threshold, tgt in sorted((int(k), v) for k, v in
                                     self.reputed_density_tiers.items()):
            if density >= threshold:
                target = tgt
        return target

    def reputed_budget(self, target: int) -> tuple[int, int]:
        """(recherches web, jetons de sortie) pour une cible (V2-81). Le plancher reste le
        réglage historique (8 recherches, 4000 jetons) : un village ne coûte pas plus. Au-
        delà, ~1 recherche pour 2 adresses (ratissage par quartier) et ~350 jetons par
        adresse (nom, adresse, raison, contacts, preuve) + l'enveloppe JSON."""
        searches = max(self.reputed_max_searches, -(-target // 2))
        tokens = max(self.reputed_max_tokens, 350 * target + 1500)
        return searches, tokens
    # Activités du secteur (V2-71) : passe web « que fait-on ici ? » (surf, plongée,
    # randonnée, kayak, via ferrata…) — les activités SANS lieu propre, cœur des vacances,
    # que ni OSM ni la carte ne montrent. Mutualisée par commune (area_fact), cadence propre.
    activities_max_searches: int = int(os.getenv("CASAGUIDE_ACTIVITIES_MAX_SEARCHES", "6"))
    activities_max_age_days: int = int(os.getenv("CASAGUIDE_ACTIVITIES_MAX_AGE_DAYS", "90"))
    activities_max_tokens: int = int(os.getenv("CASAGUIDE_ACTIVITIES_MAX_TOKENS", "4000"))
    # Commerces de village (V2-74) : quand une catégorie ESSENTIELLE (pharmacie, épicerie,
    # boulangerie, médecin, poste) est VIDE dans le rayon de proximité, découverte web
    # MUTUALISÉE par (pays, commune) — l'épicerie/pharmacie de village qu'OSM ignore. Même
    # régime que les marchés (cache area_facts, plafonds propres).
    local_commerce_max_age_days: int = int(os.getenv("CASAGUIDE_LOCAL_COMMERCE_MAX_AGE_DAYS", "21"))
    local_commerce_max_searches: int = int(os.getenv("CASAGUIDE_LOCAL_COMMERCE_MAX_SEARCHES", "6"))
    local_commerce_max_tokens: int = int(os.getenv("CASAGUIDE_LOCAL_COMMERCE_MAX_TOKENS", "6000"))
    # Rayon de PROXIMITÉ (m) : en deçà, un commerce essentiel est « au village » ; au-delà,
    # la catégorie est réputée VIDE localement → déclenche la découverte web.
    local_commerce_proximity_m: int = int(os.getenv("CASAGUIDE_LOCAL_COMMERCE_PROXIMITY_M", "5000"))
    # V2-114 — la passe est BORNÉE comme les estancos (V2-113). La Zenia / Orihuela (9/12) :
    # 31 fiches d'Orihuela-ville (15 pharmacies, 3 médecins, 13 tabacs) à ~20 km, nées d'une
    # demande « les commerces de la commune » sans nombre maximal. La demande ne réclame plus
    # que les N plus PROCHES du lieu PAR CATÉGORIE ; le guide n'en garde que N par catégorie
    # (les plus proches du logement) ; au plus M adresses géocodées par guide.
    local_commerce_max_per_cat: int = int(
        os.getenv("CASAGUIDE_LOCAL_COMMERCE_MAX_PER_CAT", "3"))
    local_commerce_max_geocode: int = int(
        os.getenv("CASAGUIDE_LOCAL_COMMERCE_MAX_GEOCODE", "20"))
    # V2-77b — ESTANCO & CHICHA : deux passes web mutualisées par (pays, commune), qui se
    # déclenchent MÊME QUAND OSM A RENDU QUELQUE CHOSE. C'est leur raison d'être : à Adeje
    # la catégorie tabac était pleine (« Radikas », « La Cava La Cubana ») mais SANS aucun
    # estanco — le système croyait avoir trouvé, exactement le piège de Bégadan. Aucun tag
    # OSM ne distingue le bureau de tabac LICENCIÉ d'une cave à cigares, ni un bar à chicha
    # d'un bar ordinaire : seule une source humaine le dit.
    estanco_max_age_days: int = int(os.getenv("CASAGUIDE_ESTANCO_MAX_AGE_DAYS", "21"))
    estanco_max_searches: int = int(os.getenv("CASAGUIDE_ESTANCO_MAX_SEARCHES", "5"))
    estanco_max_tokens: int = int(os.getenv("CASAGUIDE_ESTANCO_MAX_TOKENS", "4000"))
    # V2-113 — la passe estancos est BORNÉE. Barcelone (8/12) : une centaine d'estancos
    # rendus, chacun géocodé, 2 à 4 min pour une rubrique qui en affiche 4. La demande
    # n'en réclame plus que N, du plus proche au plus éloigné ; le guide n'en garde que N
    # (qualifiés + créés, les plus proches du logement d'abord) ; au plus M adresses
    # géocodées par guide (la mémoire de secteur s'enrichit d'un guide à l'autre).
    estanco_max_items: int = int(os.getenv("CASAGUIDE_ESTANCO_MAX_ITEMS", "8"))
    estanco_max_geocode: int = int(os.getenv("CASAGUIDE_ESTANCO_MAX_GEOCODE", "12"))
    # V2-113 — PLACEMENT des lieux trouvés sur le web (commerces de village, estancos,
    # chicha, boutiques de tabac). La DISTANCE AU LOGEMENT décide : une position n'est
    # retenue qu'à moins de `web_place_max_home_m` du logement (être près du centre de la
    # commune ne suffit plus — La Zenia, 9/12 : sept tabacs d'Orihuela-ville à 30 km). Le
    # repli au centre de la commune n'est permis que si ce centre est à moins de
    # `local_centre_fallback_max_home_m` du logement (le logement est DANS le village) ;
    # au-delà, une adresse non placée est abandonnée.
    web_place_max_home_m: int = int(os.getenv("CASAGUIDE_WEB_PLACE_MAX_HOME_M", "10000"))
    local_centre_fallback_max_home_m: int = int(
        os.getenv("CASAGUIDE_LOCAL_CENTRE_FALLBACK_MAX_HOME_M", "3000"))
    # V2-96 — la rubrique « bar à chicha » est SUPPRIMÉE par défaut (recherche la plus
    # chère du guide d'Ardon pour un seul lieu, qui ne propose plus de chicha). SOURCE DE
    # VÉRITÉ UNIQUE : à 0, ni moisson OSM de la catégorie `shisha`, ni passe web
    # `shisha_bars`, ni affichage (guides, espace propriétaire, compteurs), ni demande de
    # validation, ni revérification nocturne — les données restent en base, intouchées.
    # À 1 : comportement d'avant, à l'identique. Lu à chaque appel (`hidden_poi_categories`).
    shisha_enabled: bool = os.getenv("CASAGUIDE_SHISHA_ENABLED", "0").strip().lower() in (
        "1", "true", "yes", "on")
    shisha_max_age_days: int = int(os.getenv("CASAGUIDE_SHISHA_MAX_AGE_DAYS", "21"))
    # V2-77e : 4 recherches et 3000 tokens ne suffisaient pas à ratisser par QUARTIER
    # (six lounges connus à Adeje, trois rendus). Le ratissage par quartier multiplie les
    # requêtes, et 10-12 candidats avec site+téléphone+adresse allongent la réponse.
    shisha_max_searches: int = int(os.getenv("CASAGUIDE_SHISHA_MAX_SEARCHES", "8"))
    # V2-89 — boutiques de tabac SPÉCIALISÉES (cave à cigares, chicha) : passe web RÉGIONALE
    # (~30 km), seulement si OSM n'en a aucune dans le rayon. Mémoire de secteur 90 j.
    tobacco_shop_max_searches: int = int(os.getenv("CASAGUIDE_TOBACCO_SHOP_MAX_SEARCHES", "6"))
    tobacco_shop_max_tokens: int = int(os.getenv("CASAGUIDE_TOBACCO_SHOP_MAX_TOKENS", "4000"))
    tobacco_shop_max_age_days: int = int(os.getenv("CASAGUIDE_TOBACCO_SHOP_MAX_AGE_DAYS", "90"))
    tobacco_shop_radius_m: int = int(os.getenv("CASAGUIDE_TOBACCO_SHOP_RADIUS_M", "30000"))
    shisha_max_tokens: int = int(os.getenv("CASAGUIDE_SHISHA_MAX_TOKENS", "6000"))
    # V2-96 — AÉROPORTS UTILES (`enrich/airports.py`) : vols réguliers exigés (source
    # OurAirports, fichier réduit versionné `ops/data/airports.csv`). Rayon du grand
    # aéroport principal (vol d'oiseau), ratio de temps de route admis pour un second
    # grand aéroport, temps de route max d'un régional, rayon du repli.
    airport_major_radius_km: float = float(
        os.getenv("CASAGUIDE_AIRPORT_MAJOR_RADIUS_KM", "250"))
    airport_second_ratio: float = float(os.getenv("CASAGUIDE_AIRPORT_SECOND_RATIO", "1.3"))
    # V2-96c : grands aéroports à ≤ N min de route ordonnés par FRÉQUENTATION (pax),
    # pas par proximité ; fenêtre vide ⇒ règle V2-96 (le plus proche, second au ratio).
    airport_major_window_min: float = float(
        os.getenv("CASAGUIDE_AIRPORT_MAJOR_WINDOW_MIN", "90"))
    airport_regional_max_min: float = float(
        os.getenv("CASAGUIDE_AIRPORT_REGIONAL_MAX_MIN", "60"))
    airport_fallback_radius_km: float = float(
        os.getenv("CASAGUIDE_AIRPORT_FALLBACK_RADIUS_KM", "400"))
    # Cibles ENRICHIES par catégorie pour un guide voyageur (un touriste veut du
    # choix) : proximité (socle OSM/Overture) + picks éditoriaux. Jamais en dur
    # (invariant 8) — surchargeable « restaurant:10,bar:8,cafe:6 ».
    guest_sorties_targets: dict = field(default_factory=lambda: _parse_targets(
        os.getenv("CASAGUIDE_GUEST_SORTIES_TARGETS", "restaurant:10,bar:8,cafe:6")))

    def hidden_poi_categories(self) -> tuple[str, ...]:
        """Catégories de POI qui n'existent plus pour le produit (V2-96) : ni moissonnées,
        ni affichées, ni revérifiées — leurs fiches restent en base. Lu à CHAQUE appel
        (un test ou un opérateur qui bascule le réglage est suivi sans redémarrage)."""
        return () if self.shisha_enabled else ("shisha",)

    def guest_sorties_target(self, code: str) -> int:
        """Cible d'une catégorie « sorties » pour un guide voyageur (repli sur le
        plafond global si la catégorie n'est pas dans la table)."""
        return self.guest_sorties_targets.get(code, self.max_pois_per_category)

    # Catégories décrites par l'IA (coût maîtrisé : uniquement l'éditorial). V2-71 : `sport`
    # ajouté — sans description, « Cosec Les Lesques » ne dit ni la discipline ni l'accès.
    describe_categories: tuple = ("restaurant", "beach", "sight", "family_activity",
                                  "market", "sport")

    # V2-99b — MÉMOIRE PAR LIEU (`enrich/place_memory.py`, migration 052) : la
    # description d'un lieu et ses traductions, reprises d'un guide voyageur au suivant.
    # Interrupteur : à 0, chemin d'avant la mission à l'identique (ni lecture ni écriture).
    place_memory_enabled: bool = os.getenv("CASAGUIDE_PLACE_MEMORY", "1").strip().lower() in (
        "1", "true", "yes", "on")
    # Lieu web (référence fabriquée depuis le nom) : même lieu si même pays, catégorie,
    # nom normalisé et à moins de ce rayon (comptage prod du 3/12 : 98,6 % à < 25 m).
    place_memory_name_radius_m: int = int(os.getenv("CASAGUIDE_PLACE_MEMORY_NAME_RADIUS_M",
                                                    "100"))
    # Fraîcheur selon la NATURE de l'information, jamais le type de guide. Une catégorie
    # absente des deux listes prend le délai « commerce ».
    place_memory_commerce_days: int = int(os.getenv("CASAGUIDE_PLACE_MEMORY_COMMERCE_DAYS",
                                                    "21"))
    place_memory_stable_days: int = int(os.getenv("CASAGUIDE_PLACE_MEMORY_STABLE_DAYS", "90"))
    place_memory_commerce_categories: tuple = ("restaurant", "market")
    place_memory_stable_categories: tuple = ("beach", "sight", "family_activity", "sport")

    # V2-118 — LIENS MORTS à la fabrication (`enrich/dead_links.py`). À 0 (défaut) :
    # chemin d'avant à l'octet près (aucun essai, aucune étape au journal). À 1 : chaque
    # site d'une fiche est essayé en arrière-plan ; mort deux fois (404/410, nom de
    # domaine inexistant) → retiré de la fiche (trace `completion_meta._dead_link`).
    dead_links_enabled: bool = os.getenv("CASAGUIDE_DEAD_LINKS", "0").strip().lower() in (
        "1", "true", "yes", "on")
    dead_links_timeout_s: float = float(os.getenv("CASAGUIDE_DEAD_LINKS_TIMEOUT_S", "5"))
    dead_links_parallel: int = int(os.getenv("CASAGUIDE_DEAD_LINKS_PARALLEL", "16"))
    # Écart minimal entre les deux essais d'un mort (celui du banc, V2-117).
    dead_links_retry_gap_s: float = float(os.getenv("CASAGUIDE_DEAD_LINKS_RETRY_GAP_S", "20"))
    # BUDGET de l'attente ajoutée en fin de fabrication (premiers essais encore en cours,
    # écart avant le second essai, second essai) ; ce qui n'a pas répondu à temps, ou un
    # mort dont le second essai viendrait trop tôt, est CONSERVÉ.
    dead_links_max_wait_s: float = float(os.getenv("CASAGUIDE_DEAD_LINKS_MAX_WAIT_S", "4"))
    # Site témoin : muet à l'un des deux essais → réseau en panne, rien n'est retiré.
    # Vide = pas de témoin (la règle « plus de la moitié sans réponse » reste).
    dead_links_witness: str = os.getenv("CASAGUIDE_DEAD_LINKS_WITNESS",
                                        "https://www.wikipedia.org/")

    # V2-118b — TÉLÉPHONE PRIVÉ DE SON INDICATIF (`enrich/phone_repair.py`). À 0 (défaut) :
    # fabrication d'avant à l'octet près (aucune lecture, aucune étape au journal). À 1 :
    # en fin de fabrication, un numéro « + »/« 00 » non valable en international mais
    # valable en national du pays du guide (pays OUVERT) est réécrit (trace
    # `completion_meta._phone_repair`) ; valable des deux façons → seulement si le pays de
    # la fiche est connu et égal à celui du guide.
    phone_repair_enabled: bool = os.getenv("CASAGUIDE_PHONE_REPAIR", "0").strip().lower() in (
        "1", "true", "yes", "on")


settings = Settings()
