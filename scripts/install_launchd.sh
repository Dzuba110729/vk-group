#!/usr/bin/env bash
# Установка LaunchAgent'ов ru.vkgroup.bot и ru.vkgroup.plan.
#   scripts/install_launchd.sh --dry-run      показать plist и команды, ничего не менять
#   scripts/install_launchd.sh                установить (идемпотентно)
#   scripts/install_launchd.sh --only bot     только один агент (bot | plan)
#   scripts/install_launchd.sh --no-catch-up  plan не запускается при загрузке/входе в систему
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
AGENTS_DIR="$HOME/Library/LaunchAgents"
DRY=0; ONLY=""; NOCATCH=""
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY=1 ;;
    --only) ONLY="${2:?bot|plan}"; shift ;;
    --no-catch-up) NOCATCH="--no-catch-up" ;;
    -h|--help) sed -n '2,7p' "$0"; exit 0 ;;
    *) echo "неизвестный аргумент: $1" >&2; exit 2 ;;
  esac
  shift
done

UV="$ROOT/.tools/bin/uv"
[ -x "$UV" ] || UV="$(command -v uv || true)"
[ -x "${UV:-}" ] || UV="$HOME/.local/bin/uv"
[ -x "$UV" ] || { echo "uv не найден (ожидается ~/.local/bin/uv)" >&2; exit 1; }
export UV_CACHE_DIR="$ROOT/.tools/cache"
export UV_PYTHON_INSTALL_DIR="$ROOT/.tools/python"
LOG_DIR="$("$UV" run --project "$ROOT" python -m app.launchd log-dir)"
DOMAIN="gui/$(id -u)"

run() {  # печатает команду; в dry-run не выполняет
  echo "  \$ $*"
  [ "$DRY" = 1 ] || "$@"
}

[ "$DRY" = 1 ] && echo "=== DRY-RUN: ничего не будет изменено ===" || echo "=== Установка агентов launchd ==="
"$ROOT/.venv/bin/python" -m app.main doctor

install_one() {
  local kind="$1" label="ru.vkgroup.$1" plist="$AGENTS_DIR/ru.vkgroup.$1.plist" extra=""
  [ "$kind" = plan ] && extra="$NOCATCH"
  local tmp; tmp="$(mktemp)"
  "$UV" run --project "$ROOT" python -m app.launchd render "$kind" $extra > "$tmp"
  plutil -lint "$tmp" >/dev/null
  echo; echo "--- $label -> $plist"
  if [ "$DRY" = 1 ]; then
    cat "$tmp"
    echo "Команды установки:"
  fi
  if [ "$DRY" != 1 ] && [ -f "$plist" ] && cmp -s "$tmp" "$plist" \
      && launchctl print "$DOMAIN/$label" >/dev/null 2>&1; then
    echo "  уже установлен и загружен, без изменений"
  else
    run mkdir -p "$AGENTS_DIR" "$LOG_DIR" "$ROOT/logs" "$ROOT/data"
    run cp "$tmp" "$plist"
    run launchctl bootout "$DOMAIN/$label" 2>/dev/null || true
    run launchctl bootstrap "$DOMAIN" "$plist"
    run launchctl enable "$DOMAIN/$label"
  fi
  echo "Проверка:"
  echo "  \$ launchctl print $DOMAIN/$label"
  if [ "$DRY" != 1 ]; then
    launchctl print "$DOMAIN/$label" | grep -E "^\s*(state|path|program|runs|last exit code|pid) " || true
  fi
  rm -f "$tmp"
}

for kind in bot plan; do
  [ -z "$ONLY" ] || [ "$ONLY" = "$kind" ] || continue
  install_one "$kind"
done

echo
if [ "$DRY" = 1 ]; then echo "Это был dry-run. Для установки: scripts/install_launchd.sh"
else echo "Готово. Проверка: launchctl list | grep vkgroup;  uv run python -m app.main doctor"; fi
echo "Логи агентов: $LOG_DIR/ ; логи приложения: $ROOT/logs/app.log"
echo "Пробуждение Mac перед запуском: scripts/setup_wake.sh"
