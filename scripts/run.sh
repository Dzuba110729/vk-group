#!/usr/bin/env bash
# Запуск из любой папки без активации venv и без установленного в системе uv.
set -euo pipefail
PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$PROJECT_DIR"
if [ ! -x "$PROJECT_DIR/.venv/bin/python" ]; then
  echo "Окружение не восстановлено: см. docs/CODEX_SETUP.md" >&2
  exit 1
fi
exec "$PROJECT_DIR/.venv/bin/python" -m app.main "$@"
