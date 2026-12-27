"""
Управление конфигурацией COD-DOC.

Конфиг хранится в ~/.cod-doc/config.yaml.
Значения можно переопределить через переменные окружения COD_DOC_*.
"""

from __future__ import annotations

import os
import re
import sqlite3
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def config_dir() -> Path:
    """Каталог конфигурации; ``COD_DOC_HOME`` читается на КАЖДОМ вызове.

    ADO-068: раньше это была константа уровня модуля. ``cod_doc.config``
    импортируется на стадии коллекции тестов — то есть ДО того, как
    autouse-фикстура ``tests/conftest.py`` подменит ``COD_DOC_HOME`` на tmp.
    Путь замерзал на настоящем ``~/.cod-doc``, и ``Config.save()`` из тестов
    писал в рабочий конфиг пользователя: там оказались ``model: m``,
    ``api_key: sk-test`` и pytest-каталоги в ``projects:`` — побайтовая копия
    тестовых фикстур. Это был рецидив находки F5 (аудит 2026-07-29), закрытой
    ADO-001 за пять дней до того.
    """
    return Path(os.environ.get("COD_DOC_HOME", Path.home() / ".cod-doc"))


def config_file() -> Path:
    """Путь к ``config.yaml`` в актуальном :func:`config_dir`."""
    return config_dir() / "config.yaml"


# STB-011: cache the parsed config per file-path, keyed on (mtime, size).
# Config.load() is on the hot path (every MCP tool resolves a project through
# it); without this it re-reads + re-parses YAML on every call. The key is
# (mtime, size) so an external edit invalidates it; save() pops the entry so an
# in-process mutation is never served stale.
_LOAD_CACHE: dict[str, tuple[float, int, dict[str, object]]] = {}


def _raw_config() -> dict[str, object] | None:
    """Разобранный ``config.yaml`` из кэша (mtime, size); ``None`` — файла нет."""
    path = config_file()
    if not path.exists():
        return None
    st = path.stat()
    key = str(path)
    cached = _LOAD_CACHE.get(key)
    if cached is not None and cached[0] == st.st_mtime and cached[1] == st.st_size:
        return cached[2]
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    _LOAD_CACHE[key] = (st.st_mtime, st.st_size, data)
    return data


_SCP_GIT_URL = re.compile(r"^git@(?P<host>[^:/]+):(?P<path>.+)$")
_REPO_WEB_URL = re.compile(r"^https?://[A-Za-z0-9.-]+(?::[0-9]+)?/[\w.~-]+(?:/[\w.~-]+)*$")


def normalize_repo_url(url: str) -> str:
    """Веб-адрес репозитория из того, что выдаёт `git remote get-url` (ADO-148).

    `git@github.com:o/r.git` и `https://github.com/o/r.git/` → `https://github.com/o/r`:
    ссылки карточки клеят к нему `/commit/<sha>`, хвост `.git` их сломал бы.
    Не http(s) и не scp-форма git — ``ValueError``.
    """
    value = url.strip()
    scp = _SCP_GIT_URL.match(value)
    if scp:
        value = f"https://{scp['host']}/{scp['path']}"
    else:
        # Query и фрагмент веб-адреса (`?tab=readme`, `#readme`) к репозиторию
        # не относятся: склеенный с ними `/commit/<sha>` ушёл бы в строку
        # запроса. У scp-формы git `#`/`?` — часть пути, её не режем: такой
        # путь просто не пройдёт проверку ниже, а не потеряет хвост молча.
        value = re.split(r"[?#]", value, maxsplit=1)[0]
    value = value.rstrip("/")
    head, _, last = value.rpartition("/")
    # `.git` — суффикс клона, но не всё имя: `o/.git` остаётся как есть.
    if last.endswith(".git") and last != ".git":
        value = f"{head}/{last.removesuffix('.git')}"
    # Путь — из алфавита имён репозиториев и групп: адрес попадает в href
    # карточки, и `"`, `<`, `)` в нём делать нечего.
    if not _REPO_WEB_URL.match(value):
        raise ValueError(f"не веб-адрес репозитория: {url!r} (ожидается https://host/owner/repo)")
    return value


