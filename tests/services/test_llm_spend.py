"""ASI-003: services/llm_spend — запись расхода LLM и проверка суточных лимитов."""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import func, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session

from cod_doc.infra.db import make_engine, make_session_factory
from cod_doc.infra.models import LlmSpendModel, ProjectModel
from cod_doc.services import llm_spend
from cod_doc.services.llm_spend import BudgetLeft, Usage

if TYPE_CHECKING:
    from sqlalchemy.engine import Engine

    from cod_doc.domain.ids import ProjectId

NOW = datetime(2026, 11, 30, 10, 0, tzinfo=UTC)


@pytest.fixture
def project_id(engine_with_schema: Engine) -> int:
    with Session(engine_with_schema) as s:
        proj = ProjectModel(slug="spend", title="P", root_path="/tmp", config_json={})
        s.add(proj)
        s.commit()
        return proj.row_id


def _rec(
    s: Session,
    pid: ProjectId,
    tokens_in: int,
    tokens_out: int,
    *,
    actor: str = "human:a",
    **kw: object,
) -> None:
    llm_spend.record(
        s,
        pid,
        bucket=kw.pop("bucket", "assist"),  # type: ignore[arg-type]
        actor=actor,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        now=kw.pop("now", NOW),  # type: ignore[arg-type]
    )


def test_two_records_same_day_sum_into_one_row(
    engine_with_schema: Engine, project_id: ProjectId
) -> None:
    with Session(engine_with_schema) as s:
        _rec(s, project_id, 10, 5)
        _rec(s, project_id, 20, 1)
        s.commit()
        assert llm_spend.usage(s, project_id, bucket="assist", day=NOW.date()) == Usage(2, 30, 6)
        assert s.scalar(select(func.count()).select_from(LlmSpendModel)) == 1


def test_record_accumulates_across_sequential_sessions(db_url: str, project_id: ProjectId) -> None:
    e1, e2 = make_engine(db_url), make_engine(db_url)
    try:
        s1, s2 = Session(e1), Session(e2)
        # оба «видели» пустую строку заранее: чтения до записи нет, IntegrityError невозможен
        _rec(s1, project_id, 1, 1)
        s1.commit()
        _rec(s2, project_id, 2, 2)
        s2.commit()
        with Session(e1) as s:
            assert llm_spend.usage(s, project_id, bucket="assist", day=NOW.date()) == Usage(2, 3, 3)
        s1.close()
        s2.close()
    finally:
        e1.dispose()
        e2.dispose()


def test_usage_separates_buckets_actors_days(
    engine_with_schema: Engine, project_id: ProjectId
) -> None:
    yesterday = datetime(2026, 11, 29, 23, 59, tzinfo=UTC)
    with Session(engine_with_schema) as s:
        _rec(s, project_id, 10, 0)
        _rec(s, project_id, 100, 0, bucket="curator")
        _rec(s, project_id, 1000, 0, now=yesterday)
        _rec(s, project_id, 5, 0, actor="human:b")
        today = NOW.date()
        assert llm_spend.usage(s, project_id, bucket="assist", day=today).tokens_in == 15
        assert llm_spend.usage(s, project_id, bucket="curator", day=today).tokens_in == 100
        assert (
            llm_spend.usage(s, project_id, bucket="assist", actor="human:b", day=today).tokens_in
            == 5
        )
        assert llm_spend.usage(s, project_id, bucket="assist", day=yesterday.date()).tokens_in == (
            1000
        )


def test_check_returns_left_and_reset(engine_with_schema: Engine, project_id: ProjectId) -> None:
    with Session(engine_with_schema) as s:
        _rec(s, project_id, 450, 0, actor="human:b")
        _rec(s, project_id, 200, 50)
        left = llm_spend.check(
            s, project_id, bucket="assist", actor="human:a", project_day=1000, member_day=300,
            now=NOW,
        )  # fmt: skip
        assert left == BudgetLeft(300, 50, datetime(2026, 12, 1, tzinfo=UTC))
        assert left.exhausted_scope is None
        _rec(s, project_id, 50, 0)
        got = llm_spend.check(
            s, project_id, bucket="assist", actor="human:a", project_day=1000, member_day=300,
            now=NOW,
        )  # fmt: skip
        assert got.exhausted_scope == "member"
        _rec(s, project_id, 400, 0, actor="human:b")
        got = llm_spend.check(
            s, project_id, bucket="assist", actor="human:a", project_day=1000, member_day=None,
            now=NOW,
        )  # fmt: skip
        assert got.exhausted_scope == "project"


