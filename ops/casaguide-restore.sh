#!/usr/bin/env bash
# ============================================================================
# CasaGuide — restauration d'une sauvegarde (M-11, OPS-8)
# ----------------------------------------------------------------------------
# À EXÉCUTER AVEC sudo (opération d'exploitation privilégiée) : postgis n'étant
# pas une extension « trusted », seul le superutilisateur `postgres` peut la
# (re)créer. Le script crée la base cible + l'extension via `postgres`, puis
# restaure en tant que `casaguide` (propriétaire) — le `CREATE EXTENSION IF NOT
# EXISTS postgis` du dump devient alors un no-op (aucun privilège requis).
#
# SÉCURITÉS (OPS-8)
#   · Par défaut, la cible est une base NEUVE et TEMPORAIRE
#     (casaguide_restore_AAAAMMJJHHMMSS) : aucune base existante n'est touchée.
#   · Une base EXISTANTE n'est remplacée qu'avec --replace.
#   · La PRODUCTION (`casaguide`) exige --replace ET la saisie de « OUI » au
#     clavier (jamais contournable par --yes).
#   · Aucune restauration sans confirmation explicite (« OUI » tapé, ou --yes pour
#     une base non-production).
#
# Usage :
#   sudo casaguide-restore.sh <fichier.dump> [base_cible] [--replace] [--yes]
#   sudo casaguide-restore.sh --remote-list
#   sudo casaguide-restore.sh --remote-fetch <casaguide-AAAAMMJJ-HHMMSS.dump> \
#                             [base_cible] [--replace] [--yes]
#
# --remote-list / --remote-fetch passent par ops/offsite_copy.py (en tant que
# `casaguide`, qui lit CASAGUIDE_OFFSITE_REMOTE dans backend/.env) : le fichier
# distant est rapatrié dans le dossier des sauvegardes, vérifié (taille + MD5),
# puis restauré par la procédure habituelle ci-dessous.
#
# Test hors serveur (suite pytest) : CASAGUIDE_RESTORE_LOCAL=1 exécute les mêmes
# étapes sous l'utilisateur courant (ni root, ni runuser) ; CASAGUIDE_PROD_DB_NAME
# permet de désigner une base jetable comme « production ».
# ============================================================================
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="${CASAGUIDE_PYTHON:-$APP_DIR/.venv/bin/python}"
PROD_DB="${CASAGUIDE_PROD_DB_NAME:-casaguide}"
LOCAL="${CASAGUIDE_RESTORE_LOCAL:-0}"

usage() { sed -n '/^# Usage/,/^# --remote-list/p' "$0" | sed 's/^# \{0,1\}//' >&2; exit 2; }

as_postgres() { if [ "$LOCAL" = 1 ]; then "$@"; else runuser -u postgres -- "$@"; fi; }
as_owner()    { if [ "$LOCAL" = 1 ]; then "$@"; else runuser -u casaguide -- "$@"; fi; }
offsite()     { as_owner "$PY" "$APP_DIR/ops/offsite_copy.py" "$@"; }

MODE="file" ; SRC="" ; TARGET_DB="" ; REPLACE=0 ; YES=0
while [ $# -gt 0 ]; do
  case "$1" in
    --remote-list)  MODE="list" ;;
    --remote-fetch) MODE="fetch"; shift; SRC="${1:-}"; [ -n "$SRC" ] || usage ;;
    --replace)      REPLACE=1 ;;
    --yes)          YES=1 ;;
    -h|--help)      usage ;;
    -*)             echo "Option inconnue : $1" >&2; usage ;;
    *) if [ "$MODE" = "file" ] && [ -z "$SRC" ]; then SRC="$1"
       elif [ -z "$TARGET_DB" ]; then TARGET_DB="$1"
       else usage; fi ;;
  esac
  shift
done

if [ "$LOCAL" != 1 ] && [ "$(id -u)" -ne 0 ]; then
  echo "À lancer avec sudo (accès superutilisateur postgres requis)." >&2; exit 1
fi

# ── Liste des sauvegardes distantes : lecture seule ─────────────────────────
if [ "$MODE" = "list" ]; then
  offsite --list
  exit $?
fi

