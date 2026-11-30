"""ASI-013: объектная проверка хода ассистента (RFC 37 §15.2)."""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING

import pytest

from cod_doc.services import request_identity
from cod_doc.services.request_identity import AccessDeniedError, Identity

if TYPE_CHECKING:
    from collections.abc import Iterator

UID = "proj-uid-ri"


def _identity(role: str) -> Identity:
    return Identity(
        actor_uid="uid-alice",
        handle="alice",
        kind="human",
        token_label="t",
        authors={"alice": "human", "alice/bot": "agent"},
        roles={UID: role},
    )


@contextlib.contextmanager
def _as(role: str) -> Iterator[None]:
    with request_identity.bind(_identity(role)):
        request_identity.enter_project(UID, "p")
        yield


def _check(lens: str = "question", owner: str | None = None) -> None:
    request_identity.check_assist_turn(lens=lens, mode="generate", question_owner=owner)


def test_check_assist_turn_without_binding_passes() -> None:
    _check("document")
    assert request_identity.current_role() is None
    assert request_identity.owns("alice") is False


def test_check_assist_turn_writer_passes() -> None:
    with _as("writer"):
        _check("document")
        assert request_identity.current_role() == "writer"


def test_check_assist_turn_responder_only_question_lens() -> None:
    with _as("responder"):
        _check("question", "bob")
        with pytest.raises(AccessDeniedError, match="SYNC-202"):
            _check("document")


def test_check_assist_turn_reader_foreign_question_denied() -> None:
    with _as("reader"), pytest.raises(AccessDeniedError, match="SYNC-202"):
        _check("question", "bob")


def test_check_assist_turn_reader_no_owner_denied() -> None:
    with _as("reader"), pytest.raises(AccessDeniedError):
        _check("question", None)


def test_check_assist_turn_reader_own_question_passes() -> None:
    with _as("reader"):
        _check("question", "alice")
        _check("question", "alice/bot")
        assert request_identity.owns("alice/bot") is True
        assert request_identity.owns("") is False
        assert request_identity.owns(None) is False


def test_check_assist_turn_reader_own_question_wrong_lens_denied() -> None:
    with _as("reader"), pytest.raises(AccessDeniedError):
        _check("document", "alice")