class ProjectMovedError(RuntimeError):
    """Проект переехал на другой узел (``moved_to``): локальной БД больше не открывать.

    Живёт здесь, а не в ``infra``: CLI ловит её на верхнем уровне, а
    ``import cod_doc.cli`` не тянет SQLAlchemy (ADO-179).
    """

    def __init__(self, name: str, moved_to: str) -> None:
        self.name = name
        self.moved_to = moved_to
        super().__init__(
            f"проект {name!r} переехал на {moved_to}: работайте через MCP cod-doc этого узла. "
            "Локальная БД — только откат и не обновляется; вернуть её — убрать moved_to "
            "у проекта в ~/.cod-doc/config.yaml."
        )


class ProjectEntry(BaseSettings):
    """Запись о проекте в реестре."""

    model_config = SettingsConfigDict(extra="allow")

    name: str
    path: str
    master_md: str = "MASTER.md"
    auto_commit: bool = False
    enabled: bool = True
    #: Встроенный агент и его тик рутин для этого проекта. Выключен, как и
    #: ``Config.agent_enabled``: включают его явно (DEBT-036).
    daemon_enabled: bool = False
    db_url: str | None = None
    #: ACU-005 (RFC 28 §3.10 п.4): ночной прогон куратора пишет в БД сам.
    #: Выключено — рутина `curator_sweep` считает тот же план и ничего не пишет.
    curator_auto: bool = False
    #: Выгрузка проекций в клон куратора с пушем ветки `curator/sync` и draft
    #: PR. Отдельный флаг: это исходящее действие, а не запись в свою БД.
    curator_sync: bool = False
    #: ACU-012 (RFC 28 §3.10 п.4): LLM-предлагатели прогона (ссылки, раскладка).
    #: Фрагменты документов уходят в облачную модель — включается явно.
    curator_llm: bool = False
    #: Проект переехал на другой узел — URL его MCP. Локальные поверхности (CLI,
    #: MCP, веб) отказываются открывать БД проекта (``ProjectMovedError``), а
    #: обходы реестра (``update``, рутины, веб, куратор) его пропускают: правки
    #: в отставшую копию молча разошлись бы с узлом.
    moved_to: str | None = None
    #: ADO-148: веб-адрес git-репозитория проекта (GitHub/GitLab) —
    #: `https://github.com/<owner>/<repo>`. Из него карточка done-задачи строит
    #: ссылки на коммит закрытия, PR и файлы. В реестре, а не из `git remote`:
    #: на узле (Гермес) каталог проекта — снапшот, а не клон. Задаёт
    #: `cod-doc project repo-url`.
    repo_url: str | None = None

    @property
    def root(self) -> Path:
        return Path(self.path).expanduser().resolve()

    @property
    def cod_doc_dir(self) -> Path:
        return self.root / ".cod-doc"

    @property
    def master_path(self) -> Path:
        return self.root / self.master_md


SECRET_FIELDS: tuple[str, ...] = (
    "api_key",
    "anthropic_api_key",
    "embedding_api_key",
    "oidc_client_secret",
)
"""Поля-секреты. Единый список: `GET /api/config` отдаёт конфиг целиком, и
забытое здесь поле утекает наружу (ADO-096 добавил второй ключ — эмбеддера)."""


class PrivacySettings(BaseModel):
    """Приватность перед LLM (RFC 37 §15.4). Не секреты — в ``SECRET_FIELDS`` не входят."""

    mask: list[str] = Field(default_factory=list, description="Доп. регулярные выражения масок")
    ignore: dict[str, list[str]] = Field(
        default_factory=dict, description="Слаг проекта → шаблоны llm-ignore"
    )


class AssistBudget(BaseModel):
    """Лимиты токенов ассистента (RFC 37 §15.3)."""

    tokens_per_turn: int = 100_000
    tokens_per_day: int = 2_000_000
    tokens_per_member_day: int = 1_000_000  # writer и выше
    tokens_per_member_day_weak: int = 300_000  # reader / responder
    reserve: int = 4_000


class AssistRetention(BaseModel):
    steps_days: int = 30
    abandoned_days: int = 7
    project_lens_days: int = 90
    idle_close_hours: int = 24


