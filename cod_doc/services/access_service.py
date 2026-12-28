"""Доступ к серверу: actor, членство, Bearer-токены (RFC 29 §3.8, CLO-034).

**Хранилище доступа** — отдельная БД сервера (``Config.access_db_url``, по
умолчанию ``$COD_DOC_HOME/access.db``) на общей схеме миграций. Отдельная,
потому что actor — сущность сервера: один токен открывает все проекты, где
его владелец участник, а проекты лежат каждый в своей БД. Членство ссылается
на проект по ``project.uid``.

Нет файла хранилища — нет и гейта: машина локальная, всё работает как до
CLO-036. ``init_store`` создаёт файл, и с этого момента удалённым вызывающим
нужен токен.

**След записи (ADO-040).** Каждая мутация пишет activity event в журнал самого
хранилища — строка проекта ``_access`` (:data:`STORE_SLUG`) держит FK журнала
и в реестр ``config.yaml`` не попадает. Ревизий нет намеренно: ``revision_revert``
по ним отменил бы отзыв токена, а откат решения о доступе — новое решение,
а не возврат текста.

**Токен** — ``cdt_`` + 32 байта ``secrets``; хранится ``sha256``, показывается
один раз. Поиск — по уникальному индексу хэша, сверка — ``hmac.compare_digest``.
Отзыв и отключение действуют на следующем запросе: ``authenticate`` ничего не
кэширует.

Агент — actor с владельцем, ``handle`` — ``<владелец>/<имя>``. Роль агента в
проекте — роль владельца, суженная собственным членством агента, если оно
есть; выше владельца агент не поднимается никогда.

**OIDC веб-логин** (миграция 0056). Человек входит в веб через внешний
провайдер (Pocket ID, вход пасскеем): привязка ``actor.oidc_sub`` ставится
заранее (`oidc_link`), вход без неё — отказ, регистрации нет.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import re
import secrets
import threading
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import MappingProxyType
from typing import TYPE_CHECKING, Final

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from cod_doc.infra.models import ActorModel, ApiTokenModel, ProjectMemberModel, ProjectModel
from cod_doc.services import activity_service, request_identity
from cod_doc.services.request_identity import ROLE_READER, ROLES, Identity, role_at_least

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

    from sqlalchemy.engine import Engine
    from sqlalchemy.orm import Session, sessionmaker

    from cod_doc.config import Config, ProjectEntry
    from cod_doc.domain.ids import ProjectId
    from cod_doc.domain.json_types import JsonObject

__all__ = [
    "APP_TOKEN_LABEL",
    "KIND_AGENT",
    "KIND_HUMAN",
    "READ_TOKEN_PREFIX",
    "READ_TOKEN_TTL",
    "STORE_FILENAME",
    "STORE_SLUG",
    "TOKEN_PREFIX",
    "AccessError",
    "IssuedToken",
    "MemberRow",
    "TokenRow",
    "add_agent",
    "add_member",
    "authenticate",
    "authenticate_by_sub",
    "create_token",
    "disable_actor",
    "hash_token",
    "identity_for_session",
    "init_store",
    "list_members",
    "list_oidc_links",
    "list_tokens",
    "oidc_link",
    "oidc_unlink",
    "open_store",
    "project_uid_for",
    "project_uid_for_slug",
    "record_denied",
    "record_login",
    "registry_project_uids",
    "remove_member",
    "revoke_read_token",
    "revoke_token",
    "store_session",
    "store_url",
    "upgrade_store",
    "visible_projects",
]

STORE_FILENAME: Final = "access.db"
#: Строка ``project`` хранилища: держит FK журнала, в реестр не попадает.
STORE_SLUG: Final = "_access"
TOKEN_PREFIX: Final = "cdt_"
#: Токен только для чтения (вход приложения, ``/auth/app``): владелец с ним — reader
#: в каждом своём проекте, каких бы прав он ни имел. Свойство несёт сам префикс, а не
#: колонка: хэш берётся от токена целиком, и смена префикса даёт незнакомый токен.
READ_TOKEN_PREFIX: Final = "cdr_"
#: ``label`` токенов, выданных входом приложения: по ней их отзывает смена привязки.
APP_TOKEN_LABEL: Final = "cod-doc-viewer"
#: Дальше — новый вход: потерянное устройство не читает проекты бессрочно.
READ_TOKEN_TTL: Final = timedelta(days=90)
KIND_HUMAN: Final = "human"
KIND_AGENT: Final = "agent"
_TOKEN_BYTES: Final = 32
#: ``last_used`` пишется не чаще раза в минуту на токен: запись на каждый
#: запрос держала бы пишущую транзакцию SQLite на горячем пути гейта.
_TOUCH_EVERY: Final = timedelta(minutes=1)
#: Короче — префикс uuid7 совпадает у всех токенов одного дня.
_MIN_UID_PREFIX: Final = 12
_HANDLE_RE: Final = re.compile(r"[a-z0-9][a-z0-9._-]{0,62}")


class AccessError(ValueError):
    """Неверный ввод администрирования доступа (нет actor'а, роль, дубль)."""


@dataclass(frozen=True, slots=True)
class IssuedToken:
    """Выданный токен: ``token`` — открытый текст, второй раз его не увидеть."""

    uid: str
    handle: str
    label: str
    token: str


@dataclass(frozen=True, slots=True)
class MemberRow:
    handle: str
    kind: str
    project_uid: str
    role: str


@dataclass(frozen=True, slots=True)
class TokenRow:
    uid: str
    handle: str
    label: str
    created: datetime
    last_used: datetime | None
    revoked_at: datetime | None


# --- хранилище ----------------------------------------------------------------


def store_url(cfg: Config | None = None) -> str:
    """URL хранилища доступа: ``access_db_url`` конфига или файл в ``COD_DOC_HOME``."""
    from cod_doc.config import Config, config_dir

    url = (cfg or Config.load()).access_db_url
    return url or f"sqlite:///{config_dir() / STORE_FILENAME}"


_ENGINES: dict[str, tuple[Engine, sessionmaker[Session]]] = {}
_ENGINES_LOCK = threading.Lock()


def _factory(url: str) -> sessionmaker[Session]:
    from cod_doc.infra.db import make_engine, make_session_factory

    with _ENGINES_LOCK:
        cached = _ENGINES.get(url)
        if cached is None:
            engine = make_engine(url)
            cached = (engine, make_session_factory(engine))
            _ENGINES[url] = cached
        return cached[1]


def open_store(url: str | None = None) -> sessionmaker[Session] | None:
    """Фабрика сессий хранилища; ``None`` — хранилища нет, гейт выключен.

    Файл проверяется на каждом вызове (один ``stat``): хранилище, созданное
    при запущенном сервере, включает гейт без рестарта. Нефайловая БД
    (postgres) считается существующей — её создают снаружи.
    """
    from cod_doc.infra.db import sqlite_file_path

    final = url or store_url()
    path = sqlite_file_path(final)
    if path is not None and not path.is_file():
        return None
    return _factory(final)


def init_store(url: str | None = None) -> str:
    """Создать или догнать хранилище до головы миграций; вернуть его URL. Идемпотентно."""
    from cod_doc.config import config_dir
    from cod_doc.infra.db import sqlite_file_path, transactional
    from cod_doc.infra.sync_capture import set_author
    from cod_doc.services.project_service import upgrade_url

    final = url or store_url()
    path = sqlite_file_path(final)
    if path is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        # Права — до первой записи: упавшая миграция не оставит файл с хэшами 0644.
        path.touch(mode=0o600, exist_ok=True)
        path.chmod(0o600)
    upgrade_url(final)
    with transactional(_factory(final)) as session:
        if _store_project_id(session, create=False) is None:
            set_author(session, "system:access")
            now = datetime.now(UTC)
            session.add(
                ProjectModel(
                    slug=STORE_SLUG,
                    title="access store",
                    root_path=str(config_dir()),
                    config_json={},
                    created=now,
                    updated=now,
                )
            )
    if path is not None:
        path.chmod(0o600)
    return final


@contextlib.contextmanager
def store_session(url: str | None = None) -> Iterator[Session]:
    """Транзакция в хранилище; его нет — ``AccessError`` с подсказкой ``access init``."""
    from cod_doc.infra.db import transactional

    factory = open_store(url)
    if factory is None:
        msg = f"хранилища доступа нет ({url or store_url()}): cod-doc access init"
        raise AccessError(msg)
    with transactional(factory) as session:
        yield session


def upgrade_store(url: str | None = None) -> str | None:
    """Догнать схему существующего хранилища; нет его — ``None``, ничего не создаётся.

    Для bootstrap контейнера: ``init_store`` включил бы гейт там, где его не
    просили, а без апгрейда новый код упал бы на старой схеме хранилища.
    """
    final = url or store_url()
    if open_store(final) is None:
        return None
    return init_store(final)


def _store_project_id(session: Session, *, create: bool = True) -> ProjectId | None:
    row_id = session.scalar(select(ProjectModel.row_id).where(ProjectModel.slug == STORE_SLUG))
    if row_id is None and create:
        msg = "хранилище доступа не инициализировано: cod-doc access init"
        raise AccessError(msg)
    return row_id


def _emit(
    session: Session,
    kind: str,
    author: str,
    *,
    scope_kind: str,
    scope_id: str,
    payload: JsonObject,
) -> None:
    project_id = _store_project_id(session)
    assert project_id is not None  # create=True бросает раньше
    # Журнал хранилища пишет сервер: роль admin проверил маршрут (api/sync).
    with request_identity.suspended():
        activity_service.emit_for_write(
            session,
            project_id,
            kind,
            author,
            scope_kind=scope_kind,
            scope_id=scope_id,
            payload=payload,
        )


def project_uid_for(entry: ProjectEntry) -> str:
    """``project.uid`` проекта реестра — адрес проекта в членстве."""
    from cod_doc.infra.db import db_for_entry

    factory, _engine = db_for_entry(entry)
    with factory() as session:
        uid = session.scalar(select(ProjectModel.uid).where(ProjectModel.slug == entry.name))
    if not uid:
        msg = f"у проекта {entry.name!r} нет uid — догоните схему: cod-doc project migrate"
        raise AccessError(msg)
    return uid


def project_uid_for_slug(slug: str) -> str | None:
    """``project.uid`` по слагу реестра; нет проекта, uid или БД — ``None``.

    Без кэша: слаг в реестре можно перевесить на другую БД, и закэшированный
    uid пустил бы участника старого проекта в новый под тем же именем.
    ``None`` у вызывающего — отказ (fail-closed), а не пропуск.
    """
    from cod_doc.config import Config

    entry = Config.load().get_project(slug)
    if entry is None:
        return None
    return _uid_or_none(entry)


def registry_project_uids() -> dict[str, str | None]:
    """Проекты реестра → их ``project.uid``; ``None`` — uid не прочитан.

    Нечитаемый проект не выпадает из ответа: вызывающий решает, что значит
    «не смогли проверить», а молча пропущенный проект сделал бы, например,
    оператором узла того, кто не admin в нём.
    """
    from cod_doc.config import Config

    cfg = Config.load()
    out: dict[str, str | None] = {}
    for raw in cfg.projects:
        name = raw.get("name")
        if not isinstance(name, str):
            continue
        entry = cfg.get_project(name)
        out[name] = _uid_or_none(entry) if entry is not None else None
    return out


def visible_projects(identity: Identity | None) -> list[str]:
    """Слаги проектов, где ``identity`` — участник; без привязки (локально) — все."""
    return [
        slug
        for slug, uid in registry_project_uids().items()
        if identity is None or (uid is not None and uid in identity.roles)
    ]


def _uid_or_none(entry: ProjectEntry) -> str | None:
    # Любой сбой открытия БД (файла нет, проект переехал, схема старая) —
    # «проекта нет», а не 500 на каждой странице веба.
    try:
        return project_uid_for(entry)
    except Exception:
        return None


# --- actor и членство ---------------------------------------------------------


def _actor(session: Session, handle: str) -> ActorModel:
    actor = session.scalar(select(ActorModel).where(ActorModel.handle == handle))
    if actor is None:
        msg = f"actor {handle!r} не найден"
        raise AccessError(msg)
    return actor


def _check_role(role: str) -> None:
    if role not in ROLES:
        msg = f"роль {role!r} неизвестна; допустимо: {', '.join(ROLES)}"
        raise AccessError(msg)


def _ensure_human(session: Session, handle: str, author: str) -> ActorModel:
    actor = session.scalar(select(ActorModel).where(ActorModel.handle == handle))
    if actor is not None:
        return actor
    if not _HANDLE_RE.fullmatch(handle):
        msg = f"handle {handle!r}: строчные латиница, цифры, '.', '_', '-'; до 63 символов"
        raise AccessError(msg)
    actor = ActorModel(
        uid=str(uuid.uuid7()), kind=KIND_HUMAN, handle=handle, created=datetime.now(UTC)
    )
    session.add(actor)
    session.flush()
    _emit(
        session,
        "access.actor_created",
        author,
        scope_kind="actor",
        scope_id=handle,
        payload={"kind": KIND_HUMAN},
    )
    return actor


def add_agent(session: Session, *, owner: str, name: str, author: str) -> str:
    """Завести агента ``<owner>/<name>``; вернуть его handle."""
    owner_actor = _actor(session, owner)
    if owner_actor.kind != KIND_HUMAN:
        msg = f"владелец агента — человек, а {owner!r} — {owner_actor.kind}"
        raise AccessError(msg)
    if not _HANDLE_RE.fullmatch(name):
        msg = f"имя агента {name!r}: строчные латиница, цифры, '.', '_', '-'"
        raise AccessError(msg)
    handle = f"{owner}/{name}"
    if session.scalar(select(ActorModel.uid).where(ActorModel.handle == handle)):
        msg = f"агент {handle!r} уже есть"
        raise AccessError(msg)
    session.add(
        ActorModel(
            uid=str(uuid.uuid7()),
            kind=KIND_AGENT,
            handle=handle,
            owner_uid=owner_actor.uid,
            created=datetime.now(UTC),
        )
    )
    session.flush()
    _emit(
        session,
        "access.actor_created",
        author,
        scope_kind="actor",
        scope_id=handle,
        payload={"kind": KIND_AGENT, "owner": owner},
    )
    return handle


def add_member(
    session: Session, *, handle: str, project_uid: str, role: str, author: str
) -> MemberRow:
    """Выдать роль в проекте (upsert). Человек заводится, если его нет.

    Агента нужно завести раньше (``add_agent``): его членство только сужает
    роль владельца, поэтому роль выше владельца отвергается.
    """
    _check_role(role)
    existing = session.scalar(select(ActorModel).where(ActorModel.handle == handle))
    actor = existing if existing is not None else _ensure_human(session, handle, author)
    if actor.kind == KIND_AGENT:
        owner_role = _role_of(session, actor.owner_uid, project_uid)
        if owner_role is None or not role_at_least(owner_role, role):
            msg = f"агент {handle!r} не выше владельца: у владельца {owner_role or 'нет роли'!r}"
            raise AccessError(msg)
    row = session.get(ProjectMemberModel, (project_uid, actor.uid))
    previous = row.role if row is not None else None
    if row is None:
        session.add(ProjectMemberModel(project_uid=project_uid, actor_uid=actor.uid, role=role))
    else:
        row.role = role
    session.flush()
    _emit(
        session,
        "access.member_set",
        author,
        scope_kind="project_member",
        scope_id=f"{project_uid}:{handle}",
        payload={"project_uid": project_uid, "handle": handle, "role": role, "from": previous},
    )
    return MemberRow(handle=handle, kind=actor.kind, project_uid=project_uid, role=role)


def remove_member(session: Session, *, handle: str, project_uid: str, author: str) -> bool:
    """Снять членство; ``False`` — его не было."""
    actor = _actor(session, handle)
    row = session.get(ProjectMemberModel, (project_uid, actor.uid))
    if row is None:
        return False
    session.delete(row)
    session.flush()
    _emit(
        session,
        "access.member_removed",
        author,
        scope_kind="project_member",
        scope_id=f"{project_uid}:{handle}",
        payload={"project_uid": project_uid, "handle": handle, "role": row.role},
    )
    return True


def list_members(session: Session, project_uid: str | None = None) -> list[MemberRow]:
    stmt = select(ActorModel.handle, ActorModel.kind, ProjectMemberModel).join(
        ProjectMemberModel, ProjectMemberModel.actor_uid == ActorModel.uid
    )
    if project_uid is not None:
        stmt = stmt.where(ProjectMemberModel.project_uid == project_uid)
    rows = session.execute(stmt.order_by(ActorModel.handle)).all()
    return [MemberRow(handle=h, kind=k, project_uid=m.project_uid, role=m.role) for h, k, m in rows]


def disable_actor(session: Session, *, handle: str, author: str) -> None:
    """Отключить actor'а: его токены (и токены его агентов) перестают работать сразу."""
    actor = _actor(session, handle)
    if actor.disabled:
        return
    actor.disabled = True
    session.flush()
    _emit(
        session,
        "access.actor_disabled",
        author,
        scope_kind="actor",
        scope_id=handle,
        payload={"kind": actor.kind},
    )


def _role_of(session: Session, actor_uid: str | None, project_uid: str) -> str | None:
    if actor_uid is None:
        return None
    row = session.get(ProjectMemberModel, (project_uid, actor_uid))
    return row.role if row is not None else None


# --- токены -------------------------------------------------------------------


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_token(
    session: Session, *, handle: str, label: str, author: str, read_only: bool = False
) -> IssuedToken:
    """Выпустить токен actor'у; открытый текст — только в возвращённом значении."""
    actor = _actor(session, handle)
    if actor.disabled:
        msg = f"actor {handle!r} отключён"
        raise AccessError(msg)
    if not label.strip():
        msg = "label токена обязателен: 'macbook', 'ci', 'cursor-cloud'"
        raise AccessError(msg)
    token = (READ_TOKEN_PREFIX if read_only else TOKEN_PREFIX) + secrets.token_urlsafe(_TOKEN_BYTES)
    row = ApiTokenModel(
        uid=str(uuid.uuid7()),
        actor_uid=actor.uid,
        label=label.strip(),
        token_hash=hash_token(token),
        created=datetime.now(UTC),
    )
    session.add(row)
    session.flush()
    _emit(
        session,
        "access.token_created",
        author,
        scope_kind="api_token",
        scope_id=row.uid,
        payload={"handle": handle, "label": row.label, "read_only": read_only},
    )
    return IssuedToken(uid=row.uid, handle=handle, label=row.label, token=token)


def revoke_token(session: Session, *, token_uid: str, author: str) -> bool:
    """Отозвать токен по uid (или его уникальному префиксу); ``False`` — уже отозван."""
    if len(token_uid.strip()) < _MIN_UID_PREFIX:
        msg = f"uid токена: не короче {_MIN_UID_PREFIX} символов (cod-doc token list)"
        raise AccessError(msg)
    rows = session.scalars(
        select(ApiTokenModel).where(ApiTokenModel.uid.startswith(token_uid, autoescape=True))
    ).all()
    if len(rows) != 1:
        msg = f"токен {token_uid!r}: " + ("не найден" if not rows else "префикс неоднозначен")
        raise AccessError(msg)
    row = rows[0]
    if row.revoked_at is not None:
        return False
    row.revoked_at = datetime.now(UTC)
    session.flush()
    _emit(
        session,
        "access.token_revoked",
        author,
        scope_kind="api_token",
        scope_id=row.uid,
        payload={"label": row.label},
    )
    return True


def revoke_read_token(session: Session, token: str) -> bool:
    """Выход из приложения: токен чтения отзывает сам себя; ``False`` — отзывать нечего."""
    if not token.startswith(READ_TOKEN_PREFIX):
        return False
    row = session.scalar(select(ApiTokenModel).where(ApiTokenModel.token_hash == hash_token(token)))
    actor = session.get(ActorModel, row.actor_uid) if row is not None else None
    if row is None or actor is None:
        return False
    return revoke_token(session, token_uid=row.uid, author=f"{actor.kind}:{actor.handle}")


def list_tokens(session: Session, handle: str | None = None) -> list[TokenRow]:
    stmt = select(ApiTokenModel, ActorModel.handle).join(
        ActorModel, ActorModel.uid == ApiTokenModel.actor_uid
    )
    if handle is not None:
        stmt = stmt.where(ActorModel.handle == handle)
    rows = session.execute(stmt.order_by(ApiTokenModel.created)).all()
    return [
        TokenRow(
            uid=t.uid,
            handle=h,
            label=t.label,
            created=t.created,
            last_used=t.last_used,
            revoked_at=t.revoked_at,
        )
        for t, h in rows
    ]


def authenticate(session: Session, token: str) -> Identity | None:
    """Токен → владелец с ролями и законными авторами; ``None`` — не пускать.

    Не пускает: незнакомый или отозванный токен, отключённый actor, агент
    отключённого владельца. Токен чтения выдан входом через OIDC, поэтому живёт не
    дольше привязки ``oidc_sub`` и ``READ_TOKEN_TTL``.
    """
    if not token.startswith((TOKEN_PREFIX, READ_TOKEN_PREFIX)):
        return None
    digest = hash_token(token)
    row = session.scalar(select(ApiTokenModel).where(ApiTokenModel.token_hash == digest))
    if row is None or not hmac.compare_digest(row.token_hash, digest):
        return None
    if row.revoked_at is not None:
        return None
    actor = session.get(ActorModel, row.actor_uid)
    if actor is None or actor.disabled:
        return None
    owner = session.get(ActorModel, actor.owner_uid) if actor.owner_uid else None
    if actor.kind == KIND_AGENT and (owner is None or owner.disabled):
        return None
    read_only = token.startswith(READ_TOKEN_PREFIX)
    if read_only and (actor.oidc_sub is None or _age(row.created) > READ_TOKEN_TTL):
        return None
    _touch(row)
    roles = _roles(session, actor)
    authors = _authors(session, actor)
    if read_only:
        # Без законных авторов закрыты и записи, доступные роли reader (ответ на свой вопрос).
        roles, authors = dict.fromkeys(roles, ROLE_READER), MappingProxyType({})
    return Identity(
        actor_uid=actor.uid,
        handle=actor.handle,
        kind=actor.kind,
        token_label=row.label,
        authors=authors,
        roles=MappingProxyType(roles),
    )


def _age(moment: datetime) -> timedelta:
    """Сколько прошло; SQLite отдаёт время без пояса, а пишем мы UTC."""
    return datetime.now(UTC) - (moment if moment.tzinfo else moment.replace(tzinfo=UTC))


def _touch(row: ApiTokenModel) -> None:
    if row.last_used is None or _age(row.last_used) >= _TOUCH_EVERY:
        row.last_used = datetime.now(UTC)


def _authors(session: Session, actor: ActorModel) -> Mapping[str, str]:
    """Законные ``author``: свой handle и, у человека, handle его живых агентов."""
    authors = {actor.handle: actor.kind}
    if actor.kind == KIND_HUMAN:
        agents = session.scalars(
            select(ActorModel.handle).where(
                ActorModel.owner_uid == actor.uid, ActorModel.disabled.is_(False)
            )
        ).all()
        authors.update(dict.fromkeys(agents, KIND_AGENT))
    return MappingProxyType(authors)


def _member_roles(session: Session, actor_uid: str) -> dict[str, str]:
    rows = session.scalars(
        select(ProjectMemberModel).where(ProjectMemberModel.actor_uid == actor_uid)
    ).all()
    return {r.project_uid: r.role for r in rows}


def _roles(session: Session, actor: ActorModel) -> dict[str, str]:
    own = _member_roles(session, actor.uid)
    if actor.kind != KIND_AGENT or actor.owner_uid is None:
        return own
    # Агент: роль владельца, суженная своей, если она задана.
    roles: dict[str, str] = {}
    for project_uid, owner_role in _member_roles(session, actor.owner_uid).items():
        narrowed = own.get(project_uid, owner_role)
        roles[project_uid] = narrowed if role_at_least(owner_role, narrowed) else owner_role
    return roles


# --- OIDC веб-логин -----------------------------------------------------------


#: ``token_label`` сессии, пришедшей через OIDC: у неё нет строки в ``api_token``.
OIDC_LABEL: Final = "oidc"


def authenticate_by_sub(session: Session, sub: str) -> Identity | None:
    """``sub`` внешнего OIDC-провайдера → владелец привязки; ``None`` — не пускать.

    Привязка ставится заранее (`oidc_link`): логин без неё — отказ, а не
    регистрация. Не пускает: неизвестный ``sub``, отключённый актёр, не-человек
    (пасскей-вход — для людей, агенты ходят по токенам).
    """
    actor = session.scalar(select(ActorModel).where(ActorModel.oidc_sub == sub))
    if actor is None or actor.disabled or actor.kind != KIND_HUMAN:
        return None
    return Identity(
        actor_uid=actor.uid,
        handle=actor.handle,
        kind=actor.kind,
        token_label=OIDC_LABEL,
        authors=_authors(session, actor),
        roles=MappingProxyType(_roles(session, actor)),
    )


def identity_for_session(session: Session, actor_uid: str) -> Identity | None:
    """Владелец веб-сессии с ролями — на каждый запрос веба (F1 аудита 0056).

    Те же условия, что у входа (`authenticate_by_sub`), плюс живая привязка:
    отключённый актёр или снятый ``oidc_sub`` закрывают сессию сразу (F3).
    Роли читаются заново: снятое членство действует на следующем запросе.
    """
    actor = session.get(ActorModel, actor_uid)
    if actor is None or actor.disabled or actor.kind != KIND_HUMAN or actor.oidc_sub is None:
        return None
    return Identity(
        actor_uid=actor.uid,
        handle=actor.handle,
        kind=actor.kind,
        token_label=OIDC_LABEL,
        authors=_authors(session, actor),
        roles=MappingProxyType(_roles(session, actor)),
    )


def oidc_link(session: Session, *, handle: str, sub: str, author: str) -> str | None:
    """Привязать ``sub`` провайдера к human-актёру; ``None`` — привязка уже такая.

    Регистрации нет: актёр заводится заранее (`_ensure_human` здесь не зовётся),
    у одного ``sub`` — один актёр (UNIQUE-индекс), актёр — только человек.
    """
    actor = _actor(session, handle)
    if actor.kind != KIND_HUMAN:
        msg = f"OIDC-привязка — только человеку, а {handle!r} — {actor.kind}"
        raise AccessError(msg)
    sub = sub.strip()
    if not sub or any(ch.isspace() for ch in sub):
        msg = "sub обязателен и без пробелов: он придёт в claims провайдера"
        raise AccessError(msg)
    other = session.scalar(select(ActorModel).where(ActorModel.oidc_sub == sub))
    if other is not None and other.uid != actor.uid:
        msg = f"sub {sub!r} уже привязан к {other.handle!r}"
        raise AccessError(msg)
    if actor.oidc_sub == sub:
        return None
    actor.oidc_sub = sub
    try:
        session.flush()
    except IntegrityError as exc:
        # Гонка: pre-check выше не видит параллельную транзакцию, UNIQUE-индекс
        # решает за нас — наружу тот же контракт AccessError, что и без гонки.
        msg = f"sub {sub!r} уже привязан к другому актёру"
        raise AccessError(msg) from exc
    _revoke_app_tokens(session, actor, author)
    _emit(
        session,
        "access.oidc_linked",
        author,
        scope_kind="actor",
        scope_id=handle,
        payload={"sub": sub},
    )
    return sub


def _revoke_app_tokens(session: Session, actor: ActorModel, author: str) -> None:
    """Токены приложения выданы прежнему ``sub``: новая привязка их не оживляет."""
    issued = select(ApiTokenModel.uid).where(
        ApiTokenModel.actor_uid == actor.uid,
        ApiTokenModel.label == APP_TOKEN_LABEL,
        ApiTokenModel.revoked_at.is_(None),
    )
    for token_uid in session.scalars(issued).all():
        revoke_token(session, token_uid=token_uid, author=author)


def oidc_unlink(session: Session, *, handle: str, author: str) -> bool:
    """Снять OIDC-привязку; ``False`` — её не было."""
    actor = _actor(session, handle)
    if actor.oidc_sub is None:
        return False
    previous = actor.oidc_sub
    actor.oidc_sub = None
    session.flush()
    _revoke_app_tokens(session, actor, author)
    _emit(
        session,
        "access.oidc_unlinked",
        author,
        scope_kind="actor",
        scope_id=handle,
        payload={"sub": previous},
    )
    return True


def list_oidc_links(session: Session) -> list[tuple[str, str]]:
    """Актёры с OIDC-привязкой: ``(handle, sub)`` по алфавиту handle'ов."""
    rows = session.execute(
        select(ActorModel.handle, ActorModel.oidc_sub)
        .where(ActorModel.oidc_sub.is_not(None))
        .order_by(ActorModel.handle)
    ).all()
    # narrowing из WHERE mypy не видит — фильтр и сужает, и страхует
    return [(handle, sub) for handle, sub in rows if sub is not None]


def record_login(session: Session, *, handle: str, ip: str) -> None:
    """``access.login`` — раз на церемонию входа (OIDC callback), не на запрос."""
    _emit(
        session,
        "access.login",
        f"{KIND_HUMAN}:{handle}",
        scope_kind="actor",
        scope_id=handle,
        payload={"ip": ip},
    )


# --- отказы -------------------------------------------------------------------


def record_denied(
    session: Session,
    *,
    code: str,
    ip: str,
    path: str,
    token_label: str | None = None,
    project: str | None = None,
) -> None:
    """``auth.denied`` в журнал хранилища (RFC 29 §10.11): 401/403/429 гейта."""
    project_id = _store_project_id(session, create=False)
    if project_id is None:
        return
    with request_identity.suspended():
        activity_service.emit(
            session,
            project_id,
            "auth.denied",
            actor_kind="system",
            actor_id=None,
            scope_kind="project",
            scope_id=project,
            payload={"token_label": token_label, "ip": ip, "path": path, "code": code},
        )
