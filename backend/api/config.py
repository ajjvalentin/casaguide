"""Configuration de l'API — tout par variables d'environnement, aucun secret en dur.

Cohérent avec `enrich/settings.py` : la DSN PostgreSQL est partagée avec le
pipeline (`CASAGUIDE_DB`).
"""
from __future__ import annotations

import logging
import os
import secrets
from dataclasses import dataclass, field

log = logging.getLogger("casaguide.api")


def _cors_origins() -> list[str]:
    raw = os.getenv("CASAGUIDE_CORS_ORIGINS", "*").strip()
    if raw == "*" or not raw:
        return ["*"]
    return [o.strip() for o in raw.split(",") if o.strip()]


def _jwt_secret() -> str:
    """Clé de signature JWT. À défaut d'env, une clé aléatoire par processus est
    générée : sûre par défaut (aucun secret en dur), mais les jetons ne survivent
    pas à un redémarrage — en production, définir CASAGUIDE_JWT_SECRET."""
    env = os.getenv("CASAGUIDE_JWT_SECRET")
    if env:
        return env
    log.warning(
        "CASAGUIDE_JWT_SECRET non défini : génération d'une clé éphémère. "
        "Les jetons émis seront invalidés au redémarrage."
    )
    return secrets.token_urlsafe(48)


