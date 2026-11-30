"""ASI-059 (RFC 37 §15.2, §16.1): страница настроек ассистента проекта — уровень и лимиты."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from cod_doc.api import deps
from cod_doc.api.server import app
from cod_doc.config import Config
from cod_doc.domain.entities import AssistAccessLevel
from cod_doc.infra.models import ActivityEventModel
from cod_doc.services.assist_service import policy
from tests._assist_mcp import LOCAL, assist_demo, with_db  # noqa: F401
from tests.api.test_web_assist import _login_as, oidc  # noqa: F401

if TYPE_CHECKING:
    from collections.abc import Iterator

URL = "/p/demo/settings/assist"
KIND = "assist.policy_changed"
NO_LIMITS = {"tokens_per_turn": "", "tokens_per_day": "", "tokens_per_member_day": ""}


@pytest.fixture
def client(assist_demo: None) -> Iterator[TestClient]:  # noqa: F811
    with TestClient(app, follow_redirects=False) as c:
        yield c


def _policy() -> Any:
    return with_db(lambda s, pid: policy.policy_get(s, pid, cfg=Config.load()))


def _events() -> list[ActivityEventModel]:
    return list(
        with_db(
            lambda s, _pid: s.scalars(
                select(ActivityEventModel).where(ActivityEventModel.kind == KIND)
            ).all()
        )
    )


def _post(client: TestClient, **form: str) -> Any:
    return client.post(URL, data={"access_level": "read"} | NO_LIMITS | form)


def test_settings_page_shows_effective_level(client: TestClient) -> None:
    with_db(
        lambda s, pid: policy.policy_set(
            s, pid, caller=LOCAL, tokens_per_turn=5000, cfg=Config.load()
        )
    )
    r = client.get(URL)
    assert r.status_code == 200, r.text
    assert 'data-level-project="read"' in r.text
    assert 'data-level-node="draft"' in r.text
    assert 'data-level-effective="read"' in r.text
    assert 'name="tokens_per_turn" type="number" min="1"' in r.text
    assert 'value="5000"' in r.text
    assert r.text.count("значение узла") == 2  # пустые: per_day и per_member_day
    for name in ("off", "read", "draft"):
        assert f'name="access_level" value="{name}"' in r.text


@pytest.mark.usefixtures("oidc")
def test_admin_changes_level(client: TestClient) -> None:
    _login_as(client, "admin")
    r = _post(client, access_level="draft")
    assert r.status_code == 303, r.text
    assert r.headers["location"].startswith(f"{URL}?notice=")
    assert _policy().access_level is AssistAccessLevel.DRAFT
    (event,) = _events()
    limits = dict.fromkeys(("tokens_per_turn", "tokens_per_day", "tokens_per_member_day"))
    assert event.payload == {
        "from": {"access_level": "read"} | limits,
        "to": {"access_level": "draft"} | limits,
    }
    assert event.actor_id == "human:alice"


@pytest.mark.usefixtures("oidc")
def test_writer_cannot_change_level(client: TestClient) -> None:
    _login_as(client, "writer")
    assert client.get(URL).status_code == 200  # чтение — любой роли
    assert f'action="{URL}"' not in client.get(URL).text  # форма — только admin
    r = _post(client, access_level="draft")
    assert r.status_code == 403, r.text
    assert _policy().access_level is AssistAccessLevel.READ
    assert _events() == []


@pytest.mark.parametrize(
    "form",
    [
        {"access_level": "root"},
        {"access_level": "draft", "tokens_per_turn": "-5"},
        {"access_level": "draft", "tokens_per_day": "abc"},
        {"access_level": "draft", "tokens_per_member_day": "0"},
        {"access_level": "draft", "tokens_per_turn": str(10**15)},
    ],
)
def test_invalid_values_rejected(client: TestClient, form: dict[str, str]) -> None:
    r = _post(client, **form)
    assert r.status_code == 303, r.text
    assert r.headers["location"].startswith(f"{URL}?error=")
    row = _policy()
    assert row.access_level is AssistAccessLevel.READ
    assert (row.tokens_per_turn, row.tokens_per_day, row.tokens_per_member_day) == (None,) * 3
    assert _events() == []


def test_level_above_node_ceiling_is_capped_in_effective(client: TestClient) -> None:
    deps.get_config().assist.max_access_level = "read"
    r = _post(client, access_level="draft")
    assert r.status_code == 303, r.text
    assert _policy().access_level is AssistAccessLevel.DRAFT
    page = client.get(URL).text
    assert 'data-level-project="draft"' in page
    assert 'data-level-effective="read"' in page
    assert "ограничен потолком узла" in page


def test_change_invalidates_assist_ui_cache(client: TestClient) -> None:
    assert 'id="assist-open"' in client.get("/p/demo/questions/Q-001").text  # кэш заполнен
    assert _post(client, access_level="off").status_code == 303
    assert 'id="assist-open"' not in client.get("/p/demo/questions/Q-001").text


def test_overview_links_settings_for_admin(client: TestClient) -> None:
    page = client.get("/p/demo").text
    assert f'href="{URL}"' in page
    assert "Ассистент: read" in page


@pytest.mark.usefixtures("oidc")
def test_overview_hides_settings_link_for_writer(client: TestClient) -> None:
    _login_as(client, "writer")
    assert f'href="{URL}"' not in client.get("/p/demo").text