def test_none_limit_means_unlimited(engine_with_schema: Engine, project_id: ProjectId) -> None:
    with Session(engine_with_schema) as s:
        _rec(s, project_id, 10**6, 0)
        left = llm_spend.check(
            s, project_id, bucket="assist", actor="human:a", project_day=None, member_day=None,
            now=NOW,
        )  # fmt: skip
        assert left.project is None
        assert left.left is None
        assert left.exhausted_scope is None


def test_upsert_statement_compiles_for_postgres() -> None:
    stmt = llm_spend.upsert_statement(
        "postgresql", project_id=1, bucket="assist", day=NOW.date(), actor="a",
        calls=1, tokens_in=1, tokens_out=1,
    )  # fmt: skip
    sql = str(stmt.compile(dialect=postgresql.dialect()))
    assert "ON CONFLICT (project_id, bucket, day, actor) DO UPDATE" in sql
    assert "llm_spend.tokens_in + excluded.tokens_in" in sql


def test_scope_below_reserve() -> None:
    left = BudgetLeft(project=9000, member=3000, resets_at=NOW)
    assert left.scope_below(4000) == "member"
    assert left.exhausted_scope is None


def test_invalid_input_rejected(engine_with_schema: Engine, project_id: ProjectId) -> None:
    with Session(engine_with_schema) as s:
        with pytest.raises(ValueError, match="bucket"):
            _rec(s, project_id, 1, 1, bucket="other")
        with pytest.raises(ValueError, match="tokens"):
            _rec(s, project_id, -1, 1)
        with pytest.raises(ValueError, match="calls"):
            llm_spend.record(
                s,
                project_id,
                bucket="assist",
                actor="human:a",
                tokens_in=1,
                tokens_out=1,
                calls=-1,
                now=NOW,
            )
        with pytest.raises(ValueError, match="tz"):
            _rec(s, project_id, 1, 1, now=datetime(2026, 1, 1))
        _rec(s, project_id, 0, 0)
        assert llm_spend.usage(s, project_id, bucket="assist", day=date(2026, 11, 30)).calls == 1


def test_recorder_commits_in_own_transaction(db_url: str, project_id: ProjectId) -> None:
    engine = make_engine(db_url)
    try:
        factory = make_session_factory(engine)
        llm_spend.recorder(factory, project_id, bucket="assist", actor="human:a")(Usage(1, 7, 3))
        with Session(engine) as s:
            assert llm_spend.usage(s, project_id, bucket="assist").tokens == 10
    finally:
        engine.dispose()


def test_daily_summary_groups_by_bucket_and_actor(
    engine_with_schema: Engine, project_id: ProjectId
) -> None:
    today, yesterday = NOW.date(), date(2026, 11, 29)
    with Session(engine_with_schema) as s:
        _rec(s, project_id, 10, 5, now=datetime(2026, 11, 29, 23, 0, tzinfo=UTC))
        _rec(s, project_id, 100, 0, bucket="curator", actor="agent:curator",
             now=datetime(2026, 11, 29, 1, 0, tzinfo=UTC))  # fmt: skip
        _rec(s, project_id, 1, 1)
        _rec(s, project_id, 2, 2, actor="human:b")
        _rec(s, project_id, 999, 0, now=datetime(2026, 11, 10, tzinfo=UTC))  # вне 14 дней
        s.commit()
        assert llm_spend.daily_summary(s, project_id, now=NOW) == [
            llm_spend.SpendDay(today, "assist", Usage(2, 3, 3)),
            llm_spend.SpendDay(yesterday, "assist", Usage(1, 10, 5)),
            llm_spend.SpendDay(yesterday, "curator", Usage(1, 100, 0)),
        ]
        assert llm_spend.by_actor(s, project_id, bucket="assist", day=today) == [
            llm_spend.ActorSpend("human:b", Usage(1, 2, 2)),
            llm_spend.ActorSpend("human:a", Usage(1, 1, 1)),
        ]