class AssistSettings(BaseModel):
    """Настройки ассистента страницы узла (RFC 37 §13.3)."""

    max_access_level: Literal["off", "read", "draft"] = "draft"
    max_steps: int = 8
    max_clarify: int = 1
    history_turns: int = 6
    read_tokens: int = 4_000
    # Потолки ответа ярусов; режет и остаток лимита хода. С запасом под рассуждения:
    # glm-5.3/minimax-m3.1 рассуждают и на "minimal", 1024/4096 обрывались (finish_reason=length).
    lite_max_tokens: int = 4_096
    main_max_tokens: int = 8_192
    # Уровень рассуждений ярусов хода: off | minimal | low | medium | high. "off" шлюз сам
    # поднимает до "minimal" у моделей, где рассуждения обязательны. Рассуждения тратят тот же
    # потолок ответа — поднимая уровень, поднимай и *_max_tokens.
    main_reasoning: Literal["off", "minimal", "low", "medium", "high"] = "off"
    lite_reasoning: Literal["off", "minimal", "low", "medium", "high"] = "off"
    max_pending: int = 10
    proposal_ttl_hours: int = 48  # срок жизни предложения ассистента (RFC 37 §22, PQ-8)
    call_timeout_s: float = 90.0
    turn_deadline_s: float = 300.0
    heartbeat_stale_s: float = 120.0
    # ASI-082: блоки финального ответа потоком в панель (SSE, ASI-083); включает владелец узла.
    stream: bool = False
    budget: AssistBudget = Field(default_factory=AssistBudget)
    retention: AssistRetention = Field(default_factory=AssistRetention)


