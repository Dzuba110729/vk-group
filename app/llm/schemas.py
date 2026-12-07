"""JSON-схемы ответов ИИ и функции write_post / check_post."""

from collections.abc import Mapping
from typing import Any

from app.config import GroupConfig
from app.llm.base import LLMProvider

POST_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "title": {"type": "string", "description": "Заголовок поста"},
        "text": {"type": "string", "description": "Полный текст поста для ВК"},
        "hashtags": {"type": "array", "items": {"type": "string"}, "description": "2-5 хэштегов"},
        "image_prompt": {"type": "string", "description": "Промпт картинки на английском"},
        "overlay_text": {"type": "string", "description": "Короткая надпись на картинку или ''"},
        "source_url": {"type": "string", "description": "URL первоисточника или ''"},
    },
    "required": ["title", "text", "hashtags", "image_prompt", "overlay_text", "source_url"],
    "additionalProperties": False,
}

CHECK_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "ok": {"type": "boolean"},
        "issues": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["ok", "issues"],
    "additionalProperties": False,
}

_JOKE_ITEM: dict[str, Any] = {
    "type": "object",
    "properties": {
        "format_id": {"type": "string", "description": "id формата: dialog | paradox | antiadvice"},
        "text": {"type": "string", "description": "Шутка целиком, 1–3 строки, без заголовка и пояснений"},
        "hashtags": {"type": "array", "items": {"type": "string"}, "description": "2-3 хэштега"},
        "overlay_text": {"type": "string", "description": "Подпись-мем на картинку, до 90 символов"},
        "image_prompt": {"type": "string", "description": "Промпт картинки на английском под ЭТУ шутку"},
    },
    "required": ["format_id", "text", "hashtags", "overlay_text", "image_prompt"],
    "additionalProperties": False,
}
JOKES_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"candidates": {"type": "array", "items": _JOKE_ITEM, "minItems": 3, "maxItems": 3}},
    "required": ["candidates"],
    "additionalProperties": False,
}
JUDGE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "index": {"type": "integer", "description": "номер лучшего кандидата (с 0)"},
        "reason": {"type": "string"},
    },
    "required": ["index", "reason"],
    "additionalProperties": False,
}

HUMOR_RULES = (
    "ФОРМАТ: шутка короткая — 1–3 строки, без заголовка, вступлений и эмодзи в тексте. Главное — неожиданный "
    "поворот в конце (панчлайн последним). ЗАПРЕЩЕНО объяснять шутку и добавлять мораль или «😄 Вот так!».\n"
    "Не копируй известные анекдоты и мемы; шутка должна быть про современный бытовой опыт, добрая, без мата, "
    "политики и обидных стереотипов.\n"
    "КАРТИНКА (image_prompt, по-английски, 1–2 предложения): ОДИН простой герой — милое животное или предмет "
    "(кот, собака, чайник, принтер, робот-пылесос, кофемашина) в простой стикерной сцене; без людей и без лиц "
    "крупным планом (генератор ломает анатомию), допустимы только маленькие далёкие силуэты. Картинка "
    "иллюстрирует именно эту шутку. Внизу кадра — пустое место под подпись. Без текста, букв и брендов."
)


def _format_block(formats: list[Any]) -> str:
    return "\n".join(f"- {f.id} — {f.name}: {f.skeleton}. Пример структуры: «{f.example}»" for f in formats)


def build_jokes_prompt(group: GroupConfig, idea: str, formats: list[Any],
                       feedback: list[str] | None = None) -> str:
    parts = [
        f"Группа ВК «{group.title}». Придумай РОВНО 3 разных кандидата шуток по теме/рубрике:\n{idea}",
        "Каждый кандидат — в РАЗНОМ формате из списка (референсы показывают структуру, не копируй их текст):\n"
        + _format_block(formats),
        HUMOR_RULES,
        f"Стиль картинки группы: {group.image_style}.",
        "source_url не нужен. Правила тона — в CLAUDE.md.",
    ]
    if feedback:
        parts.append("ПРОШЛЫЙ ВАРИАНТ ОТКЛОНЁН, учти замечания: " + "; ".join(feedback))
    return "\n\n".join(parts)