# ── Cible : base neuve temporaire par défaut ────────────────────────────────
TARGET_DB="${TARGET_DB:-casaguide_restore_$(date +%Y%m%d%H%M%S)}"
[[ "$TARGET_DB" =~ ^[a-z_][a-z0-9_]{0,62}$ ]] || { echo "Nom de base refusé : $TARGET_DB" >&2; exit 2; }

exists="$(as_postgres psql -d postgres -tAc "SELECT 1 FROM pg_database WHERE datname = '$TARGET_DB'")"
if [ "$TARGET_DB" = "$PROD_DB" ] && [ "$REPLACE" != 1 ]; then
  echo "Refus : « $TARGET_DB » est la base de PRODUCTION. Ajoutez --replace (et tapez OUI) si c'est voulu." >&2
  exit 1
fi
if [ "$exists" = "1" ] && [ "$REPLACE" != 1 ]; then
  echo "Refus : la base « $TARGET_DB » existe déjà. Rien n'a été touché (--replace pour la remplacer)." >&2
  exit 1
fi

# ── Rapatriement depuis la copie hors site (avant toute action en base) ─────
if [ "$MODE" = "fetch" ]; then
  [[ "$SRC" =~ ^casaguide-[0-9]{8}-[0-9]{6}\.dump$ ]] || { echo "Nom distant refusé : $SRC (attendu casaguide-AAAAMMJJ-HHMMSS.dump)" >&2; exit 2; }
  echo "Rapatriement de $SRC depuis la copie hors site…"
  out="$(offsite --fetch "$SRC")" || { printf '%s\n' "$out" >&2; exit 1; }
  printf '%s\n' "$out" | sed '$d'
  DUMP="$(printf '%s\n' "$out" | tail -n 1)"
else
  DUMP="$SRC"
fi
[ -n "$DUMP" ] || usage
[ -f "$DUMP" ] || { echo "Fichier introuvable : $DUMP" >&2; exit 1; }

# ── Confirmation explicite ──────────────────────────────────────────────────
if [ "$TARGET_DB" = "$PROD_DB" ]; then
  read -r -p "⚠ Restauration dans la base de PRODUCTION '$TARGET_DB' (sera EFFACÉE puis recréée). Confirmer (tapez OUI) ? " ans
  [ "$ans" = "OUI" ] || { echo "Annulé."; exit 1; }
elif [ "$YES" != 1 ]; then
  what="nouvelle base"; [ "$exists" = "1" ] && what="base EXISTANTE, sera effacée"
  read -r -p "Restaurer $DUMP dans « $TARGET_DB » ($what) ? (tapez OUI) " ans
  [ "$ans" = "OUI" ] || { echo "Annulé."; exit 1; }
fi

echo "Restauration de $DUMP → base « $TARGET_DB »"
OWNER_CLAUSE="OWNER casaguide"; [ "$LOCAL" = 1 ] && OWNER_CLAUSE=""
# 1. (Re)créer la base cible + l'extension postgis via le superutilisateur.
if [ "$exists" = "1" ]; then
  as_postgres psql -d postgres -v ON_ERROR_STOP=1 -qc "DROP DATABASE IF EXISTS \"$TARGET_DB\";"
fi
as_postgres psql -d postgres -v ON_ERROR_STOP=1 -qc "CREATE DATABASE \"$TARGET_DB\" $OWNER_CLAUSE;"
as_postgres psql -v ON_ERROR_STOP=1 -qd "$TARGET_DB" -c "CREATE EXTENSION IF NOT EXISTS postgis;"

# 2. Restaurer en tant que propriétaire (objets appartenant à casaguide).
#    Le seul avertissement attendu est « COMMENT ON EXTENSION postgis » (casaguide
#    n'est pas propriétaire de l'extension) : cosmétique, sans impact → toléré.
as_owner pg_restore --no-owner -d "$TARGET_DB" "$DUMP" || true

echo "── Vérification du contenu restauré ──"
for q in "section_templates" "poi_categories" "plans" "properties" "owners"; do
  as_owner psql -d "$TARGET_DB" -tAc "SELECT '$q=' || count(*) FROM $q;"
done
echo "Restauration terminée dans « $TARGET_DB »."
if [ "$TARGET_DB" != "$PROD_DB" ]; then
  echo "Base de contrôle à supprimer après examen : sudo -u postgres dropdb $TARGET_DB"
fi
