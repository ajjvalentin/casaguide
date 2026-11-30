"""Application FastAPI de CasaGuide.

Lancement : uvicorn api.main:app --reload  (depuis backend/, CASAGUIDE_DB défini).
"""
from __future__ import annotations

import datetime as _dt
import logging
import threading
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse

from enrich import db as enrich_db

from . import guest_guides, repo
from .assets import RevalidatingStaticFiles, asset_version, versioned
from .config import missing_production_config, settings
from .deps import build_mailer
from .routers import (auth, billing, calendars, enrich, guest_pay, guide, help,
                      journal, languages, media, pois, properties, reviews, send,
                      share)

log = logging.getLogger("casaguide.api")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Au démarrage : requalifier les jobs d'enrichissement orphelins.

    Les BackgroundTasks ne survivent pas à un redémarrage d'uvicorn : tout job
    resté 'running' est en réalité interrompu et doit passer 'failed' (M-01)."""
    # Avertissement de configuration production (M-02) : lister exactement ce
    # qu'il manque dans backend/.env plutôt qu'échouer silencieusement.
    missing = missing_production_config()
    if missing:
        log.warning(
            "Configuration incomplète : %s absente(s). Créez backend/.env "
            "(cf. backend/.env.example) avec, au minimum :\n%s",
            ", ".join(missing),
            "\n".join(f"  {name}=$(openssl rand -hex 32)" for name in missing),
        )

    # Overpass (V2-93b) : quel mode est actif — instance à clé (production) ou
    # serveurs publics (développement). Jamais la clé, URL masquée.
    from enrich import overpass as _overpass   # noqa: PLC0415
    log.info("%s", _overpass.describe_mode())

    # Emails transactionnels (V2-08) : sans SMTP, repli ConsoleMailer (les emails
    # de réinitialisation / vérification sont journalisés, jamais envoyés).
    if not settings.smtp_configured:
        log.warning(
            "SMTP non configuré (CASAGUIDE_SMTP_HOST/USER/PASSWORD) : les emails "
            "transactionnels seront journalisés au lieu d'être envoyés "
            "(ConsoleMailer). Définissez ces variables dans backend/.env pour "
            "activer l'envoi réel (Infomaniak : mail.infomaniak.com:465)."
        )

    # Facturation Stripe (V2-05b) : sans clé API, les endpoints de paiement
    # répondent 503 (le reste de l'app est intact — même motif que le mailer).
    if not settings.stripe_configured:
        log.warning(
            "Stripe non configuré (CASAGUIDE_STRIPE_SECRET_KEY) : les endpoints "
            "de facturation (checkout, portail, webhook) répondront 503. "
            "Renseignez la clé (sk_test_… en mode Test) dans backend/.env."
        )
    elif not settings.stripe_webhook_secret:
        log.warning(
            "CASAGUIDE_STRIPE_WEBHOOK_SECRET absent : les webhooks Stripe seront "
            "refusés (400). Renseignez le whsec_… (stripe listen en local, ou "
            "l'endpoint du Dashboard en production)."
        )

    with enrich_db.connect() as conn:
        n = repo.fail_orphan_running_jobs(conn)
        conn.commit()
    if n:
        log.warning("%d job(s) d'enrichissement orphelin(s) requalifié(s) en failed.", n)

    # Chien de garde des commandes voyageur (V2-64) : une commande PAYÉE restée
    # 'generating' n'a pas de tâche de fond vivante (les BackgroundTasks ne survivent
    # pas au redémarrage — cause typique : restart de déploiement en pleine génération).
    # Au démarrage TOUTE commande orpheline est reprise (seuil 0) et sa génération est
    # RELANCÉE en thread → aucune commande payée ne reste sur une roue éternelle. Une
    # commande 'generating' bloquée signifie toujours un processus mort (une erreur de
    # pipeline passe la commande en 'failed'), donc la relance est sûre et ne boucle pas.
    try:
        with enrich_db.connect() as conn:
            recovered = guest_guides.recover_stuck_orders(
                conn, mailer=build_mailer(),
                base_url=settings.public_base_url or "https://holaguia.com",
                older_than_s=0,
                spawn=lambda fn: threading.Thread(target=fn, daemon=True).start())
        if recovered:
            log.warning("%d commande(s) voyageur orpheline(s) : génération relancée.",
                        recovered)
    except Exception:  # noqa: BLE001 — le démarrage ne doit jamais échouer sur la reprise
        log.warning("Chien de garde des commandes voyageur : reprise au démarrage "
                    "échouée (sera retentée par le timer périodique).", exc_info=True)
    yield


app = FastAPI(
    title="Holaguia API",
    version="0.1.0",
    summary="Guides d'accueil numériques pour logements de vacances",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth.router)
app.include_router(billing.router)
app.include_router(properties.router)
app.include_router(calendars.router)
app.include_router(share.router)
app.include_router(send.router)
app.include_router(pois.router)
app.include_router(journal.router)
app.include_router(reviews.router)
app.include_router(media.router)
app.include_router(enrich.router)
app.include_router(guest_pay.router)
app.include_router(guide.router)
app.include_router(languages.router)
app.include_router(help.router)


@app.get("/health", tags=["meta"])
def health():
    """Sonde profonde et bon marché (OPS-3). Publique, sans authentification,
    appelable chaque minute sans coût (quelques ms) :

      * `SELECT 1` sur la base — l'échec renvoie **503** avec la cause EN CLAIR
        (mais jamais le DSN ni un secret : seul le type d'erreur) ;
      * la **version déployée** (SHA des assets) et un **horodatage UTC**, pour que
        le watchdog local ET la supervision tierce voient de l'extérieur que le
        serveur dit vrai (et quelle version tourne).

    Le mot-clé « ok » du champ `status` est ce que la supervision externe
    (UptimeRobot, cf. docs/ops.md) attend dans le corps — ne pas le renommer."""
    now = _dt.datetime.now(_dt.timezone.utc).isoformat()
    version = asset_version()
    try:
        with enrich_db.connect() as conn:
            conn.execute("SELECT 1")
    except Exception as exc:  # noqa: BLE001 — base injoignable → 503, cause en clair
        log.error("healthcheck : base injoignable (%s)", exc.__class__.__name__)
        return JSONResponse(
            status_code=503,
            content={"status": "error", "reason": f"database: {exc.__class__.__name__}",
                     "version": version, "time": now})
    return {"status": "ok", "version": version, "time": now}


# ── Back-office propriétaire (SPA statique, M-03/M-04/M-05) ───────────────────
# Servi en dernier : les routes API (/api, /g, /health, /docs) sont déclarées
# avant et ont donc priorité ; le montage racine ne capte que le reste (SPA à
# routage par ancre, le serveur ne sert jamais que index.html + les assets).
_FRONTEND_DIR = Path(__file__).resolve().parents[2] / "frontend"


@app.get("/", include_in_schema=False)
def index():
    """Sert `index.html` avec `?v=<sha>` injecté sur les assets locaux (M-11).

    Déclaré avant le montage statique pour capter « / » : c'est le seul point
    d'entrée du back-office (SPA à routage par ancre). Chaque déploiement change
    le SHA → les balises `css/app.css?v=…` / `js/app.js?v=…` invalident les caches
    navigateur sans intervention manuelle."""
    path = _FRONTEND_DIR / "index.html"
    if not path.is_file():  # pragma: no cover - dépend du déploiement
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    html = path.read_text(encoding="utf-8")
    html = html.replace('href="css/app.css"', f'href="{versioned("css/app.css")}"')
    html = html.replace('src="js/app.js"', f'src="{versioned("js/app.js")}"')
    return HTMLResponse(html, headers={"Cache-Control": "no-cache"})


if _FRONTEND_DIR.is_dir():
    # `RevalidatingStaticFiles` : Cache-Control no-cache → revalidation ETag de
    # chaque asset (busting des imports ES relatifs même sans ?v).
    app.mount("/", RevalidatingStaticFiles(directory=_FRONTEND_DIR, html=True),
              name="frontend")
else:  # pragma: no cover - dépend du déploiement
    log.warning("Dossier frontend introuvable (%s) : back-office non servi.",
                _FRONTEND_DIR)
