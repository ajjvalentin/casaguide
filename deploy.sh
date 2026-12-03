#!/usr/bin/env bash
# ============================================================================
# CasaGuide — déploiement en UNE commande (M-11)
# ----------------------------------------------------------------------------
# Idempotent. Exécuté par l'utilisateur applicatif `casaguide` sur le VPS :
#   /opt/casaguide/deploy.sh
#
# Étapes : git pull → pip (si requirements changé) → migrations SQL (idempotentes)
# → seed (idempotent) → version d'assets (SHA git, cache-busting) → restart du
# service systemd → healthcheck (/health, /docs, / → 200) → unités systemd
# → RECETTE (OPS-8, ops/recette.sh, lecture seule). Voir docs/deploiement.md.
# ============================================================================
set -euo pipefail

APP_DIR="${CASAGUIDE_APP_DIR:-/opt/casaguide}"   # surchargé par les tests seulement
BACKEND="$APP_DIR/backend"
VENV="$APP_DIR/.venv"
BRANCH="${CASAGUIDE_BRANCH:-main}"
DB="${CASAGUIDE_DB:-postgresql:///casaguide}"
SERVICE="casaguide"
PORT="${CASAGUIDE_PORT:-8000}"

cd "$APP_DIR"
log() { printf '\033[1;36m▸ %s\033[0m\n' "$*"; }
die() { printf '\033[1;31m✗ %s\033[0m\n' "$*" >&2; exit 1; }