class Config(BaseSettings):
    """Глобальная конфигурация COD-DOC."""

    # ADO-068: env_file здесь НЕ указан — путь к нему зависит от COD_DOC_HOME,
    # а model_config вычисляется при создании класса, то есть на импорте.
    # Подставляется в __init__ через _env_file, уже по актуальному окружению.
    model_config = SettingsConfigDict(
        env_prefix="COD_DOC_",
        env_file_encoding="utf-8",
        extra="allow",
    )

    def __init__(self, **values: object) -> None:
        """Резолвит ``.env`` в момент создания объекта, а не на импорте модуля."""
        values.setdefault("_env_file", str(config_dir() / ".env"))
        # pydantic сам проверяет значения; сигнатура родителя знает только ключи ``_env_*``
        super().__init__(**values)  # type: ignore[arg-type]

    privacy: PrivacySettings = Field(default_factory=PrivacySettings)
    assist: AssistSettings = Field(default_factory=AssistSettings)

    # LLM adapter selection (PCA-302, proposal 10).
    # Built-in choices: "openai_compat" (default) | "anthropic" | "mock"
    # External adapters: register in ~/.cod-doc/adapters.json
    llm_adapter: str = Field(
        default="openai_compat",
        description="LLM adapter name (openai_compat | anthropic | mock | custom)",
    )

    # OpenRouter / OpenAI-compat backend
    api_key: str = Field(default="", description="OpenRouter API key")
    base_url: str = Field(
        default="https://openrouter.ai/api/v1",
        description="LLM API base URL (OpenAI-compatible)",
    )
    model: str = Field(
        default="anthropic/claude-sonnet-4-6",
        description="Модель (OpenRouter model ID)",
    )
    # Optional dedicated Anthropic API key (for the 'anthropic' adapter).
    # Falls back to api_key when absent.
    anthropic_api_key: str = Field(
        default="",
        description="Anthropic API key (for llm_adapter='anthropic')",
    )
    lite_model: str = Field(
        default="",
        description=(
            "Fast / cheap model for UI autocomplete (doc suggest, quick fills). "
            "Falls back to `model` when empty."
        ),
    )
    max_tokens: int = Field(default=8192)
    doc_max_tokens_heavy: int = Field(
        default=64_000,
        description=(
            "Max output tokens for deep technical docs (architecture, module-spec, "
            "module-subdoc). Modern models like Deepseek V3 / Claude Sonnet handle 64K+."
        ),
    )
    doc_max_tokens_default: int = Field(
        default=16_000,
        description=(
            "Max output tokens for all other doc types (vision, guide, standard, "
            "decision, etc.). 16K covers a thorough multi-section doc."
        ),
    )
    max_context_tokens: int = Field(
        default=100_000,
        description=(
            "Soft cap on input context tokens per task (approx len/4). "
            "Blocks exceeding the budget are skipped with a marker."
        ),
    )

    # Агент
    auto_commit: bool = Field(default=False, description="Авто-коммит после задачи")
    agent_enabled: bool = Field(
        default=False,
        description="Встроенный автономный агент (legacy); выключен, пока его не включат (DEBT-036)",
    )
    max_iterations: int = Field(default=50, description="Макс. шагов за одну задачу")
    agent_interval: int = Field(
        default=60, description="Интервал опроса задач (сек) в daemon-режиме"
    )

    # ChromaDB / Embeddings
    # ADO-068: default_factory, а не default — иначе путь замерзает на импорте.
    chroma_path: str = Field(default_factory=lambda: str(config_dir() / "chroma"))
    embedding_backend: str = Field(
        default="openai",
        description=(
            "Провайдер эмбеддингов (ADO-071, независим от llm_adapter): "
            "'openai' — generic OpenAI-совместимый /embeddings (по умолчанию); "
            "'openrouter' — OpenRouter со своим ключом и поддержкой dimensions; "
            "'local' — sentence-transformers через torch (без ключа, требует "
            "extra embeddings-local); 'mock' — детерминированный, для тестов."
        ),
    )
    # ADO-071: у эмбеддера свои реквизиты. Пустые поля означают «как раньше»
    # (для backend='openai' подставляются общие api_key/base_url), но
    # backend='openrouter' ключ у LLM НЕ наследует — это разные ключи.
    embedding_api_key: str = Field(
        default="",
        description="Выделенный ключ эмбеддера. Обязателен для backend='openrouter'.",
    )
    embedding_base_url: str = Field(
        default="",
        description=(
            "Выделенный endpoint эмбеддера. Пусто → base_url для 'openai' и "
            "https://openrouter.ai/api/v1 для 'openrouter'."
        ),
    )
    embedding_dimensions: int | None = Field(
        default=None,
        description=(
            "Размерность вектора (Matryoshka-обрезка на стороне провайдера). "
            "Пусто → нативная размерность модели. Смена значения делает "
            "существующую коллекцию несовместимой: нужен 'cod-doc embed reset'."
        ),
    )
    embedding_batch_size: int = Field(
        default=128,
        description="Сколько документов уходит в один запрос эмбеддера.",
    )
    embedding_model: str = Field(
        default="openai/text-embedding-ada-002",
        description=(
            "Embeddings model slug. For 'openai' backend: OpenRouter/OpenAI route "
            "(e.g. 'openai/text-embedding-ada-002'). For 'local' backend: a "
            "sentence-transformers model name (e.g. 'all-MiniLM-L6-v2')."
        ),
    )

    # Проекты
    projects: list[dict[str, object]] = Field(default_factory=list)

    # API-сервер
    # SYM-003: loopback по умолчанию — auth нет, а POST /settings пишет
    # LLM-ключ. Осознанный opt-out: --host флаг, COD_DOC_BIND (см.
    # cli/cmd_serve.py) или COD_DOC_API_HOST (pydantic env, env_prefix выше).
    api_host: str = Field(default="127.0.0.1")
    api_port: int = Field(default=8765)
    # RFC 29 §3.8 (CLO-034): хранилище доступа сервера — actor, api_token,
    # project_member. Пусто — ``$COD_DOC_HOME/access.db``. Пока его нет,
    # Bearer-гейт выключен (CLO-036); создаёт его ``cod-doc access init``.
    access_db_url: str = Field(default="")
    # RFC 29 §3.5 (CLO-035): каталог объектов умного remote этого сервера
    # (``/api/sync/v1``). Пусто — ``$COD_DOC_HOME/remotes``.
    sync_remote_root: str = Field(default="")
    # OIDC веб-логина (миграция 0056): вход в веб через внешний провайдер
    # (Pocket ID, пасскей). ``oidc_issuer`` пуст — фича выключена, веб как
    # раньше. redirect_uri — полный URL колбэка, известный провайдеру:
    # за прокси (Caddy) схема запроса внутри — http, из request её не собрать.
    oidc_issuer: str = Field(default="")
    oidc_client_id: str = Field(default="")
    oidc_client_secret: str = Field(default="")
    oidc_redirect_uri: str = Field(default="")

    @field_validator("api_key", "embedding_api_key", mode="before")
    @classmethod
    def _strip(cls, v: str) -> str:
        return str(v).strip()

    @field_validator("embedding_backend", mode="before")
    @classmethod
    def _normalize_embedding_backend(cls, v: str) -> str:
        """Неизвестный бэкенд — структурная ошибка, а не тихий фолбэк.

        Сообщение обязано называть файл: ``Config.load()`` не обёрнут в try,
        поэтому опечатка в YAML делает фатальной любую команду.
        """
        from cod_doc.core.embeddings.registry import list_embedding_adapters

        value = str(v).strip().lower() or "openai"
        # Список берём из реестра, а не из константы: внешний адаптер из
        # ~/.cod-doc/embeddings.json — легальное значение.
        allowed = list_embedding_adapters()
        if value not in allowed:
            raise ValueError(
                f"embedding_backend={v!r} в {config_file()}; допустимые значения: "
                f"{', '.join(allowed)} "
                "(внешние адаптеры регистрируются в ~/.cod-doc/embeddings.json)"
            )
        return value

    # ── Persistence ──────────────────────────────────────────────────────────

    @classmethod
    def load(cls) -> Config:
        """Загрузить конфиг из файла (или вернуть дефолтный).

        STB-011: the parsed YAML is cached per config-file path and invalidated
        by (mtime, size), so hot callers don't re-read+parse on every call. A
        fresh ``Config`` is still constructed each call, so callers never share
        a mutable instance.
        """
        data = _raw_config()
        return cls() if data is None else cls(**data)

    @staticmethod
    def project_repo_url(name: str) -> str | None:
        """``repo_url`` проекта прямо из ``config.yaml`` (ADO-148).

        Веб-сервер держит конфиг, прочитанный на старте, а `cod-doc project
        repo-url` пишет файл, пока сервер работает (на узле — из того же
        контейнера). Чтение из кэша разбора (mtime, size) видит правку без
        рестарта и стоит одного ``stat``.
        """
        projects = (_raw_config() or {}).get("projects")
        for project in projects if isinstance(projects, list) else []:
            if isinstance(project, dict) and project.get("name") == name:
                value = project.get("repo_url")
                return value if isinstance(value, str) and value else None
        return None

    @staticmethod
    def has_project_remotes(name: str) -> bool:
        """У проекта в ``config.yaml`` есть ``remotes`` (RFC 29 §10.12).

        Без конструирования ``Config``: генераторы ID зовут это на каждую
        выдачу (CLO-030), а сборка pydantic-settings читает окружение и
        ``.env`` заново — разобранного YAML из кэша STB-011 хватает.
        """
        projects = (_raw_config() or {}).get("projects")
        for project in projects if isinstance(projects, list) else []:
            if isinstance(project, dict) and project.get("name") == name:
                remotes = project.get("remotes")
                return isinstance(remotes, dict) and any(
                    isinstance(spec, dict) for spec in remotes.values()
                )
        return False

    @classmethod
    def clear_cache(cls) -> None:
        """Drop the parsed-config cache (STB-011) — mainly for tests."""
        _LOAD_CACHE.clear()

    def save(self) -> None:
        """Сохранить конфиг в файл."""
        path = config_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        data = self.model_dump()
        path.write_text(yaml.dump(data, allow_unicode=True, default_flow_style=False))
        _LOAD_CACHE.pop(str(path), None)  # STB-011: invalidate stale parse

    # ── Projects ─────────────────────────────────────────────────────────────

    def get_project(self, name: str) -> ProjectEntry | None:
        for p in self.projects:
            if p.get("name") == name:
                return ProjectEntry.model_validate(p)
        return _discover_workspace_project(name)

    def discover_workspace_projects(self) -> list[ProjectEntry]:
        """Return DB-registered projects from the nearest workspace DB.

        This is intentionally read-only: it lets CLI/API commands launched from
        a repo recover when the global ``~/.cod-doc/config.yaml`` registry is
        stale, without mutating the user's personal config.
        """
        return _discover_workspace_projects()

    def add_project(self, entry: ProjectEntry) -> None:
        self.projects = [p for p in self.projects if p.get("name") != entry.name]
        self.projects.append(entry.model_dump())
        self.save()

    def remove_project(self, name: str) -> bool:
        before = len(self.projects)
        self.projects = [p for p in self.projects if p.get("name") != name]
        if len(self.projects) < before:
            self.save()
            return True
        return False

    def set_project_daemon_enabled(self, name: str, enabled: bool) -> ProjectEntry:
        """Persist ``daemon_enabled`` for a registry project (ADO-110).

        Discovered-only workspace projects are not in ``config.yaml`` and
        cannot be paused this way — the caller should 404/400.
        """
        for project in self.projects:
            if project.get("name") == name:
                project["daemon_enabled"] = enabled
                self.save()
                return ProjectEntry.model_validate(project)
        raise KeyError(name)

    def set_project_repo_url(self, name: str, url: str | None) -> ProjectEntry:
        """Записать ``repo_url`` проекта (ADO-148); ``None`` — убрать.

        Адрес нормализуется (`normalize_repo_url`); проекта нет в
        ``config.yaml`` — ``KeyError``, адрес не веб-репозиторий — ``ValueError``.
        """
        value = normalize_repo_url(url) if url else None
        for project in self.projects:
            if project.get("name") == name:
                project["repo_url"] = value
                self.save()
                return ProjectEntry.model_validate(project)
        raise KeyError(name)

    def project_remotes(self, name: str) -> dict[str, dict[str, str]]:
        """``remotes`` проекта из реестра (RFC 29 §10.12): ``{имя: {url, kind}}``.

        Ключ живёт в ``extra`` записи (``ProjectEntry`` — ``extra="allow"``),
        а не полем модели: поле с дефолтом ``{}`` дописало бы ``remotes: {}``
        к каждому проекту при любом ``save``. Битая запись (не словарь)
        пропускается.
        """
        for project in self.projects:
            if project.get("name") == name:
                raw = project.get("remotes")
                if not isinstance(raw, dict):
                    return {}
                return {
                    str(k): {str(f): str(v) for f, v in spec.items()}
                    for k, spec in raw.items()
                    if isinstance(spec, dict)
                }
        raise KeyError(name)

    def set_project_remote(self, name: str, remote: str, spec: dict[str, str]) -> None:
        """Записать remote проекта; проекта нет в ``config.yaml`` — ``KeyError``."""
        for project in self.projects:
            if project.get("name") == name:
                remotes = project.get("remotes")
                remotes = dict(remotes) if isinstance(remotes, dict) else {}
                remotes[remote] = dict(spec)
                project["remotes"] = remotes
                self.save()
                return
        raise KeyError(name)

    def remove_project_remote(self, name: str, remote: str) -> bool:
        """Удалить remote проекта; ``False`` — такого remote не было."""
        for project in self.projects:
            if project.get("name") == name:
                remotes = project.get("remotes")
                if not isinstance(remotes, dict) or remote not in remotes:
                    return False
                remotes = {k: v for k, v in remotes.items() if k != remote}
                if remotes:
                    project["remotes"] = remotes
                else:
                    project.pop("remotes", None)
                self.save()
                return True
        raise KeyError(name)

    def list_projects(self, *, include_moved: bool = False) -> list[ProjectEntry]:
        """Проекты реестра (+ workspace); переехавшие (``moved_to``) — только по просьбе."""
        projects = [ProjectEntry.model_validate(p) for p in self.projects]
        if not include_moved:
            projects = [p for p in projects if not p.moved_to]
        seen = {p.name for p in projects}
        for entry in self.discover_workspace_projects():
            if entry.name not in seen:
                projects.append(entry)
                seen.add(entry.name)
        return projects

    # ── Validation ───────────────────────────────────────────────────────────

    @property
    def is_configured(self) -> bool:
        return bool(self.api_key)

    _HEAVY_DOC_TYPES = frozenset({"architecture", "module-spec", "module-subdoc"})

    def doc_token_budget(self, doc_type: str) -> int:
        """Output token budget for the given doc type.

        Architecture / module-spec / module-subdoc → ``doc_max_tokens_heavy``;
        everything else → ``doc_max_tokens_default``.
        """
        return (
            self.doc_max_tokens_heavy
            if doc_type in self._HEAVY_DOC_TYPES
            else self.doc_max_tokens_default
        )


