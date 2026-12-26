"""Global config — view + save."""

from __future__ import annotations

from dataclasses import asdict
from typing import TypedDict

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from cod_doc.api.deps import get_config
from cod_doc.api.web.templates_env import templates
from cod_doc.core.embeddings.catalog import PRESETS as EMBEDDING_PRESETS
from cod_doc.core.embeddings.registry import list_embedding_adapters
from cod_doc.core.embeddings.settings import DEFAULT_BATCH_SIZE
from cod_doc.services import model_catalog, model_catalog_live

from ._helpers import _masked_api_key, ensure_loopback_client

router = APIRouter()


class _ModelLists(TypedDict):
    main: list[dict[str, object]]
    lite: list[dict[str, object]]
    fetched: str
    total: int


def _model_lists(
    provider: model_catalog.ChatProvider, snapshot: model_catalog_live.Snapshot | None
) -> _ModelLists:
    """Списки выпадашек провайдера — одни и те же для шаблона и для JSON обновления."""
    return {
        "main": [asdict(g) for g in model_catalog_live.groups(provider, snapshot)],
        "lite": [asdict(g) for g in model_catalog_live.groups(provider, snapshot, lite=True)],
        # дата в UTC: время суток для «насколько список старый» не нужно
        "fetched": snapshot.fetched_at[:10] if snapshot else "",
        "total": len(snapshot.models) if snapshot else 0,
    }


@router.get("/settings", response_class=HTMLResponse)
def settings_show(request: Request) -> HTMLResponse:
    cfg = get_config()
    provider = model_catalog.matching_provider(cfg.base_url)
    bundle = (
        model_catalog.matching_bundle(cfg.model, cfg.lite_model)
        if provider.allows_bundles
        else None
    )
    # Custom хранит список по своему адресу, остальные — по адресу из каталога.
    snapshots = {
        p.provider_id: model_catalog_live.load(p.base_url or cfg.base_url)
        for p in model_catalog.PROVIDERS
        if p.base_url or p is provider
    }
    model_lists = {
        p.provider_id: _model_lists(p, snapshots.get(p.provider_id))
        for p in model_catalog.PROVIDERS
    }
    snapshot = snapshots.get(provider.provider_id)
    main_ids, lite_ids = (
        {
            m.model_id
            for g in model_catalog_live.groups(provider, snapshot, lite=lite)
            for m in g.models
        }
        for lite in (False, True)
    )
    gone = [m for m in (cfg.model, cfg.lite_model) if m and snapshot and not snapshot.has(m)]
    embedding_presets = [
        {
            "model_id": preset.model_id,
            "label": preset.label,
            "notes": preset.notes,
            "backends": ",".join(preset.backends),
            "dimensions": preset.dimensions or "",
            "recommended": preset.recommended,
            "visible": cfg.embedding_backend in preset.backends,
            "selected": (
                cfg.embedding_backend in preset.backends and preset.model_id == cfg.embedding_model
            ),
        }
        for preset in EMBEDDING_PRESETS
    ]
    return templates.TemplateResponse(
        request,
        "settings.html",
        {
            "config": {
                "api_key_masked": _masked_api_key(cfg.api_key),
                "api_key_set": bool(cfg.api_key),
                "base_url": cfg.base_url,
                "model": cfg.model,
                "max_tokens": cfg.max_tokens,
                "auto_commit": cfg.auto_commit,
                "agent_enabled": cfg.agent_enabled,
                "max_iterations": cfg.max_iterations,
                "agent_interval": cfg.agent_interval,
                "embedding_model": cfg.embedding_model,
                "embedding_backend": cfg.embedding_backend,
                "embedding_api_key_masked": _masked_api_key(cfg.embedding_api_key),
                "embedding_api_key_set": bool(cfg.embedding_api_key),
                "embedding_base_url": cfg.embedding_base_url,
                "embedding_dimensions": cfg.embedding_dimensions or "",
                "embedding_batch_size": cfg.embedding_batch_size,
                "lite_model": cfg.lite_model,
                "doc_max_tokens_heavy": cfg.doc_max_tokens_heavy,
                "doc_max_tokens_default": cfg.doc_max_tokens_default,
            },
            "families": model_catalog.FAMILIES,
            "providers": model_catalog.PROVIDERS,
            "active_provider": provider.provider_id,
            "active_family": provider.family,
            "active_key_note": provider.key_note,
            "show_provider_row": len(model_catalog.providers_in(provider.family)) > 1,
            "show_bundles": provider.allows_bundles,
            "show_api_key": provider.needs_key,
            "show_base_url": provider.provider_id == "custom",
            "model_lists": model_lists,
            "models_gone": list(dict.fromkeys(gone)),
            "model_is_custom": cfg.model not in main_ids,
            "lite_is_custom": bool(cfg.lite_model) and cfg.lite_model not in lite_ids,
            "bundles": model_catalog.BUNDLES,
            "active_bundle": bundle.bundle_id if bundle else "",
            "embedding_presets": embedding_presets,
            "embedding_is_custom": not any(row["selected"] for row in embedding_presets),
        },
    )