# Synchronise les unités systemd d'ops/ vers /etc/systemd/system (OPS-3 : watchdog,
# + backup/send-guides/sync-calendars/trial-reminders). Idempotent (ne copie que ce
# qui diffère) et JAMAIS bloquant : sans sudo non-interactif (sudoers restreint), on
# affiche les commandes à lancer une fois à la main plutôt que d'échouer le déploiement.
sync_systemd_units() {
  local unit_dir="/etc/systemd/system" changed=() f base
  for f in "$APP_DIR"/ops/*.service "$APP_DIR"/ops/*.timer; do
    [ -e "$f" ] || continue
    base="$(basename "$f")"
    cmp -s "$f" "$unit_dir/$base" 2>/dev/null || changed+=("$base")
  done
  if [ "${#changed[@]}" -eq 0 ]; then
    log "unités systemd déjà à jour"; return 0
  fi
  if sudo -n true 2>/dev/null; then
    log "sync unités systemd : ${changed[*]}"
    for base in "${changed[@]}"; do
      sudo -n cp "$APP_DIR/ops/$base" "$unit_dir/$base"
    done
    sudo -n systemctl daemon-reload
    for f in "$APP_DIR"/ops/*.timer; do
      [ -e "$f" ] || continue
      sudo -n systemctl enable --now "$(basename "$f")" >/dev/null 2>&1 || true
    done
    log "unités systemd installées + timers activés"
  else
    printf '\033[1;33m➤ Unités systemd à (ré)installer — droits sudo requis, à faire UNE fois :\n' >&2
    for base in "${changed[@]}"; do
      printf '    sudo cp %s/ops/%s %s/\n' "$APP_DIR" "$base" "$unit_dir" >&2
    done
    printf '    sudo systemctl daemon-reload\n' >&2
    for base in "${changed[@]}"; do
      case "$base" in
        *.timer) printf '    sudo systemctl enable --now %s\n' "$base" >&2 ;;
      esac
    done
    printf '\033[0m' >&2
  fi
}

# 1. Récupérer le code
log "git pull (origin/$BRANCH)"
git fetch --quiet origin "$BRANCH"
git checkout --quiet "$BRANCH"
git reset --hard --quiet "origin/$BRANCH"

# 2. Dépendances Python : (ré)installer dès que le venv ne reflète pas
#    requirements.txt. On compare le hash du requirements COURANT à un « stamp »
#    écrit dans le venv APRÈS le dernier pip réussi — et non les versions
#    avant/après le pull. Un pull no-op (code déjà présent : pull manuel antérieur
#    ou déploiement interrompu) sur un venv périmé déclenche donc quand même
#    l'install. (Bug vécu V2-05b : dépendance `stripe` ajoutée mais « pip ignoré »
#    car le pull ne changeait plus requirements → ModuleNotFoundError au restart,
#    API down.)
if [ ! -d "$VENV" ]; then
  log "création du venv"
  python3 -m venv "$VENV"
fi
#    Le stamp couvre backend/requirements.txt ET ops/requirements.txt (V2-48b :
#    duckdb, dépendance ops-only, doit survivre au rebuild du venv — installé à la
#    main sur le VPS, il était perdu au rebuild suivant). Un changement de l'un OU
#    l'autre re-déclenche l'install des deux.
STAMP="$VENV/.requirements.sha1"
OPS_REQ="$APP_DIR/ops/requirements.txt"
req_hash="$(cat "$BACKEND/requirements.txt" "$OPS_REQ" 2>/dev/null | sha1sum | awk '{print $1}')"
installed_hash="$(cat "$STAMP" 2>/dev/null || true)"
if [ "$installed_hash" != "$req_hash" ]; then
  log "pip install (backend + ops) (venv non aligné : ${installed_hash:-aucun} → $req_hash)"
  "$VENV/bin/pip" install --quiet --upgrade pip
  "$VENV/bin/pip" install --quiet -r "$BACKEND/requirements.txt"
  [ -f "$OPS_REQ" ] && "$VENV/bin/pip" install --quiet -r "$OPS_REQ"
  printf '%s\n' "$req_hash" > "$STAMP"   # stamp uniquement après un pip réussi (set -e)
else
  log "requirements déjà installés ($req_hash) — pip ignoré"
fi

# 3. Migrations SQL (idempotentes, IF NOT EXISTS) + seed (idempotent)
log "migrations + seed"
for f in "$APP_DIR"/db/migrations/*.sql; do
  [ -e "$f" ] || continue
  psql "$DB" -v ON_ERROR_STOP=1 -q -f "$f"
done
psql "$DB" -v ON_ERROR_STOP=1 -q -f "$APP_DIR/db/seed.sql"
#    Trace lue par la recette (OPS-8) : combien de migrations ce déploiement a rejouées.
n_migrations="$(find "$APP_DIR/db/migrations" -maxdepth 1 -name '*.sql' | wc -l | tr -d ' ')"
mkdir -p "$BACKEND/var/ops"
printf '{"at": "%s", "migrations": %s}\n' "$(date -u '+%Y-%m-%dT%H:%M:%S+00:00')" "$n_migrations" \
  > "$BACKEND/var/ops/deploy.json"

# 4. Version des assets (cache-busting) : SHA git court → EnvironmentFile du service.
#    L'API l'expose en ?v=<sha> sur les balises JS/CSS et l'injecte dans le nom des
#    caches du service worker → chaque déploiement invalide les caches navigateur.
SHA="$(git rev-parse --short HEAD)"
printf 'CASAGUIDE_ASSET_VERSION=%s\n' "$SHA" > "$BACKEND/.env.deploy"
log "version des assets = $SHA"

# 5. Redémarrage du service (sudoers autorise ce restart sans mot de passe)
#    ⚠ Ce restart est un `systemctl restart` FRANC : il n'attend PAS la fin des
#    tâches de fond (BackgroundTasks) en vol. Une génération de guide voyageur en
#    cours au moment du restart est donc TUÉE (cause de l'incident Remaufens 14/09,
#    commande figée en 'generating'). C'est ACCEPTÉ car le chien de garde des
#    commandes (V2-64) RATTRAPE au démarrage suivant : le lifespan de l'app reprend
#    TOUTE commande payée orpheline (statut 'generating'/'paid') et RELANCE sa
#    génération (aucune commande payée ne reste sur une roue éternelle). Un backstop
#    périodique (casaguide-recover-orders.timer) couvre en plus le cas d'une tâche
#    morte SANS redémarrage. Voir docs/deploiement.md §2ter.
log "restart $SERVICE"
sudo systemctl restart "$SERVICE"

# 6. Healthcheck : l'API doit répondre 200 sur /health, /docs et /
log "healthcheck"
ok=0
for _ in $(seq 1 15); do
  code="$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:$PORT/health" || true)"
  [ "$code" = "200" ] && { ok=1; break; }
  sleep 1
done
if [ "$ok" != "1" ]; then
  printf '\033[1;31m✗ l'\''API ne répond pas sur /health après 15 s.\033[0m\n' >&2
  # Garde-fou : la panne la plus fréquente au restart est une dépendance Python
  # manquante (import qui casse uvicorn au démarrage → /health jamais 200). On
  # inspecte le journal et on propose systématiquement la remise à niveau du venv.
  logs="$(journalctl -u "$SERVICE" -n 50 --no-pager 2>/dev/null || true)"
  fix="\"$VENV/bin/pip\" install -r \"$BACKEND/requirements.txt\" && sudo systemctl restart $SERVICE"
  if printf '%s' "$logs" | grep -qiE 'ModuleNotFoundError|ImportError'; then
    printf '\033[1;33m➤ Cause détectée dans le journal : dépendance Python manquante.\n  Corrige avec :\n    %s\033[0m\n' "$fix" >&2
  else
    printf '\033[1;33m➤ Piste : si une dépendance a été ajoutée, remets le venv à niveau :\n    %s\033[0m\n' "$fix" >&2
  fi
  die "healthcheck /health échoué (journal : journalctl -u $SERVICE -n 50)"
fi
for path in /health /docs /; do
  code="$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:$PORT$path" || true)"
  [ "$code" = "200" ] && printf '  %s → %s\n' "$path" "$code" \
                       || die "$path → $code (attendu 200)"
done

# 7. Unités systemd (OPS-3 : watchdog + timers existants). Après le healthcheck pour
#    ne jamais retarder le retour en service ; non bloquant (guide si pas de sudo).
log "unités systemd (watchdog + timers)"
sync_systemd_units

log "déploiement OK — version $SHA"

# 8. Recette (OPS-8) : rapport en LECTURE SEULE, à coller tel quel. Le déploiement
#    est FAIT à ce stade : un échec ou une anomalie de la recette ne l'annule pas
#    (code de sortie 0) mais s'affiche en clair, après le rapport.
printf '\n'
recette_rc=0
"$APP_DIR/ops/recette.sh" || recette_rc=$?
printf '\n'
case "$recette_rc" in
  0) log "déploiement OK — version $SHA — recette : rien à signaler" ;;
  1) printf '\033[1;33m⚠ déploiement OK — version %s — RECETTE : anomalie(s), voir « À REGARDER » ci-dessus\033[0m\n' "$SHA" ;;
  *) printf '\033[1;31m✗ déploiement OK — version %s — RECETTE EN ÉCHEC (code %s) : relancer sudo -u casaguide %s/ops/recette.sh\033[0m\n' "$SHA" "$recette_rc" "$APP_DIR" ;;
esac
