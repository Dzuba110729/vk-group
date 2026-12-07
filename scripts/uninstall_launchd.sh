#!/usr/bin/env bash
# Удаление агентов ru.vkgroup.bot / ru.vkgroup.plan (чужие plist не трогает).
#   scripts/uninstall_launchd.sh [--dry-run] [--only bot|plan]
set -euo pipefail

AGENTS_DIR="$HOME/Library/LaunchAgents"
DOMAIN="gui/$(id -u)"
DRY=0; ONLY=""
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY=1 ;;
    --only) ONLY="${2:?bot|plan}"; shift ;;
    -h|--help) sed -n '2,4p' "$0"; exit 0 ;;
    *) echo "неизвестный аргумент: $1" >&2; exit 2 ;;
  esac
  shift
done

run() { echo "  \$ $*"; [ "$DRY" = 1 ] || "$@"; }

[ "$DRY" = 1 ] && echo "=== DRY-RUN ===" || echo "=== Удаление агентов launchd ==="
for kind in bot plan; do
  [ -z "$ONLY" ] || [ "$ONLY" = "$kind" ] || continue
  label="ru.vkgroup.$kind"; plist="$AGENTS_DIR/$label.plist"
  echo "--- $label"
  if launchctl print "$DOMAIN/$label" >/dev/null 2>&1; then run launchctl bootout "$DOMAIN/$label"
  else echo "  не загружен"; fi
  if [ -f "$plist" ]; then run rm "$plist"; else echo "  plist не найден"; fi
done
echo "Готово. Логи и данные проекта не тронуты. Будильник Mac отменяется отдельно: sudo pmset repeat cancel"
