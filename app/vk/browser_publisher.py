"""Публикация в ВК через Claude in Chrome: `claude -p --chrome` управляет обычным Chrome пользователя.

Только штатный интерфейс сайта. Проверки на робота, вход в аккаунт и любые неожиданные экраны не
обходятся: модель обязана остановиться и вернуть needs_human=true (docs/BROWSER_PUBLISH.md)."""

import json
import logging
import random
import re
import subprocess
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from app.config import ROOT, BrowserSettings
from app.llm.base import LLMAuthError, LLMError, LLMRateLimitError, classify_error
from app.vk.publisher import (
    BrowserUnavailable,
    NeedsHuman,
    Publisher,
    PublisherError,
    RunBudgetExceeded,
)

log = logging.getLogger(__name__)

_MIN_LEAD = timedelta(minutes=5)

RESULT_SCHEMA = {
    "type": "object",
    "properties": {
        "ok": {"type": "boolean"},
        "post_url_or_id": {"type": "string"},
        "scheduled_for": {"type": "string"},
        "error": {"type": "string"},
        "needs_human": {"type": "boolean"},
        "chrome_unavailable": {"type": "boolean"},
    },
    "required": ["ok", "post_url_or_id", "scheduled_for", "error", "needs_human", "chrome_unavailable"],
    "additionalProperties": False,
}
LIST_SCHEMA = {
    "type": "object",
    "properties": {
        "ok": {"type": "boolean"},
        "items": {"type": "array", "items": {
            "type": "object",
            "properties": {"id": {"type": "string"}, "scheduled_for": {"type": "string"},
                           "text_start": {"type": "string"}},
            "required": ["id", "scheduled_for", "text_start"], "additionalProperties": False}},
        "error": {"type": "string"},
        "needs_human": {"type": "boolean"},
        "chrome_unavailable": {"type": "boolean"},
    },
    "required": ["ok", "items", "error", "needs_human", "chrome_unavailable"],
    "additionalProperties": False,
}

RULES = """\
ЖЁСТКИЕ ПРАВИЛА (важнее всего остального):
1. Работай ТОЛЬКО через инструменты mcp__claude-in-chrome__*. Сначала tabs_context_mcp, затем открой СВОЮ \
НОВУЮ вкладку (tabs_create_mcp) и работай в ней; чужие вкладки не трогай. В конце закрой свою вкладку.
2. Никогда не вызывай JS-диалоги (alert/confirm/prompt) и не используй javascript_tool для обхода интерфейса: \
только обычные клики, ввод текста и загрузка файла через file_upload.
3. Если видишь «Проверяем, что вы не робот»/challenge/капчу/любую проверку, форму входа или ввода пароля, \
запрос подтверждения, баннер блокировки или ЛЮБОЙ неожиданный экран — НЕ пытайся пройти, обойти или решить. \
Остановись, закрой свою вкладку и верни needs_human=true, ok=false, error=что именно увидел.
4. Не вводи пароли, коды, токены; не создавай аккаунтов; не принимай условий; ничего не покупай.
5. Если Chrome недоступен или инструменты расширения не отвечают — верни chrome_unavailable=true, ok=false.
6. Делай только то, что описано ниже, никаких лишних действий. Ответ — строго JSON по схеме, без пояснений."""


def _chrome_running() -> bool:
    return subprocess.run(["pgrep", "-x", "Google Chrome"], capture_output=True,
                          check=False).returncode == 0


def parse_post_id(ref: str) -> int:
    """'https://vk.ru/wall-123_456' или 'wall-123_456' → 456; голое число не доверяем (бывает мусор) → 0."""
    m = re.search(r"wall-?\d+_(\d+)", ref)
    return int(m.group(1)) if m else 0


