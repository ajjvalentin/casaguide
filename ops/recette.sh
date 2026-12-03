#!/usr/bin/env bash
# ============================================================================
# Holaguia — recette en UNE commande, LECTURE SEULE (OPS-8)
# ----------------------------------------------------------------------------
#   sudo -u casaguide /opt/casaguide/ops/recette.sh
# Appelée automatiquement à la fin de deploy.sh. Le travail est fait par
# ops/recette.py (venv de l'app) ; ce fichier ne fait que le lancer.
# Code de sortie : 0 rien à signaler, 1 anomalie(s) listée(s) sous « À REGARDER »,
# 2 erreur de la recette elle-même.
# ============================================================================
set -uo pipefail
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="${CASAGUIDE_PYTHON:-$APP_DIR/.venv/bin/python}"
[ -x "$PY" ] || PY="python3"
cd "$APP_DIR/backend" 2>/dev/null || cd "$APP_DIR"
exec "$PY" "$APP_DIR/ops/recette.py" "$@"