def build_judge_prompt(idea: str, candidates: list[Mapping[str, Any]]) -> str:
    lines = "\n\n".join(f"[{i}] ({c['format_id']})\n{c['text']}" for i, c in enumerate(candidates))
    return (
        f"Ты строгий редактор юмористической группы. Тема: {idea}\n\nВыбери ОДНУ лучшую шутку из кандидатов: "
        "самую смешную (неожиданный поворот, узнаваемость, лаконичность, не объясняет себя) и без рисков "
        "по CLAUDE.md (мат, политика, обидные стереотипы, медицинские советы, известный анекдот дословно). "
        "Если смешнее рискованная — бери безопасную. Верни index и короткую причину.\n\n" + lines
    )


def write_humor(group: GroupConfig, idea: str, llm: LLMProvider, formats: list[Any],
                feedback: list[str] | None = None) -> dict[str, Any]:
    """Вызов 1: 3 кандидата; вызов 2: судья выбирает лучшего. Возвращает черновик поста
    (формат POST_SCHEMA) + служебные поля _candidates/_judge."""
    from app.pipeline.guard import banned_topic

    cands = llm.generate_json(build_jokes_prompt(group, idea, formats, feedback), JOKES_SCHEMA)["candidates"]
    safe = [c for c in cands if not banned_topic("", c["text"])]
    if not safe:
        safe = cands  # дальше всё равно сработает guard в write_checked
    try:
        verdict = llm.generate_json(build_judge_prompt(idea, safe), JUDGE_SCHEMA)
        idx = int(verdict["index"])
        if not 0 <= idx < len(safe):
            raise ValueError("индекс шутки вне списка")
        best = safe[idx]
    except Exception:  # noqa: BLE001 — судья необязателен
        verdict, idx, best = {"index": 0, "reason": "судья недоступен"}, 0, safe[0]
    return {
        "title": "", "text": best["text"].strip(), "hashtags": best["hashtags"],
        "image_prompt": best["image_prompt"], "overlay_text": best["overlay_text"], "source_url": "",
        "_candidates": [c["text"] for c in cands], "_judge": {**verdict, "index": idx},
        "_format": best["format_id"],
    }


_KIND_TASK = {
    "news": "Напиши новостной пост по источнику ниже.",
    "humor": "Придумай короткий добрый юмористический пост (своя шутка, не известный анекдот).",
    "cards": "Придумай текст открытки-поздравления (короткий, тёплый).",
}


def _src(item: Mapping[str, Any], *keys: str) -> str:
    for k in keys:
        if item.get(k):
            return str(item[k])
    return ""


