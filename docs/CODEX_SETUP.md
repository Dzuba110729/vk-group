# Запуск через Codex и LidFly

Публичная конфигурация содержит семь тематик и начинает работу в режиме
`publisher: export`. Подготовленные тексты и изображения сохраняются в `out/`.

1. Установите зависимости через `uv sync --locked` и авторизуйте Codex CLI.
2. Скопируйте `.env.example` в `.env`. Для управления и отчётов в Telegram
   заполните `TELEGRAM_BOT_TOKEN` и `TELEGRAM_ADMIN_ID` по [инструкции](SETUP_TELEGRAM.md).
3. Проверьте окружение через `scripts/run.sh doctor`. Для пробного прогона
   используйте `scripts/run.sh plan-day --dry-run --group humor`.

## Подключение публикаций

1. Укажите ID ваших сообществ в `config/groups.yaml`. Для ненужных тематик
   установите `enabled: false`.
2. Укажите ID нужного подключения в `lidfly_connection_id` в
   `config/settings.yaml` и задайте `LIDFLY_API_KEY` локально в `.env`.
3. Выполните `scripts/run.sh lidfly-check`, чтобы проверить права на группы.
   Для автоматической публикации после проверки установите `publisher: lidfly`.
4. Для фоновой работы на Mac следуйте [инструкции macOS](AUTOSTART.md).

Рабочие настройки с вашими идентификаторами и файл `.env` храните локально.
