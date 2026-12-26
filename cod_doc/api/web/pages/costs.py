"""Cost dashboard page (PCA-925 follow-up UI).

Aggregates trace_call rows per model and applies the static pricing
dict from `openai_compat._PRICING_USD_PER_MTOK` to estimate USD cost.
ASI-061: плюс суточный учёт ``llm_spend`` по корзинам за 14 дней — то, по чему
работают лимиты ассистента (RFC 37 §15.3).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, TypedDict

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from cod_doc.api.deps import ProjectDb, get_config, get_project
from cod_doc.api.web.assist_ui import SCREEN_COSTS, assist_target
from cod_doc.api.web.templates_env import templates
from cod_doc.domain.ids import ProjectId
from cod_doc.services import llm_spend, trace_service
from cod_doc.services.assist_service import policy

if TYPE_CHECKING:
    from datetime import date

router = APIRouter()


class _Spend(TypedDict):
    days: list[llm_spend.SpendDay]
    today: date
    actors: list[llm_spend.ActorSpend]
    limit_day: int
    left_today: int | None


def _spend(session: Session, project_id: ProjectId) -> _Spend | None:
    """Блок «Суточный расход»; ``None`` — схема без ``llm_spend`` (блок скрыт)."""
    cfg = get_config()
    today = llm_spend.utc_day()
    try:
        limits = policy.effective_limits(
            policy.policy_get(session, project_id, cfg=cfg), cfg, weak_role=False
        )
        left = llm_spend.check(
            session, project_id, bucket="assist", actor="", project_day=limits.tokens_per_day,
            member_day=None,
        )  # fmt: skip
        return {
            "days": llm_spend.daily_summary(session, project_id),
            "today": today,
            "actors": llm_spend.by_actor(session, project_id, bucket="assist", day=today),
            "limit_day": limits.tokens_per_day,
            "left_today": left.project,
        }
    except OperationalError:
        session.rollback()
        return None


@router.get("/p/{slug}/costs", response_class=HTMLResponse)
def costs_dashboard(
    request: Request,
    slug: str,
    db: ProjectDb,
) -> HTMLResponse:
    proj = get_project(slug)
    session, project_db_id = db
    rows = trace_service.aggregate_by_model_for_project(session, project_db_id)

    totals = {
        "calls": sum(r["calls"] for r in rows),
        "input_tokens": sum(r["input_tokens"] for r in rows),
        "output_tokens": sum(r["output_tokens"] for r in rows),
        "duration_ms": sum(r["duration_ms"] for r in rows),
        "cost_usd": sum(r["cost_usd"] for r in rows),
    }

    return templates.TemplateResponse(
        request,
        "project/costs.html",
        {
            "assist_target": assist_target(screen=SCREEN_COSTS),
            "project": {"name": proj.entry.name},
            "rows": rows,
            "totals": totals,
            "spend": _spend(session, project_db_id),
        },
    )