@dataclass
class ApiSettings:
    jwt_secret: str = field(default_factory=_jwt_secret)
    jwt_algorithm: str = "HS256"
    jwt_expire_minutes: int = int(os.getenv("CASAGUIDE_JWT_EXPIRE_MIN", str(60 * 24 * 7)))
    # Hachage de mot de passe (pbkdf2-hmac-sha256, stdlib — aucune dépendance native)
    pbkdf2_iterations: int = int(os.getenv("CASAGUIDE_PBKDF2_ITER", "480000"))
    cors_origins: list[str] = field(default_factory=_cors_origins)
    # Cache de l'endpoint public du guide (secondes)
    guide_cache_seconds: int = int(os.getenv("CASAGUIDE_GUIDE_CACHE_S", "300"))
    # Plan attribué à l'inscription
    default_plan: str = os.getenv("CASAGUIDE_DEFAULT_PLAN", "free")
    # Stockage des médias (photos/PDF des sections, M-12). Chemin local par défaut,
    # relatif à backend/ ; exclu de git. Architecture prête pour un backend S3.
    media_root: str = os.getenv("MEDIA_ROOT", "var/media")
    max_upload_bytes: int = int(os.getenv("CASAGUIDE_MAX_UPLOAD_BYTES", str(10 * 1024 * 1024)))
    # Origine publique servant à construire les liens absolus (QR imprimable M-07).
    # À défaut, on retombe sur l'origine de la requête (request.base_url).
    public_base_url: str | None = os.getenv("CASAGUIDE_PUBLIC_BASE_URL") or None
    # ── Emails transactionnels (V2-08) ───────────────────────────────────────
    # SMTP SSL (Infomaniak : mail.infomaniak.com:465). Sans host+user+password,
    # repli ConsoleMailer (les emails sont journalisés, pas envoyés).
    smtp_host: str | None = os.getenv("CASAGUIDE_SMTP_HOST") or None
    smtp_port: int = int(os.getenv("CASAGUIDE_SMTP_PORT", "465"))
    smtp_user: str | None = os.getenv("CASAGUIDE_SMTP_USER") or None
    smtp_password: str | None = os.getenv("CASAGUIDE_SMTP_PASSWORD") or None
    smtp_from: str = os.getenv("CASAGUIDE_SMTP_FROM",
                               "Holaguia <no-reply@holaguia.com>")
    # Destinataire des alertes d'exploitation (OPS-3) : le propriétaire de la
    # plateforme (André). Le watchdog local lui écrit après un redémarrage auto
    # (« Holaguia s'est relancé seul… »). Absent → l'alerte est seulement journalisée.
    ops_alert_email: str | None = os.getenv("CASAGUIDE_OPS_EMAIL") or None
    # Durée de validité des jetons d'auth (réinitialisation, vérification), minutes
    auth_token_ttl_min: int = int(os.getenv("CASAGUIDE_AUTH_TOKEN_TTL_MIN", "60"))
    # Cadence minimale entre deux demandes « mot de passe oublié » par email (secondes)
    forgot_min_interval_s: int = int(os.getenv("CASAGUIDE_FORGOT_MIN_INTERVAL_S", "120"))
    # Anti-abus des demandes de service du voyageur (V2-23b, §3.1) : cadence minimale
    # entre deux demandes d'un même guide (le voyageur n'est pas authentifié). Au-delà
    # → 429. Réglable par CASAGUIDE_GUEST_REQUEST_MIN_INTERVAL_S.
    guest_request_min_interval_s: int = int(
        os.getenv("CASAGUIDE_GUEST_REQUEST_MIN_INTERVAL_S", "60"))
    # ── Facturation Stripe (V2-05b) ──────────────────────────────────────────
    # Clé secrète API (sk_test_… en mode Test, sk_live_… en production) et secret
    # de signature des webhooks (whsec_…). Sans SECRET_KEY, les endpoints billing
    # répondent 503 et le webhook est refusé — le reste de l'app est intact.
    stripe_secret_key: str | None = os.getenv("CASAGUIDE_STRIPE_SECRET_KEY") or None
    stripe_webhook_secret: str | None = (
        os.getenv("CASAGUIDE_STRIPE_WEBHOOK_SECRET") or None)
    # ── Offre « Guide Voyageur » one-shot (V2-54 Mission B) ───────────────────
    # Montant du paiement unique, EN CENTIMES, lu de la configuration (jamais codé
    # en dur — 290 = 2,90 € prix de lancement, ajustable sans commit). Le Checkout
    # Stripe (mode `payment`) l'envoie en `price_data` inline → la config reste
    # l'autorité du prix (aucune dérive avec un Price Stripe à re-synchroniser).
    guest_guide_price_cts: int = int(os.getenv("CASAGUIDE_GUEST_PRICE_CTS", "290"))
    guest_guide_currency: str = os.getenv("CASAGUIDE_GUEST_CURRENCY", "eur").lower()
    # Cadence minimale entre deux renvois du guide par e-mail (anti-abus « renvoyer
    # mon guide »), en secondes.
    guest_resend_min_interval_s: int = int(
        os.getenv("CASAGUIDE_GUEST_RESEND_MIN_INTERVAL_S", "120"))
    # V2-106 — « Mon pays n'est pas dans la liste » : nombre maximal de demandes
    # ENREGISTRÉES par adresse IP sur 24 h (anti-abus du point d'entrée public ; 0 =
    # illimité). Au-delà → 429.
    guest_country_request_max_per_ip_per_day: int = int(
        os.getenv("CASAGUIDE_COUNTRY_REQUEST_MAX_PER_IP_PER_DAY", "20"))
    # Pont d'acquisition (V2-54 Mission C) : URL de la plateforme Holaquetal Immo vers
    # laquelle le pied du guide voyageur invite « Vous cherchez un logement dans ce
    # secteur ? » (paramètres utm_source=holaguia&commune=<commune> ajoutés). Vide →
    # le bloc pont n'est PAS rendu (jamais de lien mort).
    holaquetal_immo_url: str | None = os.getenv("CASAGUIDE_HOLAQUETAL_URL") or None
    # V2-102b — écran de l'APERÇU (guide voyageur à l'étape `preview`). La page du guide
    # interroge `/g/<jeton>/data` toutes les `POLL_S` secondes et passe d'elle-même au
    # guide complet ; au-delà de `POLL_MAX_S`, elle s'arrête et invite à recharger.
    guest_preview_poll_s: int = max(1, int(os.getenv("CASAGUIDE_GUEST_PREVIEW_POLL_S", "5")))
    # V2-107 : interrogation de la page d'un guide RETENU (s) — sans limite de durée,
    # la page passe seule au guide complet quand il arrive (relances sur plusieurs heures).
    guest_hold_poll_s: int = max(5, int(os.getenv("CASAGUIDE_GUEST_HOLD_POLL_S", "60")))
    guest_preview_poll_max_s: int = max(
        1, int(os.getenv("CASAGUIDE_GUEST_PREVIEW_POLL_MAX_S", "1800")))
    # La page d'attente OUVRE l'aperçu d'elle-même (1) ou le PROPOSE seulement (0, choix
    # d'André pour la phase de test). Exposé par `GET /api/guest-guides/orders/{token}`.
    guest_preview_auto_open: bool = os.getenv(
        "CASAGUIDE_GUEST_PREVIEW_AUTO_OPEN", "0").strip().lower() in ("1", "true", "yes", "on")

    @property
    def smtp_configured(self) -> bool:
        """Vrai si les trois éléments indispensables à l'envoi SMTP sont présents."""
        return bool(self.smtp_host and self.smtp_user and self.smtp_password)

    @property
    def stripe_configured(self) -> bool:
        """Vrai si la clé API Stripe est présente (paiement activable). La
        vérification des webhooks exige en plus `stripe_webhook_secret`."""
        return bool(self.stripe_secret_key)


settings = ApiSettings()


def missing_production_config() -> list[str]:
    """Variables de sécurité indispensables en production, absentes de l'env.

    Utilisé au démarrage pour avertir clairement le déployeur (M-02) : sans
    CASAGUIDE_JWT_SECRET les jetons sont invalidés à chaque redémarrage ; sans
    CASAGUIDE_SECRET_KEY les endpoints de secrets répondent 503."""
    missing = []
    if not os.getenv("CASAGUIDE_JWT_SECRET"):
        missing.append("CASAGUIDE_JWT_SECRET")
    if not os.getenv("CASAGUIDE_SECRET_KEY"):
        missing.append("CASAGUIDE_SECRET_KEY")
    return missing
