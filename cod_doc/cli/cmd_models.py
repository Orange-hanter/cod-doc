"""cod-doc models — список LLM-моделей провайдера для страницы настроек."""

from __future__ import annotations

import json as json_lib
import sys
from dataclasses import asdict
from typing import TYPE_CHECKING

import click

if TYPE_CHECKING:
    from cod_doc.config import Config


@click.group()
def models() -> None:
    """Список LLM-моделей провайдера (тот же, что в веб-настройке)."""


def _base_url(cfg: Config, provider_id: str | None) -> str:
    """Адрес встроенного провайдера по имени; без имени — настроенный в конфиге."""
    from cod_doc.services import model_catalog

    if provider_id is None:
        return cfg.base_url
    known = {p.provider_id: p.base_url for p in model_catalog.PROVIDERS if p.base_url}
    if provider_id not in known:
        raise click.BadParameter(
            f"{provider_id!r}; есть: {', '.join(known)}", param_hint="--provider"
        )
    return known[provider_id]


@models.command("refresh")
@click.option("--provider", "provider_id", help="Провайдер; по умолчанию — из конфига")
@click.option(
    "--api-key",
    envvar="COD_DOC_MODELS_API_KEY",
    help="Ключ, если провайдер не тот, что в конфиге (лучше через COD_DOC_MODELS_API_KEY)",
)
@click.option("--json", "as_json", is_flag=True, help="Машинный вывод")
@click.pass_context
def models_refresh(
    ctx: click.Context, provider_id: str | None, api_key: str | None, as_json: bool
) -> None:
    """Забрать список моделей у провайдера и сохранить для веб-настройки."""
    from cod_doc.services import model_catalog_live

    cfg: Config = ctx.obj["config"]
    base_url = _base_url(cfg, provider_id)
    try:
        result = model_catalog_live.refresh(
            base_url, api_key or model_catalog_live.saved_key_for(cfg, base_url)
        )
    except model_catalog_live.ModelListError as exc:
        click.echo(str(exc), err=True)
        sys.exit(1)
    configured = (
        (cfg.model, cfg.lite_model) if model_catalog_live.is_configured(cfg, base_url) else ()
    )
    gone = [m for m in dict.fromkeys(configured) if m and not result.snapshot.has(m)]
    if as_json:
        click.echo(
            json_lib.dumps(
                {
                    "provider": result.provider.provider_id,
                    "fetched_at": result.snapshot.fetched_at,
                    "total": len(result.snapshot.models),
                    "added": result.added,
                    "removed": result.removed,
                    "configured_missing": gone,
                },
                ensure_ascii=False,
            )
        )
        return
    click.echo(
        f"{result.provider.label}: моделей {len(result.snapshot.models)}, "
        f"новых {len(result.added)}, пропало {len(result.removed)}"
    )
    for model_id in result.removed:
        click.echo(f"  - {model_id}")
    for model_id in gone:
        click.echo(f"Внимание: в конфиге стоит {model_id}, у провайдера её нет.", err=True)


@models.command("list")
@click.option("--provider", "provider_id", help="Провайдер; по умолчанию — из конфига")
@click.option("--json", "as_json", is_flag=True, help="Машинный вывод")
@click.pass_context
def models_list(ctx: click.Context, provider_id: str | None, as_json: bool) -> None:
    """Показать последний полученный список (без сети)."""
    from cod_doc.services import model_catalog_live

    snapshot = model_catalog_live.load(_base_url(ctx.obj["config"], provider_id))
    if snapshot is None:
        click.echo("Список ещё не запрашивали: cod-doc models refresh", err=True)
        sys.exit(1)
    if as_json:
        click.echo(json_lib.dumps(asdict(snapshot), ensure_ascii=False))
        return
    click.echo(f"Получен {snapshot.fetched_at}, моделей {len(snapshot.models)}")
    for model in snapshot.models:
        click.echo(f"{model.model_id}\t{model.label}\t{model.notes}".rstrip())
