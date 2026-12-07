"""Загрузчик конфигов (settings.yaml, groups.yaml) с валидацией на pydantic."""

import re
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator

ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = ROOT / "config"

Provider = Literal["claude", "codex", "openai_api"]
_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


class LLMSettings(BaseModel):
    provider: Provider = "claude"
    fallback: Literal["none", "claude", "codex", "openai_api"] = "none"
    model: str = "sonnet"
    timeout_sec: int = Field(180, gt=0)
    codex_model: str = ""
    openai_model: str = "gpt-4.1-mini"
    retries: int = Field(2, ge=0)


class ImageSettings(BaseModel):
    provider: Literal["mflux", "codex"] = "codex"
    codex_model: str = ""
    model: str = "schnell"
    model_path: str = "models/flux-schnell-4bit"
    quantize: int = 4
    steps: int = Field(4, gt=0)
    width: int = Field(1024, gt=0)
    height: int = Field(1024, gt=0)
    seed_policy: Literal["random", "fixed"] = "random"
    seed: int = 42
    timeout_sec: int = Field(360, gt=0)
    text_retries: int = Field(2, ge=0)  # повторы, если на картинке нарисован текст
    final_size: int = Field(1080, gt=0)  # итоговая сторона квадрата для ВК


class ScheduleSettings(BaseModel):
    plan_ahead_hours: int = Field(48, gt=0)
    plan_time: str = "05:30"
    run_timeout_min: int = Field(90, gt=0)  # общий таймаут прогона plan-day
    timezone: str = "Europe/Moscow"

    @field_validator("plan_time")
    @classmethod
    def _check_time(cls, v: str) -> str:
        if not _TIME_RE.match(v):
            raise ValueError(f"ожидается HH:MM, получено {v!r}")
        return v


class PathSettings(BaseModel):
    db: str = "data/app.db"
    logs: str = "logs"
    out: str = "out"


class BrowserSettings(BaseModel):
    """Публикация через Claude in Chrome (`claude -p --chrome`), когда нет токена VK API."""
    model: str = "sonnet"
    timeout_sec: int = Field(420, gt=0)  # одна запись: открыть, вставить, загрузить, таймер
    retries: int = Field(1, ge=0)  # повтор при сбое CLI (безопасно: перед созданием смотрим «Отложенные»)
    pause_min_sec: int = Field(20, ge=0)  # человеческая пауза между постами
    pause_max_sec: int = Field(60, ge=0)
    max_posts_per_run: int = Field(6, gt=0)  # лимит записей за один прогон/retry
    max_attempts: int = Field(5, gt=0)  # после стольких неудач пост в очереди помечается failed
    binary: str = "claude"


class Settings(BaseModel):
    publisher: Literal["browser", "api", "export", "lidfly"] = "browser"
    lidfly_connection_id: str = ""
    browser: BrowserSettings = BrowserSettings()
    llm: LLMSettings = LLMSettings()
    images: ImageSettings = ImageSettings()
    schedule: ScheduleSettings = ScheduleSettings()
    paths: PathSettings = PathSettings()


class GroupConfig(BaseModel):
    key: str
    enabled: bool = True
    id: int = 0
    title: str
    topic: str
    kind: Literal["news", "humor", "cards"]
    sources: list[str] = []
    keywords: list[str] = []
    image_style: str = ""
    rotate_image_style: bool = False  # чередовать стиль и палитру картинок к постам
    brand_style: str = ""  # стиль аватарки/обложки (если пусто — image_style)
    slots: list[str] = Field(min_length=1)
    llm_provider: Provider | None = None
    watermark: str = ""  # водяной знак на картинке (опц.)
    use_source_photo: bool = False  # news: брать фото источника вместо генерации (риск авторских прав)
    photo_credit: str = "Фото: источник"  # подпись в тексте поста, если взято фото источника
    photo_min_side: int = Field(700, gt=0)  # минимум пикселей по меньшей стороне, иначе фото не берём
    photo_tries: int = Field(8, gt=0)  # сколько лучших новостей перебираем в поисках подходящего фото
    allow_generated_image: bool = False  # нет фото: False — пост пропускается; True — картинка без машин
    strip_brands: bool = False  # вырезать марки/модели из image_prompt (генерация путает эмблемы)
    editorial_rules: str = ""  # отдельные требования редактора и самопроверки
    require_keywords: bool = False  # не брать непрофильные новости из общей ленты
    allow_older_sources: bool = True  # свежие приоритетны; старые допустимы как резерв

    @field_validator("slots")
    @classmethod
    def _check_slots(cls, v: list[str]) -> list[str]:
        for s in v:
            if not _TIME_RE.match(s):
                raise ValueError(f"слот должен быть HH:MM, получено {s!r}")
        return v

    @model_validator(mode="after")
    def _news_needs_sources(self) -> "GroupConfig":
        if self.kind == "news" and not self.sources:
            raise ValueError(f"группа {self.key}: для kind=news нужны sources")
        return self


class GroupsFile(BaseModel):
    groups: list[GroupConfig]

    @model_validator(mode="after")
    def _unique_keys(self) -> "GroupsFile":
        keys = [g.key for g in self.groups]
        dup = {k for k in keys if keys.count(k) > 1}
        if dup:
            raise ValueError(f"повторяющиеся key групп: {sorted(dup)}")
        return self


def _read_yaml(path: Path) -> dict:
    with path.open(encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def load_settings(path: Path | None = None) -> Settings:
    return Settings.model_validate(_read_yaml(path or CONFIG_DIR / "settings.yaml"))


def load_groups(path: Path | None = None, *, include_disabled: bool = False) -> list[GroupConfig]:
    groups = GroupsFile.model_validate(_read_yaml(path or CONFIG_DIR / "groups.yaml")).groups
    return groups if include_disabled else [g for g in groups if g.enabled]
