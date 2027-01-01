from __future__ import annotations

from functools import lru_cache
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field


@lru_cache(maxsize=1)
def config_schema() -> Dict[str, Any]:
    """The JSON schema of a config file (schemas.GridConfig)."""
    from schemas import GridConfig

    return GridConfig.model_json_schema()


class PrepareAgentRequest(BaseModel):
    """Warm one agent. ``system_key`` defaults to the catalog's default system."""

    agent_key: str = Field(..., min_length=1)
    system_key: Optional[str] = None


class SettingsStructuredUpdateRequest(BaseModel):
    """``target`` names the file (web_chat.deployment.config_files); none is the default system's."""

    config: Dict[str, Any]
    target: Optional[str] = None
    revision: Optional[str] = None


class SettingsYamlUpdateRequest(BaseModel):
    yaml_content: str
    target: Optional[str] = None
    revision: Optional[str] = None


class SettingsModelChainUpdateRequest(BaseModel):
    """Узкая запись цепочки одного агента: порядок задаёт клиент, ревизию даёт GET.

    ``target`` — ключ файла настроек; без него — система по умолчанию
    развертывания (админ) или первый доступный пресет (аккаунт),
    ``revision`` обязателен: запись по устаревшей ревизии получает 409.
    """

    agent_key: str = Field(..., min_length=1)
    model_keys: List[str] = Field(..., min_length=1)
    revision: str = Field(..., min_length=1)
    target: Optional[str] = None


class ConversationRenameRequest(BaseModel):
    title: str = Field(min_length=1, max_length=120)


class UiStateRequest(BaseModel):
    """The local choices of a presented interface, saved without a model call.

    ``state_revision`` is the revision the page is updating: a different stored
    one means another tab (or the submit) already moved the state, and the
    server answers with the current values instead of overwriting them.
    ``request_id`` makes a retry of the same save a no-op.
    """

    values: Dict[str, Any]
    state_revision: int = Field(ge=0)
    request_id: str = Field(min_length=1, max_length=64)


class BranchRequest(BaseModel):
    """The user message a new branch replaces (its ``message_id``)."""

    message_id: str = Field(min_length=1, max_length=64)


class MigrationRequest(BaseModel):
    """A reference-only bootstrap: the dry-run token plus an explicit confirmation.

    ``confirm`` must be true and ``plan_token`` must be the one from
    ``GET /api/chat/conversations/{id}/migration``; both are required, and the
    server recomputes the plan so a changed conversation refuses the token.
    """

    plan_token: str = Field(min_length=16, max_length=128)
    confirm: bool = False


class ConversationCreateRequest(BaseModel):
    """``None`` on either key means the router decides per message; on
    ``workspace``, the chat works in the space's own workspace."""

    system_key: Optional[str] = None
    agent_key: Optional[str] = None
    workspace: Optional[str] = Field(default=None, max_length=4096)
    project_id: Optional[str] = Field(default=None, max_length=64)
    #: Where the new chat's tools act from its very first turn (core.factory.execution):
    #: "cloud", or "device:<id>". Absent is the server, which is what a chat that
    #: says nothing works on - a page that leaves the choice out never moves one.
    execution_target: Optional[str] = Field(default=None, max_length=80)
    execution_workdir: Optional[str] = Field(default=None, max_length=4096)


class ProjectCreateRequest(BaseModel):
    """A new project; ``parent_id`` nests it (at most three levels deep)."""

    title: str = Field(min_length=1, max_length=120)
    parent_id: Optional[str] = Field(default=None, max_length=64)
    description: Optional[str] = Field(default=None, max_length=4000)


class ProjectUpdateRequest(BaseModel):
    """Only the keys given change; ``parent_id=None`` moves a project to the root."""

    title: Optional[str] = Field(default=None, min_length=1, max_length=120)
    parent_id: Optional[str] = Field(default=None, max_length=64)
    description: Optional[str] = Field(default=None, max_length=4000)
    notes: Optional[str] = Field(default=None, max_length=32768)
    archived: Optional[bool] = None


class ConversationProjectRequest(BaseModel):
    """Which project a chat belongs to; ``None`` detaches it."""

    project_id: Optional[str] = Field(default=None, max_length=64)


class ContinueRequest(BaseModel):
    """What a continued chat starts from: the source chat's plan, or its tail."""

    strategy: Literal["plan", "tail"] = "plan"


class PushSubscribeRequest(BaseModel):
    """One browser's push subscription, as ``PushSubscription.toJSON()`` gives it."""

    subscription: Dict[str, Any]


class PushUnsubscribeRequest(BaseModel):
    """Which browser to forget: its push endpoint is its identity."""

    endpoint: str = Field(min_length=1, max_length=2048)


class WorkspaceRequest(BaseModel):
    """The directory a chat works in, as a full path on the server."""

    path: str = Field(min_length=1, max_length=4096)


class ModelPreferencesUpdateRequest(BaseModel):
    """Полная замена карты предпочтений модели чата (v2): targets per system/agent + orchestrate.

    ``revision`` — отпечаток карты из GET: запись по устаревшей ревизии
    получает 409. Обычный send сообщения карту не меняет — это единственный
    путь записи предпочтений чата.
    """

    revision: str = Field(..., min_length=1)
    targets: Dict[str, Dict[str, Dict[str, Any]]] = Field(default_factory=dict)
    orchestrate: Optional[Dict[str, Any]] = None
    # Обобщённые настройки инструментов {system:{tool:{field:value}}}.
    # Поля scope=tier дополнительно несут вложенный tiers:{имя|"" :{field:value}}.
    # None (поле опущено старым клиентом) — generic-значения не трогаем;
    # {} — явный сброс; значения orchestrate здесь побеждают поле orchestrate
    # той же системы ({} там — сброс записи системы в Auto).
    tool_settings: Optional[Dict[str, Dict[str, Dict[str, Any]]]] = None


class ExecutionRequest(BaseModel):
    """Where a chat's tools act: ``cloud``, the server, or ``device:<id>``.

    ``workdir`` is the folder on that device. It is optional, and the three
    cases are the whole point of the switch: **absent** keeps the folder the
    chat last worked in on that target - so ``node -> cloud -> node`` comes
    back where the user left it, never in the folder the node booted in -
    ``""`` asks for the device's own folder, and a path sets it.
    """

    target: str = Field(default="cloud", max_length=80)
    workdir: Optional[str] = Field(default=None, max_length=4096)


class ActionReviewRequest(BaseModel):
    decision: Literal["approve", "deny"]