def _nearest_workspace_db(start: Path | None = None) -> Path | None:
    """Find the closest ``.cod-doc/state.db`` from cwd upward."""
    cur = (start or Path.cwd()).resolve()
    for parent in (cur, *cur.parents):
        db_path = parent / ".cod-doc" / "state.db"
        if db_path.exists():
            return db_path
    return None


def _entry_from_project_row(slug: str, root_path: str) -> ProjectEntry | None:
    if not slug or not root_path:
        return None
    root = Path(root_path).expanduser().resolve()
    return ProjectEntry(name=slug, path=str(root), master_md="MASTER.md")


def _read_workspace_project_rows(db_path: Path) -> list[tuple[str, str]]:
    try:
        with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True) as conn:
            return [
                (str(slug), str(root_path))
                for slug, root_path in conn.execute(
                    "select slug, root_path from project order by slug"
                ).fetchall()
            ]
    except sqlite3.Error:
        return []


def _discover_workspace_projects(start: Path | None = None) -> list[ProjectEntry]:
    db_path = _nearest_workspace_db(start)
    if db_path is None:
        return []
    entries: list[ProjectEntry] = []
    for slug, root_path in _read_workspace_project_rows(db_path):
        entry = _entry_from_project_row(slug, root_path)
        if entry is not None:
            entries.append(entry)
    return entries


def _discover_workspace_project(name: str) -> ProjectEntry | None:
    for entry in _discover_workspace_projects():
        if entry.name == name:
            return entry
    return None