def build_post_prompt(group: GroupConfig, source_item: Mapping[str, Any] | None = None,
                      feedback: list[str] | None = None, illustration: bool = False) -> str:
    parts = [
        f"Группа ВК: «{group.title}». Тематика: {group.topic}.",
        _KIND_TASK[group.kind],
        f"Стиль картинки: {group.image_style}. Правила — в CLAUDE.md.",
    ]
    if group.editorial_rules:
        parts.append("ПРАВИЛА ЭТОЙ ГРУППЫ: " + group.editorial_rules)
    if group.kind == "news" and source_item:
        url = _src(source_item, "url", "link")
        parts.append(
            "ИСТОЧНИК (используй только эти факты):\n"
            f"Заголовок: {_src(source_item, 'title')}\n"
            f"Текст: {_src(source_item, 'summary', 'text', 'description')}\n"
            f"URL: {url}"
        )
        parts.append("В конце text добавь строку «Источник: <URL>» и заполни source_url.")
        parts.append(f"Дата источника: {source_item.get('published_at', 'неизвестна')}.")
        if source_item.get("archival"):
            parts.append("Это резервный материал: старый источник или дата неизвестна. Напиши "
                         "познавательный разбор по его фактам. Не выдавай его за сегодняшнюю новость: "
                         "не пиши «сегодня», «только что», «недавно». Сохраняй исторический контекст; "
                         "прежние планы и прогнозы не выдавай за нынешние факты.")
    elif group.kind == "news":
        raise ValueError("для kind=news нужен source_item")
    else:
        extra = _src(source_item or {}, "idea", "title")
        if extra:
            parts.append(f"Тема/повод: {extra}")
        parts.append("source_url оставь пустым.")
    if group.kind == "news":
        parts.append("overlay_text оставь пустым. Поле text — не длиннее 750 символов (без хэштегов и "
                     "строки «Источник»); прямых цитат в кавычках не приводи — пересказывай своими словами.")
    else:
        parts.append("overlay_text — короткая надпись на картинку (до ~100 символов).")
    if illustration:
        parts.append(
            "Фото к новости нет, будет сгенерирована УСЛОВНАЯ иллюстрация БЕЗ автомобилей в кадре. image_prompt — "
            "абстрактный фон без машин, марок и логотипов (например: «empty coastal road at sunset, no cars»; "
            "«city skyline at dusk»; «unbranded electric charging station»). В тексте НЕ утверждай и не "
            "намекай, что на картинке именно эта модель."
        )
    if feedback:
        parts.append("ПРОШЛЫЙ ВАРИАНТ ОТКЛОНЁН, исправь замечания: " + "; ".join(feedback))
    return "\n\n".join(parts)


def write_post(group: GroupConfig, source_item: Mapping[str, Any] | None = None,
               llm: LLMProvider | None = None,
               feedback: list[str] | None = None, illustration: bool = False) -> dict[str, Any]:
    if llm is None:
        from app.llm.factory import get_llm
        llm = get_llm(group)
    if group.kind == "humor":
        from app.sources.ideas import load_formats
        idea = _src(source_item or {}, "idea", "title") or group.topic
        return write_humor(group, idea, llm, load_formats(), feedback)
    return llm.generate_json(build_post_prompt(group, source_item, feedback, illustration), POST_SCHEMA)


def check_post(post: Mapping[str, Any], source_item: Mapping[str, Any] | None = None,
               llm: LLMProvider | None = None, *, kind: str | None = None,
               editorial_rules: str = "") -> dict[str, Any]:
    """Самопроверка: правила CLAUDE.md и (для новостей) соответствие фактам источника."""
    if llm is None:
        from app.llm.factory import get_llm
        llm = get_llm()
    humor = kind == "humor" or (kind is None and not post.get("title")
                                and not (source_item or {}).get("url"))
    prompt = (
        "Проверь пост ВК по правилам из CLAUDE.md: запреты, нет выдуманных фактов, "
        "есть «Источник: URL» для новости, промпт картинки на английском без текста/брендов. "
        "Длину НЕ оценивай (её проверяет код).\n"
        + ("Это ЮМОР: короткий формат 1–3 строки — норма; эмодзи, заголовок и точный формат из подсказки "
           "темы НЕ обязательны; проверяй только запреты, обидные стереотипы и известные анекдоты.\n"
           if humor else "")
        + f"ПОСТ: { {k: v for k, v in post.items() if not k.startswith('_')} }\n"
    )
    if source_item and (kind == "news" or (kind is None and source_item.get("url"))):
        prompt += f"ИСТОЧНИК: {dict(source_item)}\nСверь факты поста с источником.\n"
        if source_item.get("archival"):
            prompt += ("Это старый источник или дата неизвестна: отклони текст, если он выдаёт "
                       "давнее событие за свежую новость или прежние планы за нынешние факты.\n")
    if kind == "cards" and source_item:
        prompt += f"ПОВОД: {dict(source_item)}\nТекст и overlay_text должны соответствовать поводу.\n"
    if editorial_rules:
        prompt += f"Отдельно проверь ПРАВИЛА ЭТОЙ ГРУППЫ: {editorial_rules}\n"
    prompt += "ok=true только если замечаний нет; иначе перечисли issues."
    return llm.generate_json(prompt, CHECK_SCHEMA)
