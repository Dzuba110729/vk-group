#!/usr/bin/env bash
# Ничего не выполняет: печатает команды pmset, которые нужно запустить самому (нужен пароль sudo).
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
UV="$ROOT/.tools/bin/uv"
[ -x "$UV" ] || UV="$(command -v uv || echo "$HOME/.local/bin/uv")"
export UV_CACHE_DIR="$ROOT/.tools/cache"
export UV_PYTHON_INSTALL_DIR="$ROOT/.tools/python"
WAKE="$("$UV" run --project "$ROOT" python -m app.launchd wake-time 2>/dev/null || echo "05:20:00")"

cat <<TXT
Пробуждение Mac перед ежедневным планированием (plan_time из config/settings.yaml, минус 10 минут).

1) Поставить расписание: Mac просыпается (или включается) каждый день в $WAKE:

   sudo pmset repeat wakeorpoweron MTWRFSU $WAKE

2) Проверить:

   pmset -g sched

3) Отменить:

   sudo pmset repeat cancel

Что важно знать:
  • Mac должен быть подключён к зарядке: на батарее будильник может не сработать.
  • Выключенный Mac (Shut Down) wakeorpoweron включит сам, но FileVault до входа в учётную запись
    просит пароль, и агенты launchd не стартуют. Поэтому лучше не выключать Mac, а оставлять спать
    (или включить автоматический вход, если FileVault выключен).
  • Сам прогон plan-day запускается через «caffeinate -i» (см. launchd/ru.vkgroup.plan.plist.template):
    пока идёт генерация картинок, Mac не заснёт.
  • pmset repeat хранит одно расписание на всю систему: команда заменит ранее заданное.
TXT
