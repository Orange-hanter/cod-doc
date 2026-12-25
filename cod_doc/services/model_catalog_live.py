"""Живой список моделей провайдера поверх ручного каталога.

``model_catalog`` — снимок, который правят руками, и он устаревает: за два с
половиной месяца из облака Ollama пропали три модели из семнадцати. Здесь список
забирается у самого провайдера (``GET <base_url>/models``) и кладётся в
``$COD_DOC_HOME/model_catalog.json``. Страница настроек и ``cod-doc models``
читают файл; сеть трогает только :func:`refresh`, то есть явная команда.

Ключ файла — адрес endpoint, а не имя провайдера: у Custom адрес произвольный.

Ручной каталог остаётся слоем суждений: какие модели рекомендованы и заметки к
ним. ``ModelInfo.tool_calls`` отсюда не обновляется — флаг поднимается замером,
а не заявлением провайдера (ASI-021).
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final
from urllib.parse import urlsplit

from pydantic import TypeAdapter

from cod_doc.config import config_dir
from cod_doc.services import model_catalog
from cod_doc.services.model_catalog import ChatProvider, ModelInfo, SourceModel, norm_base_url

if TYPE_CHECKING:
    from pathlib import Path

    from cod_doc.config import Config
    from cod_doc.domain.json_types import JsonObject, JsonValue

_TIMEOUT_S: Final = 20.0
_TOKENS_IN_MILLION: Final = 1_000_000
_TOKENS_IN_K: Final = 1000
_HTTP_UNAUTHORIZED: Final = frozenset({401, 403})
_ANTHROPIC_VERSION: Final = "2023-06-01"
_ANTHROPIC_PAGE: Final = "1000"

#: Не чат: ``/models`` вендоров отдаёт всё подряд, без признака назначения.
_NOT_CHAT: Final = re.compile(
    r"embed|whisper|tts|dall-e|image|imagen|veo|lyria|sora|moderation|realtime|"
    r"transcribe|audio|aqa|guard|rerank",
    re.IGNORECASE,
)


class ModelListError(RuntimeError):
    """Список не получен; текст готов к показу и ключа не содержит."""


@dataclass(frozen=True, slots=True)
class Snapshot:
    """Последний полученный список одного endpoint."""

    fetched_at: str
    models: tuple[SourceModel, ...]

    def has(self, model_id: str) -> bool:
        """Есть ли модель в списке; вариант OpenRouter (``:nitro``) — по основе."""
        ids = {m.model_id for m in self.models}
        return model_id in ids or ("/" in model_id and model_id.split(":", 1)[0] in ids)


@dataclass(frozen=True, slots=True)
class RefreshResult:
    """Что изменилось относительно прошлого списка (сначала — ручного каталога)."""

    provider: ChatProvider
    snapshot: Snapshot
    added: tuple[str, ...]
    removed: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ModelGroup:
    """Один ``<optgroup>``."""

    label: str
    models: tuple[SourceModel, ...]


def snapshot_path() -> Path:
    return config_dir() / "model_catalog.json"


def _read_all() -> JsonObject:
    """Содержимое файла; битый или чужой формат — как отсутствующий: это кэш."""
    try:
        data = json.loads(snapshot_path().read_text(encoding="utf-8"))
    except OSError, ValueError:
        return {}
    return data if isinstance(data, dict) else {}


_MODELS: Final = TypeAdapter(tuple[SourceModel, ...])


def load(base_url: str) -> Snapshot | None:
    """Сохранённый список endpoint или ``None``, если его не запрашивали."""
    raw = _read_all().get(norm_base_url(base_url))
    if not isinstance(raw, dict):
        return None
    try:
        return Snapshot(
            fetched_at=str(raw["fetched_at"]),
            models=_MODELS.validate_python(raw["models"]),
        )
    except KeyError, ValueError:
        return None


def _store(base_url: str, snapshot: Snapshot) -> None:
    data = _read_all()
    data[norm_base_url(base_url)] = {
        "fetched_at": snapshot.fetched_at,
        "models": [asdict(m) for m in snapshot.models],
    }
    path = snapshot_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    # Через временный файл: страница настроек может читать в этот же момент.
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".model_catalog-", suffix=".json")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, path)  # noqa: PTH105 — атомарная замена, tmp — строка из mkstemp


# ── получение ────────────────────────────────────────────────────────────────


def is_configured(cfg: Config, base_url: str) -> bool:
    """Этот ли endpoint стоит в конфиге."""
    return norm_base_url(cfg.base_url) == norm_base_url(base_url)


def saved_key_for(cfg: Config, base_url: str) -> str:
    """Сохранённый ключ, если он от этого же адреса; чужому провайдеру не отдаём."""
    return cfg.api_key if is_configured(cfg, base_url) else ""


def refresh(base_url: str, api_key: str = "") -> RefreshResult:
    """Забрать список моделей endpoint и сохранить. Сбой прошлый список не трогает."""
    url = base_url.strip().rstrip("/")
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise ModelListError("Нужен адрес вида https://host/v1.")
    provider = model_catalog.matching_provider(url)
    rows = _fetch(provider, url, api_key)
    parse = _parse_openrouter if provider.provider_id == "openrouter" else _parse_plain
    models = {m.model_id: m for row in rows if (m := parse(row)) is not None}
    if not models:
        raise ModelListError("Провайдер ответил, но чат-моделей в списке нет.")

    previous = load(url)
    before = {m.model_id for m in (previous.models if previous else provider.models)}
    snapshot = Snapshot(
        fetched_at=datetime.now(UTC).isoformat(timespec="seconds"),
        models=tuple(models[k] for k in sorted(models, key=lambda i: i.removeprefix("~"))),
    )
    _store(url, snapshot)
    return RefreshResult(
        provider=provider,
        snapshot=snapshot,
        added=tuple(sorted(models.keys() - before)),
        removed=tuple(sorted(before - models.keys())),
    )


def _fetch(provider: ChatProvider, url: str, api_key: str) -> list[JsonObject]:
    import httpx

    headers: dict[str, str] = {}
    params: dict[str, str] = {}
    if provider.provider_id == "anthropic":
        headers["anthropic-version"] = _ANTHROPIC_VERSION
        params["limit"] = _ANTHROPIC_PAGE
        if api_key:
            headers["x-api-key"] = api_key
    elif api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    try:
        response = httpx.get(f"{url}/models", headers=headers, params=params, timeout=_TIMEOUT_S)
        response.raise_for_status()
        payload = response.json()
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        if status in _HTTP_UNAUTHORIZED:
            hint = "ключ не подошёл" if api_key else "нужен ключ этого провайдера"
            raise ModelListError(f"{provider.label}: {hint} (HTTP {status}).") from exc
        raise ModelListError(f"{provider.label}: HTTP {status} на /models.") from exc
    except httpx.TimeoutException as exc:
        raise ModelListError(f"{provider.label}: нет ответа за {_TIMEOUT_S:g} с.") from exc
    # UnicodeError: ключ с кириллицей не кодируется в заголовок.
    except (httpx.HTTPError, httpx.InvalidURL, UnicodeError) as exc:
        raise ModelListError(
            f"{provider.label}: запрос не выполнен ({type(exc).__name__})."
        ) from exc
    except ValueError as exc:
        raise ModelListError(f"{provider.label}: ответ /models — не JSON.") from exc
    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise ModelListError(f"{provider.label}: в ответе /models нет списка data.")
    return [row for row in rows if isinstance(row, dict) and row.get("id")]


def _obj(value: JsonValue) -> JsonObject:
    return value if isinstance(value, dict) else {}


def _int(value: JsonValue) -> int:
    return int(value) if isinstance(value, int | float | str) and value else 0


def _parse_plain(row: JsonObject) -> SourceModel | None:
    """OpenAI-совместимая строка: кроме id полагаться не на что."""
    model_id = str(row["id"]).removeprefix("models/")  # Gemini: models/gemini-…
    if _NOT_CHAT.search(model_id):
        return None
    return SourceModel(model_id, str(row.get("display_name") or model_id))


def _parse_openrouter(row: JsonObject) -> SourceModel | None:
    """Строка OpenRouter; не чат и пакетные (``:batch``) варианты — мимо."""
    model_id = str(row["id"])
    outputs = _obj(row.get("architecture")).get("output_modalities") or ["text"]
    if outputs != ["text"] or model_id.endswith(":batch"):
        return None
    name = str(row.get("name") or model_id)
    context = _int(row.get("context_length"))
    pricing = _obj(row.get("pricing"))
    prompt = _per_million(pricing.get("prompt"))
    completion = _per_million(pricing.get("completion"))
    label = name
    if context and prompt is not None and completion is not None:
        label = ModelInfo(model_id, name, context, prompt, completion).describe()
    return SourceModel(model_id, label, _openrouter_notes(row, pricing))


def _openrouter_notes(row: JsonObject, pricing: JsonObject) -> str:
    notes: list[str] = []
    ceiling = _int(_obj(row.get("top_provider")).get("max_completion_tokens"))
    if ceiling:
        notes.append(f"Выход до {ceiling // _TOKENS_IN_K}K.")
    supported = row.get("supported_parameters")
    if not isinstance(supported, list) or "tools" not in supported:
        notes.append("Без вызова инструментов.")
    if _obj(row.get("reasoning")).get("mandatory"):
        notes.append("Рассуждения не отключаются и тратят лимит ответа.")
    if pricing.get("overrides"):
        notes.append("Цена зависит от условий, показана базовая.")
    if row.get("expiration_date"):
        notes.append(f"Снимается {row['expiration_date']}.")
    return " ".join(notes)


def _per_million(raw: object) -> float | None:
    """Цена за токен строкой → $/1M; ``-1`` у роутеров значит «переменная»."""
    try:
        value = float(str(raw))
    except ValueError:
        return None
    return round(value * _TOKENS_IN_MILLION, 4) if value >= 0 else None


# ── представление ────────────────────────────────────────────────────────────


def groups(
    provider: ChatProvider, snapshot: Snapshot | None, *, lite: bool = False
) -> tuple[ModelGroup, ...]:
    """Группы выпадающего списка: рекомендованные, затем остальное у провайдера.

    Без снимка — ручной каталог. Со снимком рекомендованные, которых провайдер
    больше не отдаёт, пропадают, а подпись (цена, контекст) берётся живая.
    """
    curated = tuple(m for m in provider.models if m.lite or not lite)
    if snapshot is None:
        return (ModelGroup(provider.label, curated),) if curated else ()
    live = {m.model_id: m for m in snapshot.models}
    top = tuple(
        # У простого /models подпись равна id — ручная читается лучше.
        replace(
            m, label=m.label if live[m.model_id].label == m.model_id else live[m.model_id].label
        )
        for m in curated
        if m.model_id in live
    )
    shown = {m.model_id for m in top}
    rest = tuple(m for m in snapshot.models if m.model_id not in shown)
    result = (
        ModelGroup(f"{provider.label} · рекомендованные", top),
        ModelGroup(f"{provider.label} · все", rest),
    )
    return tuple(g for g in result if g.models)