@router.post("/settings", response_class=HTMLResponse)
def settings_save(
    request: Request,
    api_key: str = Form(""),
    base_url: str = Form(...),
    model: str = Form(...),
    max_tokens: int = Form(...),
    auto_commit: str = Form(""),  # checkbox: "on" or absent
    agent_enabled: str = Form(""),  # checkbox: "on" or absent
    max_iterations: int = Form(...),
    agent_interval: int = Form(...),
    embedding_model: str = Form(...),
    embedding_backend: str = Form("openai"),
    embedding_api_key: str = Form(""),
    embedding_base_url: str = Form(""),
    embedding_dimensions: str = Form(""),
    embedding_batch_size: int = Form(DEFAULT_BATCH_SIZE),
    lite_model: str = Form(""),
    doc_max_tokens_heavy: int = Form(64000),
    doc_max_tokens_default: int = Form(16000),
) -> Response:
    ensure_loopback_client(request)  # SYM-003: endpoint пишет LLM-ключ
    cfg = get_config()
    # Empty api_key on POST means "leave existing untouched" — typical web UX
    # for password/secret fields. Forces an explicit "delete" by typing the
    # plain literal "-" (documented next to the field).
    if api_key == "-":
        cfg.api_key = ""
    elif api_key.strip():
        cfg.api_key = api_key.strip()
    cfg.base_url = base_url.strip()
    # Локальный Ollama ключа не имеет, а OpenAI-клиент пустой ключ не принимает.
    provider = model_catalog.matching_provider(cfg.base_url)
    if not cfg.api_key and provider.fallback_key:
        cfg.api_key = provider.fallback_key
    cfg.model = model.strip()
    cfg.max_tokens = max_tokens
    cfg.auto_commit = auto_commit == "on"
    cfg.agent_enabled = agent_enabled == "on"
    cfg.max_iterations = max_iterations
    cfg.agent_interval = agent_interval
    cfg.embedding_model = embedding_model.strip()
    backend = embedding_backend.strip().lower()
    # Нормализуем до save(): валидатор Config поднимает ValueError, а форма
    # не должна ронять сервер из-за подделанного значения.
    if backend not in list_embedding_adapters():
        backend = "openai"
    cfg.embedding_backend = backend
    # ADO-071: второй секрет живёт по тем же правилам, что api_key —
    # пусто = не трогать, "-" = удалить.
    if embedding_api_key == "-":
        cfg.embedding_api_key = ""
    elif embedding_api_key.strip():
        cfg.embedding_api_key = embedding_api_key.strip()
    cfg.embedding_base_url = embedding_base_url.strip()
    dimensions = embedding_dimensions.strip()
    cfg.embedding_dimensions = int(dimensions) if dimensions.isdigit() else None
    cfg.embedding_batch_size = max(1, embedding_batch_size)
    cfg.lite_model = lite_model.strip()
    cfg.doc_max_tokens_heavy = max(1024, doc_max_tokens_heavy)
    cfg.doc_max_tokens_default = max(1024, doc_max_tokens_default)
    cfg.save()
    return RedirectResponse(url="/settings", status_code=303)


@router.post("/settings/models/refresh")
def settings_models_refresh(
    request: Request,
    base_url: str = Form(...),
    api_key: str = Form(""),
) -> JSONResponse:
    """Забрать список моделей у провайдера; конфиг не меняется.

    Адрес и ключ — из формы, ещё не сохранённые. Без введённого ключа берётся
    сохранённый, но только если он от этого же адреса.
    """
    ensure_loopback_client(request)  # ходит по адресу из формы и может отправить ключ
    typed = api_key.strip()
    key = (
        typed
        if typed not in {"", "-"}
        else model_catalog_live.saved_key_for(get_config(), base_url)
    )
    try:
        result = model_catalog_live.refresh(base_url, key)
    except model_catalog_live.ModelListError as exc:
        return JSONResponse({"error": str(exc)}, status_code=502)
    return JSONResponse(
        {
            "provider": result.provider.provider_id,
            "added": len(result.added),
            "removed": list(result.removed),
            **_model_lists(result.provider, result.snapshot),
        }
    )