class BrowserPublisher(Publisher):
    name = "browser"

    def __init__(self, cfg: BrowserSettings | None = None, tz: str = "Europe/Moscow", *,
                 runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
                 sleep: Callable[[float], None] = time.sleep,
                 chrome_running: Callable[[], bool] = _chrome_running,
                 rng: random.Random | None = None, cwd: Path = ROOT):
        self.cfg, self.tz = cfg or BrowserSettings(), tz
        self._run_cmd, self._sleep, self._chrome_running = runner, sleep, chrome_running
        self._rng, self._cwd = rng or random.Random(), cwd
        self.launched = 0  # сколько запусков браузера в этом прогоне (для лимита и пауз)
        self._blocked: PublisherError | None = None  # после needs_human/недоступности больше не лезем

    # ---- запуск claude ----
    def _once(self, prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
        cmd = [self.cfg.binary, "-p", prompt, "--chrome", "--output-format", "json",
               "--json-schema", json.dumps(schema, ensure_ascii=False), "--model", self.cfg.model,
               "--allowedTools", "mcp__claude-in-chrome__*", "--no-session-persistence"]
        try:
            proc = self._run_cmd(cmd, cwd=self._cwd, capture_output=True, text=True,
                                 timeout=self.cfg.timeout_sec, check=False, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired as e:
            raise LLMError(f"claude --chrome: таймаут {self.cfg.timeout_sec}с") from e
        except FileNotFoundError as e:
            raise PublisherError(f"бинарник {self.cfg.binary!r} не найден") from e
        out = (proc.stdout or "").strip()
        try:
            data = json.loads(out)
        except json.JSONDecodeError:
            msg = (proc.stderr or out or "пустой ответ").strip()[:500]
            raise classify_error(msg)(f"claude --chrome: код {proc.returncode}: {msg}") from None
        if data.get("is_error") or proc.returncode != 0:
            raise classify_error(str(data.get("result") or proc.stderr)[:500])(
                f"claude --chrome: {str(data.get('result') or proc.stderr)[:300]}")
        result = data.get("structured_output")
        if result is None:
            try:
                result = json.loads(data.get("result", ""))
            except (TypeError, json.JSONDecodeError) as e:
                raise LLMError("claude --chrome: ответ не JSON") from e
        if not isinstance(result, dict):
            raise LLMError("claude --chrome: ожидался объект")
        return result

    def _call(self, prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
        """Один «сеанс» браузера: проверки, пауза, лимит, ретраи сбоев CLI. Блок после needs_human."""
        if self._blocked:
            raise self._blocked
        if self.launched >= self.cfg.max_posts_per_run:
            raise RunBudgetExceeded(f"лимит {self.cfg.max_posts_per_run} записей за прогон")
        if not self._chrome_running():
            self._blocked = BrowserUnavailable("Chrome не запущен")
            raise self._blocked
        if self.launched:  # человеческая пауза между записями
            self._sleep(self._rng.uniform(self.cfg.pause_min_sec, self.cfg.pause_max_sec))
        self.launched += 1
        attempt = 0
        while True:
            try:
                res = self._once(prompt, schema)
                break
            except (LLMAuthError, LLMRateLimitError) as e:
                raise PublisherError(f"Claude: {e}") from e
            except LLMError as e:
                if attempt >= self.cfg.retries:
                    raise PublisherError(str(e)) from e
                attempt += 1
                log.warning("браузер: попытка %d не удалась (%s), повтор", attempt, e)
                self._sleep(10.0 * attempt)
        if res.get("needs_human"):
            self._blocked = NeedsHuman(res.get("error") or "ВК просит проверку")
            raise self._blocked
        if res.get("chrome_unavailable"):
            self._blocked = BrowserUnavailable(res.get("error") or "расширение Claude in Chrome не отвечает")
            raise self._blocked
        return res

    # ---- интерфейс Publisher ----
    def schedule_post(self, group_id: int, text: str, image_paths: list[str | Path] | None = None,
                      publish_date: datetime | None = None, *, now: datetime | None = None) -> int:
        if publish_date is None or publish_date.tzinfo is None:
            raise ValueError("publish_date обязателен и должен быть с часовым поясом")
        if publish_date < (now or datetime.now(UTC)) + _MIN_LEAD:
            raise ValueError("publish_date должна быть минимум через 5 минут от сейчас")
        paths = [str(Path(p).resolve()) for p in (image_paths or [])]
        for p in paths:
            if not Path(p).is_file():
                raise PublisherError(f"файл не найден: {p}")
        res = self._call(schedule_prompt(abs(group_id), text, paths, publish_date, self.tz),
                         RESULT_SCHEMA)
        if not res.get("ok"):
            raise PublisherError(res.get("error") or "ВК не подтвердил отложенную запись")
        return parse_post_id(res.get("post_url_or_id", ""))

    def list_scheduled(self, group_id: int) -> list[dict]:
        res = self._call(list_prompt(abs(group_id)), LIST_SCHEMA)
        if not res.get("ok"):
            raise PublisherError(res.get("error") or "не удалось прочитать «Отложенные»")
        tz = ZoneInfo(self.tz)
        out = []
        for it in res["items"]:
            try:
                ts = int(datetime.strptime(it["scheduled_for"], "%d.%m.%Y %H:%M")
                         .replace(tzinfo=tz).timestamp())
            except ValueError:
                ts = 0
            out.append({"id": parse_post_id(it["id"]), "date": ts, "text": it["text_start"]})
        return out

    def delete_post(self, group_id: int, post_id: int) -> None:
        res = self._call(delete_prompt(abs(group_id), post_id), RESULT_SCHEMA)
        if not res.get("ok"):
            raise PublisherError(res.get("error") or "запись не удалена")



def schedule_prompt(group_id: int, text: str, image_paths: list[str], when: datetime, tz: str) -> str:
    local = when.astimezone(ZoneInfo(tz))
    image = (f"Картинка (файл на диске): {image_paths[0]}\n" if image_paths else "Картинки нет.\n")
    return f"""{RULES}

ЗАДАЧА: поставить ОДНУ отложенную запись на стене сообщества ВК https://vk.ru/club{group_id} \
(стена сообщества, запись от имени сообщества).

Дата и время публикации: {local:%d.%m.%Y} {local:%H:%M} (часовой пояс {tz}, местное время пользователя).
{image}
ТЕКСТ ЗАПИСИ (между маркерами, вставь символ в символ, без изменений, переносы строк сохрани):
<<<TEXT
{text}
TEXT>>>

ШАГИ:
А. Идемпотентность: СНАЧАЛА открой https://vk.ru/club{group_id}?w=wall-{group_id}&own=1 или раздел «Отложенные» \
стены и проверь, нет ли там уже записи, начинающейся с первых 40 символов текста выше. Если есть — НЕ создавай \
новую: верни ok=true, post_url_or_id=её ссылка/id, scheduled_for=её время, и закончи.
Б. Открой https://vk.ru/club{group_id} в НОВОЙ вкладке. Нажми поле «Что у вас нового?» (создание записи).
В. Вставь текст. Если есть картинка — прикрепи её: найди скрытое поле выбора файла (read_page/find, input[type=file] \
в форме записи; кнопку-скрепку/«Фото» НЕ нажимай — откроется нативный диалог) и загрузи файл инструментом \
file_upload по пути выше. Дождись, пока миниатюра картинки появится в записи.
Г. Включи отложенную публикацию: пункт «Таймер»/«Отложенная запись»/«Опубликовать позже» (может быть под иконкой \
часов или в меню «…»). Выставь дату {local:%d.%m.%Y} и время {local:%H:%M}.
Д. Нажми «Отложить»/«Опубликовать» (в режиме таймера это ставит запись в отложенные, а не публикует сразу). \
Если кнопка говорит «Опубликовать» и таймер НЕ включён — остановись, ошибка, ничего не жми.
Е. Проверка: открой «Отложенные» стены сообщества и убедись, что запись с этим текстом и временем там есть. \
Если не видишь — ok=false.
Ж. Закрой свою вкладку и верни JSON: ok, post_url_or_id (ссылка или id записи из «Отложенных», пустая строка если \
не видно), scheduled_for (формат ДД.ММ.ГГГГ ЧЧ:ММ), error ("" если ок), needs_human, chrome_unavailable."""


def list_prompt(group_id: int) -> str:
    return f"""{RULES}

ЗАДАЧА: только ПРОЧИТАТЬ отложенные записи сообщества https://vk.ru/club{group_id} (ничего не менять). \
Открой в новой вкладке стену сообщества, перейди в «Отложенные», для каждой записи верни id (число из ссылки \
wall-{group_id}_<id> или пустая строка), scheduled_for (ДД.ММ.ГГГГ ЧЧ:ММ) и первые 60 символов текста. \
Закрой вкладку. Верни JSON: ok, items, error, needs_human, chrome_unavailable."""


def delete_prompt(group_id: int, post_id: int) -> str:
    return f"""{RULES}

ЗАДАЧА: удалить ОДНУ отложенную запись wall-{group_id}_{post_id} со стены сообщества \
https://vk.ru/club{group_id}. Открой её в новой вкладке (раздел «Отложенные»), меню «…» → «Удалить запись». \
Если записи нет — ok=true, error="уже нет". Никакие другие записи не трогай. Закрой вкладку. \
Верни JSON: ok, post_url_or_id="", scheduled_for="", error, needs_human, chrome_unavailable."""
