"""Pydantic-схемы для API."""

from __future__ import annotations

from pydantic import BaseModel, Field


class ProjectCreate(BaseModel):
    name: str
    path: str
    master_md: str = "MASTER.md"
    auto_commit: bool = False


class TaskCreate(BaseModel):
    title: str
    description: str = ""
    priority: int = 5
    context_refs: list[str] = []
    # Корень задачи (COR-032); без обоих — служебный план legacy REST, как раньше.
    story_id: str | None = None
    module: str | None = None


class ConfigUpdate(BaseModel):
    api_key: str | None = None
    model: str | None = None
    base_url: str | None = None
    auto_commit: bool | None = None
    agent_interval: int | None = None


class WebhookRegister(BaseModel):
    """Регистрация webhook для проекта."""

    project_name: str
    repo_url: str
    #: Обязателен: без него доставку push-события может подделать кто угодно (DEBT-075).
    secret: str = Field(min_length=1)
