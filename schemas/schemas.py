"""
Legacy schemas for backward compatibility.
These are copies of the main schemas to avoid circular imports.
"""

from typing import List, Dict, Any, Optional, Union, Literal
import re

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from enum import Enum
from .action_policy import ActionPolicyConfig
from .config import MemoryConfig, VoiceConfig, VoiceSttConfig, VoiceTtsConfig, SearchConfig


class ToolType(str, Enum):
    """Tool types."""
    FUNCTION = "function"
    MCP = "mcp"
    AGENT = "agent"


class ProviderUsageLimits(BaseModel):
    """Optional quota or budget ceilings declared for a provider in config."""

    model_config = ConfigDict(extra="forbid")

    limit_usd: Optional[float] = Field(default=None, ge=0)
    day_usd: Optional[float] = Field(default=None, ge=0)
    week_usd: Optional[float] = Field(default=None, ge=0)
    month_usd: Optional[float] = Field(default=None, ge=0)
    tokens_per_5h: Optional[int] = Field(default=None, ge=1)
    tokens_per_day: Optional[int] = Field(default=None, ge=1)
    tokens_per_7d: Optional[int] = Field(default=None, ge=1)
    tokens_per_month: Optional[int] = Field(default=None, ge=1)
    responses_per_day: Optional[int] = Field(default=None, ge=1)


class ProviderUsageConfig(BaseModel):
    """How a provider's usage and quota are reported on the Usage page."""

    model_config = ConfigDict(extra="forbid")

    mode: Literal[
        "auto", "metered", "openrouter_key", "opencode_go", "chatgpt_wham", "claude_cli", "disabled"
    ] = Field(
        default="auto",
        description=(
            "How usage is shown for this provider: 'auto' chooses from auth/base_url and falls back "
            "to local metered usage; 'openrouter_key' queries OpenRouter's /key endpoint and includes "
            "local metered usage; 'opencode_go' reads each OpenCode Go key's quota windows; "
            "'metered' shows local token/response/cost accounting and any configured "
            "windows/limits; 'chatgpt_wham' and 'claude_cli' use their subscription telemetry; "
            "'disabled' hides usage details"
        ),
    )
    show_server_usage: bool = Field(
        default=True,
        description="Whether server-key usage from UsageStore is shown on the provider card",
    )
    limits: ProviderUsageLimits = Field(
        default_factory=ProviderUsageLimits,
        description="Optional budget/token ceilings declared in config for this provider",
    )
    windows: Dict[str, int] = Field(
        default_factory=dict,
        description="Optional token capacities by window name (e.g. five_hour, seven_day)",
    )
    note: Optional[str] = Field(
        default=None,
        description="Optional human-readable note shown on the Usage card",
    )


class ProviderWindowConfig(BaseModel):
    """One quota window a subscription reports: how long it is and how it behaves."""

    model_config = ConfigDict(extra="forbid")

    label: str = Field(default="", description="How the window is named for people; unset: its key")
    hours: float = Field(gt=0, description="The window's length in hours")
    anchored: bool = Field(
        default=False,
        description="Opens with the first use after the last period ended (a rolling window), else resets on a schedule",
    )


class ProviderSubscriptionConfig(BaseModel):
    """A provider that is a subscription lazy agents may spend, with the windows it reports.

    Declaring it is what makes a provider a subscription - not its vendor: any
    provider with this block is offered by the lazy page with these windows.
    A plan login (``auth: chatgpt``/``claude``) declares its windows itself.
    """

    model_config = ConfigDict(extra="forbid")

    label: str = Field(default="", description="The subscription's name for people; unset: the provider's label or name")
    windows: Dict[str, ProviderWindowConfig] = Field(
        default_factory=dict,
        description="The windows it meters, by the name its quota report uses (e.g. rolling, weekly, monthly)",
    )


class ProviderKeyConfig(BaseModel):
    """One credential of a provider.

    A provider lists its keys in the order they should be tried (``api_keys``),
    as an agent lists its models: a key that is out of quota, revoked or
    refused hands the request to the next one. ``name`` labels the key on the
    Usage page and in logs - it is never a secret and never shown with one.
    """

    model_config = ConfigDict(extra="forbid")

    name: str = Field(
        default="",
        description="How this key is named on the Usage page and in logs; unset: its variable or 'key N'",
    )
    api_key_env: Optional[str] = Field(
        default=None,
        description="The environment variable that holds this key",
    )
    api_key: Optional[str] = Field(
        default=None,
        description="The key itself (not recommended: it then lives in the config file)",
    )

    @model_validator(mode="after")
    def _exactly_one_source(self) -> "ProviderKeyConfig":
        if bool(self.api_key_env) == bool(self.api_key):
            raise ValueError("a provider key needs exactly one of api_key_env or api_key")
        return self


class ProviderConfig(BaseModel):
    """Configuration for LLM providers."""

    name: str = ""
    label: Optional[str] = Field(
        default=None,
        description=(
            "The provider's name for people, in pages and in the lazy agents' subscription picker. "
            "Unset: its name, then its key - no page keeps a list of vendor names of its own"
        ),
    )
    base_url: str
    kind: Optional[str] = Field(
        default=None,
        description=(
            "Optional provider kind shown to the interface. A custom value marks an "
            "OpenAI-compatible endpoint; such an endpoint declared by the operator may "
            "take a user's own key stored in the vault (never the operator's key)"
        ),
    )
    api_key_env: Optional[str] = None
    api_key: Optional[str] = None
    api_keys: List[ProviderKeyConfig] = Field(
        default_factory=list,
        description=(
            "The provider's keys in the order they are tried, as an agent lists its models: a key "
            "out of quota or refused hands the request to the next one. Unset: the single "
            "api_key/api_key_env above"
        ),
    )
    default_headers: Dict[str, str] = Field(default_factory=dict)
    timeout: int = Field(default=30, ge=1, le=300)
    max_retries: int = Field(default=2, ge=0, le=1000)
    auth: Literal["api_key", "chatgpt", "claude"] = Field(
        default="api_key",
        description=(
            "How requests are authorized: with an API key (default), with the user's ChatGPT plan "
            "(Sign in with ChatGPT, web_chat.chatgpt), or with the official Claude Code CLI login "
            "(auth: claude, core.claude_cli). ChatGPT uses the Responses API; Claude runs the CLI. "
            "Neither plan provider takes an API key from the environment"
        ),
    )
    operator_only: bool = Field(
        default=False,
        description=(
            "This provider serves the server's own calls only - the action policy's validator and "
            "the auto-router - and is never available to a user's agents, however their plan is "
            "configured. Its key is read from the operator's environment (core.credentials "
            "OperatorCredentials) and never reaches a user's own credentials or config"
        ),
    )
    claude_binary: Optional[str] = Field(
        default=None,
        description=(
            "Auth: claude only. The Claude Code CLI to run (name on PATH or a path). Unset: the "
            "'claude' binary, or GRID_CLAUDE_BINARY. Grid holds no Claude credential: the CLI's own "
            "subscription login authorizes every call, and API-key/cloud credentials are stripped "
            "from its environment"
        ),
    )
    price_source: Optional[str] = Field(
        default=None,
        description=(
            "The models.dev provider id whose prices apply to this provider's models "
            "(web_chat.prices); found by base_url when omitted"
        ),
    )
    usage: ProviderUsageConfig = Field(
        default_factory=ProviderUsageConfig,
        description="How this provider's usage and limits are reported on the Usage page",
    )
    subscription: Optional[ProviderSubscriptionConfig] = Field(
        default=None,
        description=(
            "Set when this provider is a subscription lazy agents may spend: its name and the quota "
            "windows it reports. Any provider may declare one; no page keeps a vendor list"
        ),
    )

    @field_validator("api_keys", mode="before")
    @classmethod
    def _bare_variable_names(cls, value: Any) -> Any:
        """``api_keys: [KEY_A, KEY_B]`` reads as a name-less key per variable."""
        if not isinstance(value, (list, tuple)):
            return value
        return [
            {"api_key_env": item} if isinstance(item, str) and not item.startswith("sk-") else item
            for item in value
        ]

    def keys(self) -> List["ProviderKeyConfig"]:
        """Every declared key in order.

        A top-level ``api_key``/``api_key_env`` beside ``api_keys`` is one more
        key, tried last: an operator who pastes a key into the file to unblock
        themselves gets it used instead of a server that refuses to start. It is
        skipped only when the list already names that variable or that secret.
        """
        declared = list(self.api_keys)
        if self.api_key_env or self.api_key:
            legacy = ProviderKeyConfig(
                name="config" if self.api_key and not self.api_key_env else "",
                api_key_env=self.api_key_env,
                api_key=self.api_key,
            )
            same = any(
                (legacy.api_key_env and key.api_key_env == legacy.api_key_env)
                or (legacy.api_key and key.api_key == legacy.api_key)
                for key in declared
            )
            if not same:
                declared.append(legacy)
        return declared


class ModelConfig(BaseModel):
    """Configuration for LLM models."""
    name: str
    provider: str
    policy_api: Literal["decisions", "chat"] = "decisions"
    temperature: float = Field(default=0.7, ge=0.0, le=2.0)
    max_tokens: int = Field(default=4000, ge=1, le=1_000_000)
    context_window: int = Field(
        default=128000, ge=1024,
        description="Model context window size in tokens. Used for auto-compact."
    )
    description: str = ""
    use_responses_api: bool = False
    reasoning: Optional[Dict[str, Any]] = None
    """Reasoning control. Use one of:
      reasoning: {effort: "none"}     — SDK-native (OpenAI reasoning_effort param)
      reasoning: {enabled: false}     — via extra_body (OpenRouter / any provider)
    """
    capabilities: List[str] = Field(default_factory=list)
    """Model capability flags used for modality-aware tool filtering.
    Examples: ["vision", "text", "code", "audio", "reasoning"]
    Models without this field are treated as ["text"] only.
    """
    request_timeout: Optional[float] = Field(default=None, gt=0, le=300)
    """Seconds one Decisions API request to this model may take (the action
    policy validator, the router). A slower request is abandoned, so a caller
    that retries - the policy validator does, within its own budget - gets a
    fresh attempt instead of waiting out a stalled one. Defaults to the
    provider's timeout.
    """
    response_timeout: Optional[float] = Field(default=None, gt=0)
    """Seconds one agent request to this model may take, from sending it to
    the last streamed event. Past it the request is abandoned and fails (to
    the next model of the agent, if any). The provider's timeout cannot do
    this: it bounds the pause between two chunks, and a model that keeps
    generating never pauses. Unset: no limit.
    """
    vision: Optional[bool] = None
    """Whether the model reads images; ``input_modalities`` says it for every kind
    of input and wins over this. Unset with no ``input_modalities``: what the
    model catalog knows (core.model_catalog), else unknown - an image is tried
    until the provider refuses it (core.fallback_model).
    """
    input_modalities: Optional[List[Literal["text", "image", "audio", "video", "pdf"]]] = None
    """What the model accepts as input besides text: ``image``, ``audio``,
    ``video``, ``pdf``. A request carrying one of them goes only to the models of
    the agent that accept it; when none does, the agent is told so in its place
    (core.fallback_model). Unset: ``vision``, then the model catalog
    (core.model_catalog); audio, video and PDF are sent only to a model known
    to take them.
    """
    modalities: Optional[List[Literal["text", "image"]]] = None
    """Output modalities to request, sent as ``modalities`` in the request body.
    ``[image, text]`` asks an image-generation model (OpenRouter
    google/gemini-*-image and alike) to answer with pictures; they are shown in
    the chat and stored with the answer (core.generated_images).
    """
    price: Optional[Dict[str, Any]] = None
    """Dollars per million tokens - ``{input, output, cache_read, cache_write}`` - for the
    cost of calls to this model (core.pricing). Overrides the price snapshot; a model
    that has neither is charged at ``unknown_price``.
    """
    prompt_cache: Optional[bool] = None
    """Ask the provider to cache the request prefix: ``cache_control`` at the top
    of the request body (OpenRouter's automatic caching). Claude caches only on
    request, and without it an agent pays full price for its whole context on
    every call. Unset: on for ``anthropic/`` models, off for the rest.
    """
    preserve_reasoning_content: bool = False
    """When True, reasoning_content from thinking-enabled models is preserved in
    assistant messages that contain tool_calls. Required for providers like
    Moonshot AI (kimi) that enable thinking by default and reject requests where
    reasoning_content is missing from the conversation history.
    """

    @model_validator(mode="after")
    def _answer_fits_the_window(self) -> "ModelConfig":
        # The answer shares the window with the request (core.compact reserves it).
        if self.max_tokens >= self.context_window:
            raise ValueError(
                f"max_tokens ({self.max_tokens}) must be below context_window ({self.context_window})"
            )
        return self


class ToolUserSetting(BaseModel):
    """Декларация одного пользовательского поля настройки инструмента.

    Объявляется в ``tools.
ключ>.user_settings`` конфига системы. Сервер отдаёт такие поля в
    capabilities попапа настроек чата только для инструментов, которые
    реально есть у агента, а значения хранит в обобщённых
    ``tool_settings`` предпочтений чата. ``model``/``effort`` — системные
    типы (опции строит сервер из каталога системы), ``enum`` — собственные
    опции автора инструмента; ``bool``/``int``/``string`` — скаляры.
    """

    kind: Literal["model", "effort", "enum", "bool", "int", "string"] = Field(
        description="Тип значения: системный (model/effort) или собственный скаляр."
    )
    # Область значения: "global" — одно значение на инструмент (легаси-flat),
    # "tier" — отдельное значение на каждый tier инструмента из его tiers
    # (ключ "" — базовый Default). Без scope поле становится tier только
    # для model/effort при непустых tiers; старый YAML без tiers — global.
    scope: Optional[Literal["global", "tier"]] = Field(
        default=None,
        description=(
            "Область model/effort: 'global' — одно значение (легаси), "
            "'tier' — значение на каждый tier инструмента. "
            "Без scope: 'tier' автоматически при наличии tiers, иначе 'global'."
        ),
    )
    label: Optional[str] = Field(
        default=None, description="Заголовок в интерфейсе; без него — из имени поля."
    )
    description: str = Field(default="", description="Подсказка к полю в интерфейсе.")
    default: Any = Field(
        default=None, description="Значение, когда пользователь ничего не выбрал."
    )
    options: Optional[List[Dict[str, Any]]] = Field(
        default=None,
        description="Опции enum: {'value','label'} или строки (нормализуются).",
    )
    minimum: Optional[float] = Field(default=None, description="Нижняя граница для int.")
    maximum: Optional[float] = Field(default=None, description="Верхняя граница для int.")
    strict: bool = Field(
        default=False,
        description="Строгий режим: неразрешимое значение — отказ, а не дефолт.",
    )

    @field_validator("options", mode="before")
    @classmethod
    def _normalize_options(cls, value: Any) -> Any:
        if value is None:
            return None
        if not isinstance(value, (list, tuple)):
            raise ValueError("options must be a list")
        normalized: List[Dict[str, Any]] = []
        seen: List[Any] = []
        for item in value:
            if isinstance(item, str):
                option = {"value": item, "label": item}
            elif isinstance(item, dict) and "value" in item:
                option = {
                    "value": item["value"],
                    "label": str(item.get("label", item["value"])),
                }
            else:
                raise ValueError("each option must be a string or an object with 'value'")
            if option["value"] in seen:
                raise ValueError(f"duplicate option value: {option['value']!r}")
            seen.append(option["value"])
            normalized.append(option)
        return normalized

    @model_validator(mode="after")
    def _check_declaration(self) -> "ToolUserSetting":
        # Tier-область осмысленна только для model/effort: скаляр на каждый
        # tier не несёт смысла и только раздул бы хранение.
        if self.scope == "tier" and self.kind not in ("model", "effort"):
            raise ValueError("scope 'tier' is only allowed for model/effort user settings")
        if self.kind == "enum" and not self.options:
            raise ValueError("an enum user setting needs non-empty options")
        if (
            self.minimum is not None
            and self.maximum is not None
            and self.minimum > self.maximum
        ):
            raise ValueError("minimum must not exceed maximum")
        if (
            self.kind == "enum"
            and self.default is not None
            and self.options
            and self.default not in [o["value"] for o in self.options]
        ):
            raise ValueError("the default of an enum user setting must be one of its options")
        return self

    def resolved_scope(self, tool_tiers: Any) -> str:
        """Эффективная область поля при tiers инструмента (None/{} — tiers нет).

        Явный scope всегда побеждает; без него model/effort при непустых
        tiers получают tier, остальные поля — global (прежняя логика).
        """
        if self.scope is not None:
            return self.scope
        if self.kind in ("model", "effort") and tool_tiers:
            return "tier"
        return "global"


class ToolConfig(BaseModel):
    """Configuration for tools."""
    type: ToolType
    name: Optional[str] = None
    description: str = ""
    prompt_addition: Optional[str] = None
    
    # For MCP tools
    server_command: Optional[List[str]] = None
    #: A tool package (core.tool_packages) relative to this config: the server is
    #: started from it where the agents' commands run, and server_command is not used.
    tool_package: Optional[str] = None
    env_vars: Optional[Dict[str, str]] = None
    add_working_directory: Optional[bool] = None

    # For orchestrate
    models: Optional[Union[str, List[str]]] = Field(
        default=None,
        description=(
            "orchestrate: the model keys its executors run on, in order - the first "
            "available one, then the next when a request fails. Unset: the default "
            "agent's model."
        ),
    )
    tiers: Optional[Dict[str, List[str]]] = Field(
        default=None,
        description=(
            "orchestrate: named model lists a caller picks by name (`tier`) - "
            "for example a cheap `fast` one for search and checks and a `strong` "
            "one for design. Each runs like `models`: the first available model, "
            "then the next. Without a tier, executors run on `models`."
        ),
    )
    model_choice: bool = Field(
        default=False,
        description=(
            "orchestrate: let the caller also pick one executor model by key (`model`) "
            "from `models` and the tiers; the list of them, with what each is, is "
            "added to the caller's instructions. Off: tiers only."
        ),
    )
    min_timeout_seconds: int = Field(
        default=600,
        ge=0,
        description=(
            "orchestrate: the least time an executor gets. A shorter `timeout_seconds` "
            "is raised to it: an estimate that is too tight stops an agent mid-work, "
            "while one that finishes early loses nothing to a longer limit."
        ),
    )
    max_timeout_seconds: Optional[int] = Field(
        default=None,
        ge=0,
        description=(
            "orchestrate: the most time a caller may give an executor; 0 is no limit. "
            "Unset: settings.agent_timeout."
        ),
    )
    resume_compact_tokens: int = Field(
        default=50000,
        ge=0,
        description=(
            "orchestrate: an executor continued by its context_id whose history is "
            "longer than this many tokens continues from a summary of it instead "
            "of the whole of it; 0 never summarizes."
        ),
    )
    max_parallel: int = Field(
        default=4,
        ge=1,
        description="parallel: how many calls of one parallel call run at once.",
    )
    # Декларативные пользовательские настройки этого инструмента (по чату):
    # сервер отдаёт их попапу только агентам, у которых инструмент есть,
    # и хранит выбранные значения в обобщённых tool_settings чата.
    user_settings: Optional[Dict[str, ToolUserSetting]] = Field(
        default=None,
        description=(
            "Declared per-chat user settings of this tool, by field name. "
            "Absent means the tool exposes no user settings."
        ),
    )

    # For agent tools
    target_agent: Optional[str] = None
    context_strategy: Optional[str] = None
    context_depth: Optional[int] = None
    include_tool_history: Optional[bool] = None


class AgentConfig(BaseModel):
    """Configuration for agents."""
    name: str
    model: Optional[Union[str, List[str]]] = Field(
        default=None,
        description=(
            "Model key or fallback chain. May be omitted when ``type`` names a "
            "type resolved through the active model profile."
        ),
    )
    type: Optional[str] = Field(
        default=None,
        description=(
            "Model type of the agent (for example fast or strong): resolved "
            "through the active model profile. Profiles define chains per type; "
            "the type itself is declared here, on the agent."
        ),
    )
    tools: List[str] = Field(default_factory=list)
    key_agent: bool = Field(
        default=True,
        description=(
            "Whether this agent acts as its system's key agent: it is given the "
            "cross-system tools to see the user's other systems and to delegate "
            "tasks to their key agents. The system's default agent is its key "
            "agent; set false to keep an agent to its own system."
        ),
    )
    base_prompt: str = "base"
    custom_prompt: Optional[str] = None
    system_skills: List[str] = Field(default_factory=list)
    description: str = ""
    routable: bool = Field(
        default=True,
        description="Whether the router may pick this agent for a user message. Disable for background agents."
    )
    mcp_enabled: bool = False
    auto_run_tools: Optional[List[Dict[str, Any]]] = Field(
        default=None, 
        description=(
            "Tools to run automatically on agent startup. Each item: {'name': 'tool_name', 'parameters': {}}. "
            "A function tool of the config runs even when it is not among the agent's tools. "
            "The batch runs in order, one step at a time, unless a step opts in to overlap: "
            "an item may add {'parallel': true} to run alongside the other opted-in steps "
            "(a step without it is a barrier - nothing runs while it does), and "
            "{'depends_on': ['earlier_step_name', ...]} to wait for earlier steps of the same "
            "batch and be skipped, with a reason, when one of them failed or was blocked. "
            "Results are injected in the batch's order, not in completion order."
        ),
    )
    parallel_tool_calls: bool = Field(
        default=False,
        description=(
            "Let the model emit several tool calls in one response. The calls "
            "still run one after another, in the order the model wrote them; "
            "the gain is one model turn per batch."
        ),
    )
    timeout: Optional[int] = Field(
        default=None,
        ge=0,
        le=7200,
        description=(
            "Execution timeout in seconds for this agent alone; 0 disables the "
            "timeout so a coordinating agent cannot be cut off mid-orchestration. "
            "Unset falls back to settings.agent_timeout."
        ),
    )
    max_turns: Optional[int] = Field(
        default=None,
        ge=0,
        le=300,
        description=(
            "Turn limit for this agent alone; 0 removes the limit so a "
            "coordinating agent cannot be cut off mid-orchestration. Unset "
            "falls back to settings.max_turns."
        ),
    )

    @field_validator("model")
    @classmethod
    def validate_model_chain(cls, value):
        """Accept one model key or a non-empty ordered fallback chain."""
        if value is None:
            return None
        if isinstance(value, str):
            if not value.strip():
                raise ValueError("Agent model must not be empty")
            return value
        cleaned = [str(model).strip() for model in value]
        if not cleaned or any(not model for model in cleaned):
            raise ValueError("Agent model fallback list must contain model keys")
        if len(cleaned) != len(set(cleaned)):
            raise ValueError("Agent model fallback list must not contain duplicates")
        return cleaned

    @field_validator("type")
    @classmethod
    def validate_type(cls, value):
        if value is None:
            return None
        text = str(value).strip()
        if not text:
            raise ValueError("Agent type must not be empty")
        return text

    @model_validator(mode="after")
    def require_model_or_type(self) -> "AgentConfig":
        if not self.type and not self.model_keys():
            raise ValueError("Agent needs either model or type")
        return self

    def model_keys(self) -> List[str]:
        """Return the configured model chain in request order."""
        if self.model is None:
            return []
        return [self.model] if isinstance(self.model, str) else list(self.model)

    @property
    def primary_model(self) -> str:
        """Model key used for metadata and context-window defaults."""
        keys = self.model_keys()
        return keys[0] if keys else ""


class AgentLoggingConfig(BaseModel):
    """Configuration for agent logging.

    Secure defaults: full-content (plaintext prompt/conversation) logging is
    off. An operator who wants verbose logs must opt in explicitly.
    """
    enabled: bool = False
    level: str = "redacted"
    save_prompts: bool = False
    save_conversations: bool = False
    save_executions: bool = False


class ImageProcessingConfig(BaseModel):
    """Configuration for image processing."""
    enabled: bool = True
    auto_resize: bool = True
    max_width: int = Field(default=512, ge=64, le=4096)
    max_height: int = Field(default=512, ge=64, le=4096)
    max_file_size_mb: int = Field(default=10, ge=1, le=100)
    jpeg_quality: int = Field(default=70, ge=1, le=100)
    max_images_per_request: int = Field(
        default=6,
        ge=1,
        le=100,
        description=(
            "Images sent with one model request, newest first; older ones are "
            "replaced by a note in that request and stay in the session. "
            "Providers cap this (often at 30), and every image slows the call."
        ),
    )


class IsolationConfig(BaseModel):
    """Configuration for agent isolation: one container per user.

    Every container also drops all Linux capabilities and cannot gain
    privileges (core.managers.container_manager); the limits below keep one
    user's agents from taking the whole machine.
    """
    enabled: bool = False
    type: str = "docker"
    image: str = "grid-agent:latest"
    memory: str = Field(default="2g", pattern=r"^[1-9][0-9]*[kmg]$", description="Memory a container may use, e.g. 2g")
    cpus: float = Field(default=2.0, gt=0, le=64, description="CPU cores a container may use")
    pids_limit: int = Field(default=512, ge=32, le=65536, description="Processes a container may run at once")
    cgroup_parent: Optional[str] = Field(
        default=None,
        description=(
            "The cgroup all containers go under, e.g. grid-users.slice: its limits bound every "
            "user together (utils.process_limits). GRID_CGROUP_PARENT overrides it."
        ),
    )


class ProjectToolsConfig(BaseModel):
    """Configuration for project-specific tools loading."""
    enabled: bool = False
    tools_directory: str = "./tools"
    base_tools: List[str] = Field(default_factory=list)


class Settings(BaseModel):
    """Global system settings."""
    action_policy: ActionPolicyConfig = Field(default_factory=ActionPolicyConfig)
    default_agent: str = "assistant"
    max_history: int = Field(default=15, ge=1, le=1000)
    # 0 removes the turn limit; per-agent `max_turns` overrides it.
    max_turns: int = Field(default=10, ge=0, le=300)
    # 0 disables the agent execution timeout; per-agent `timeout` overrides it.
    # It bounds an agent's own work: the time its delegates take is not counted
    # (core.deadlines), and each delegate is bounded by its own limit.
    agent_timeout: int = Field(default=900, ge=0, le=7200)
    enforce_delegate_limits: bool = Field(
        default=False,
        description=(
            "When True, cross-system calls (system_delegate) apply the target "
            "agent's/system's configured timeout and max_turns. When False (default), "
            "cross-system calls run without turn or time limits."
        ),
    )
    debug: bool = False
    mcp_enabled: bool = False
    project_tools: Optional[ProjectToolsConfig] = Field(default=None)
    working_directory: str = "."
    config_directory: str = "."
    logs_directory: Optional[str] = Field(
        default=None,
        description="Logs directory. When unset, defaults to ~/.grid/logs.",
    )
    allow_path_override: bool = True
    agent_logging: AgentLoggingConfig = Field(default_factory=AgentLoggingConfig)
    image_processing: ImageProcessingConfig = Field(default_factory=ImageProcessingConfig)
    tools_common_rules: Optional[str] = None
    allowed_models: Optional[List[str]] = Field(
        default=None,
        description="Whitelist of allowed model keys. If None or empty, all models are allowed."
    )
    max_tool_output: Optional[int] = Field(
        default=None,
        ge=100,
        description="Maximum tool output length in characters. None = no limit."
    )
    max_tool_output_tokens: Optional[int] = Field(
        default=None,
        ge=100,
        description="Maximum number of tokens in tool output. If exceeded, agent gets an error. None = no limit."
    )
    proxy: Optional[str] = Field(
        default=None,
        description="Proxy for all outgoing requests. Example: http://127.0.0.1:10809"
    )


class RoutedSystemConfig(BaseModel):
    """A Grid system the router can send a user message to."""
    config: str = Field(description="Path to the system's config.yaml, relative to this config file")
    requires: List[str] = Field(default_factory=list, description="External programs that must be on PATH, e.g. ffmpeg")
    description: str = Field(default="", description="What the system is for; the router picks by this text")
    admins_only: bool = Field(
        default=False,
        description="Only admins of a web chat with accounts see it, pick it or get it from the router",
    )


class RoutingConfig(BaseModel):
    """Automatic routing of a user message to a system and then to one of its agents."""
    model: Optional[str] = Field(
        default=None,
        description="Key from models: used as the router. Routing is off while unset."
    )
    api: Literal["chat", "decisions"] = Field(
        default="chat",
        description="'decisions' for decisions models (e.g. typesafe/jev-1.13), 'chat' for regular chat models"
    )
    systems: Dict[str, RoutedSystemConfig] = Field(
        default_factory=dict,
        description="Systems to choose from. Empty means only this config's own agents are routed."
    )
    default_system: Optional[str] = Field(
        default=None,
        description="System used when the router fails. Defaults to the first listed system."
    )
    systems_dir: Optional[str] = Field(
        default=None,
        description=(
            "Directory of systems created from the web chat (core.system_store), relative to this "
            "config file. Its published systems are routed like the ones listed in systems."
        ),
    )


class PersonalAgentsPolicy(BaseModel):
    """What users of a multi-user web chat may build their own agents from.

    A personal agent is derived from a template - an agent of a system listed
    here - and can only narrow it: the template's tools or fewer, one of the
    ``models`` (or the template's own), and the owner's instructions added to
    the template's prompt (web_chat.personal_agents).
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    templates: Dict[str, List[str]] = Field(
        default_factory=dict,
        description="System key -> keys of its agents users may start from",
    )
    models: List[str] = Field(
        default_factory=list,
        description="Model keys a user may choose besides the template's own",
    )
    max_agents: int = Field(default=20, ge=1, le=200)
    max_instructions_chars: int = Field(default=8000, ge=100, le=100_000)
    max_systems: int = Field(
        default=5, ge=0, le=50, description="Systems of their own agents one user may build; 0 offers none"
    )
    max_system_members: int = Field(
        default=6, ge=1, le=20, description="Agents one user system may hold"
    )


class UploadsPolicy(BaseModel):
    """Files users upload into their workspace from the web chat (web_chat.uploads)."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    max_file_mb: int = Field(
        default=32768,
        ge=1,
        le=102400,
        description="Largest file one upload may be; a chunked upload (web_chat.chunked_uploads) carries it in pieces",
    )
    max_files: int = Field(default=10, ge=1, le=100, description="Files one upload may carry")
    quota_mb: int = Field(
        default=1048576, ge=1, le=10485760, description="What a user's uploads/ may hold in all"
    )
    chunk_size_mb: int = Field(
        default=8,
        ge=1,
        le=64,
        description=(
            "How big one chunk of a resumable upload is, and the largest a client may ask for "
            "(web_chat.chunked_uploads); a session keeps the size it was opened with"
        ),
    )
    session_ttl_hours: int = Field(
        default=48,
        ge=1,
        le=168,
        description="How long an unfinished chunked upload survives without a byte; after that it is swept away",
    )


class UserLimitsPolicy(BaseModel):
    """How much one user of a multi-user web chat may run (web_chat.limits)."""

    model_config = ConfigDict(extra="forbid")

    running_turns: int = Field(
        default=2, ge=1, le=50, description="Turns one user may have running at once, across their chats"
    )
    turns_per_day: Optional[int] = Field(
        default=None, ge=1, description="Turns one user may start per UTC day; None for no daily limit"
    )
    tokens_per_day: Optional[int] = Field(
        default=None,
        ge=1,
        description="Model tokens (input plus output) one user's turns may spend per UTC day; None for no limit",
    )
    max_tokens_per_turn: Optional[int] = Field(
        default=None,
        ge=1,
        description="Model tokens (input plus output) one turn may spend; a turn past it stops at its next step",
    )
    usd_per_turn: Optional[float] = Field(
        default=None,
        gt=0,
        description=(
            "Dollars one turn's model calls may cost the operator; a turn past it stops at its next step. "
            "Calls on the user's own key or subscription are not counted (core.pricing)"
        ),
    )
    usd_per_day: Optional[float] = Field(
        default=None, gt=0, description="Dollars one user's calls may cost the operator per UTC day; None for no limit"
    )
    usd_per_month: Optional[float] = Field(
        default=None,
        gt=0,
        description="Dollars one user's calls may cost the operator per UTC calendar month; None for no limit",
    )
    storage_mb: Optional[int] = Field(
        default=None,
        ge=1,
        description=(
            "Disk all of one user's spaces may hold - their own, their projects' and their chats' "
            "(web_chat.space); past it no new turn starts until files are deleted. None for no limit"
        ),
    )


_NAME = r"^[a-z][a-z0-9_-]{0,31}$"


class TierPolicy(BaseModel):
    """What one plan of a multi-user web chat gets (web_chat.entitlements)."""

    model_config = ConfigDict(extra="forbid")

    label: str = Field(default="", description="How the plan is named in the interface")
    pool: Optional[str] = Field(
        default=None,
        pattern=_NAME,
        description=(
            "The key pool the operator pays for this plan's calls with: ``default`` is the providers' own "
            "keys, any other name is a key of the root ``pools``. None: the plan brings no key of its own"
        ),
    )
    own_credentials: List[str] = Field(
        default_factory=list,
        description=(
            "Credentials the user may add for themselves: provider presets (``openrouter``, ``openai``, "
            "``opencode-go``) or ``chatgpt``. A credential of the user's own wins over the pool"
        ),
    )
    models: List[str] = Field(
        default_factory=lambda: ["*"],
        description="Glob patterns of the models the plan may use, matched against a model's key and its name",
    )
    limits: Optional[UserLimitsPolicy] = Field(
        default=None, description="The plan's limits; the root ``user_limits`` when omitted"
    )


class PricingPolicy(BaseModel):
    """Where the cost of a model call comes from (core.pricing)."""

    model_config = ConfigDict(extra="forbid")

    prices_file: Optional[str] = Field(
        default=None,
        description="A models.dev price snapshot (python -m web_chat.prices refresh); beside the config when relative",
    )
    unknown_price: Optional[Dict[str, Any]] = Field(
        default=None,
        description=(
            "Dollars per million tokens - {input, output, cache_read, cache_write} - charged for a model "
            "that has no price, so a budget cannot be dodged with one nobody priced"
        ),
    )


class ReviewPolicy(BaseModel):
    """Reviews of agent answers: users report a bad one, admins examine it (web_chat.review)."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = Field(default=True, description="Whether users can file reviews of agent answers")
    reviews_per_day: int = Field(default=20, ge=1, le=1000, description="Reviews one user may file per UTC day")
    max_note_chars: int = Field(
        default=2000, ge=1, le=20000, description="Longest note a user may attach to a review"
    )
    admin_any_chat: bool = Field(
        default=False,
        description=(
            "Whether an admin may open a review on any user's conversation, without the user filing it; "
            "each such review is marked as opened by that admin and shown to the user"
        ),
    )
    auto_analyze: bool = Field(
        default=True,
        description=(
            "Whether a filed review is handed to the triage agents at once, without an admin "
            "asking for the analysis first"
        ),
    )
    first_request: str = Field(
        default=(
            "Разбери этот случай по материалам case/ и source/ и запиши предварительный "
            "отчёт через save_triage_report."
        ),
        max_length=20000,
        description=(
            "The first message the triage agents get with a filed review. It must fit both an "
            "answer reported in a chat and a report filed from a page of the site, so it names "
            "no particular kind of case"
        ),
    )
    config: str = Field(
        default="examples/context-review/config.yaml",
        description="The system config the triage agents run (the context-review system)",
    )
    agent: str = Field(default="reviewer", description="The agent of that config that triages a review")
    max_running: int = Field(
        default=2, ge=1, le=64, description="How many reviews the triage agents analyse at once"
    )


class GridConfig(BaseModel):
    """Complete Grid system configuration."""
    memory: MemoryConfig = Field(default_factory=MemoryConfig)
    search: SearchConfig = Field(default_factory=SearchConfig, description="Hybrid chat search index settings")
    settings: Settings = Field(default_factory=Settings)
    isolation: IsolationConfig = Field(default_factory=IsolationConfig)
    compact: "CompactConfig" = Field(default_factory=lambda: CompactConfig())
    providers_file: Optional[Union[str, List[str]]] = Field(
        default=None,
        description="Path or list of paths to external YAML provider registries (relative to this config)",
    )
    models_file: Optional[Union[str, List[str]]] = Field(
        default=None,
        description="Path or list of paths to external YAML model registries (relative to this config)",
    )
    providers: Dict[str, ProviderConfig] = Field(default_factory=dict)
    models: Dict[str, ModelConfig] = Field(default_factory=dict)
    tools: Dict[str, ToolConfig] = Field(default_factory=dict)
    agents: Dict[str, AgentConfig] = Field(default_factory=dict)
    prompt_templates: Dict[str, str] = Field(default_factory=dict)
    scenarios: Optional[Dict[str, Any]] = None
    voice: VoiceConfig = Field(
        default_factory=VoiceConfig,
        description="Web speech (STT/TTS providers and models) and voice routing settings",
    )
    routing: RoutingConfig = Field(default_factory=RoutingConfig, description="Automatic system and agent routing")
    personal_agents: PersonalAgentsPolicy = Field(
        default_factory=PersonalAgentsPolicy,
        description="Agents users of a multi-user web chat may build for themselves",
    )
    uploads: UploadsPolicy = Field(
        default_factory=UploadsPolicy,
        description="Files users upload into their workspace from the web chat",
    )
    user_limits: UserLimitsPolicy = Field(
        default_factory=UserLimitsPolicy,
        description="How much one user of a multi-user web chat may run",
    )
    review: ReviewPolicy = Field(
        default_factory=ReviewPolicy,
        description="Reviews of agent answers, filed by users and examined by admins",
    )
    pools: Dict[str, Dict[str, str]] = Field(
        default_factory=dict,
        description=(
            "Key pools: pool name -> {environment variable a provider asks for -> variable holding the pool's key}. "
            "A plan on the pool uses the replacement wherever a provider asks for the original"
        ),
    )
    tiers: Dict[str, TierPolicy] = Field(
        default_factory=dict,
        description="The plans users of a multi-user web chat are on; none keeps one plan for everybody",
    )
    default_tier: str = Field(
        default="new", pattern=_NAME, description="The plan of a user who has none assigned"
    )
    pricing: PricingPolicy = Field(default_factory=PricingPolicy)

    @model_validator(mode="before")
    @classmethod
    def _guard_unexpanded_registry_directives(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        for section_name in ("providers", "models"):
            section = data.get(section_name)
            if isinstance(section, dict) and ("use" in section or "refine" in section):
                raise ValueError(
                    f"'{section_name}' contains registry directives ('use'/'refine'); "
                    "expand the document with core.model_registry.resolve_document before GridConfig"
                )
        providers = data.get("providers")
        if isinstance(providers, dict):
            normalized_providers: Dict[str, Any] = {}
            for key, spec in providers.items():
                if isinstance(spec, dict) and not spec.get("name"):
                    spec = {**spec, "name": str(key)}
                normalized_providers[key] = spec
            data = {**data, "providers": normalized_providers}
        return data

    @field_validator("providers")
    @classmethod
    def _fill_provider_names(cls, v: Dict[str, ProviderConfig]) -> Dict[str, ProviderConfig]:
        for key, provider in v.items():
            if not provider.name:
                provider.name = str(key)
        return v
    
    @field_validator('agents')
    @classmethod
    def validate_agent_models(cls, v, info):
        """Validate that all agent models exist."""
        models = info.data.get('models', {})
        for agent_key, agent_config in v.items():
            for model_key in agent_config.model_keys():
                if model_key not in models:
                    raise ValueError(f"Model '{model_key}' for agent '{agent_key}' not found")
        return v
    
    @field_validator('agents')
    @classmethod
    def validate_agent_tools(cls, v, info):
        """Validate that all agent tools exist."""
        tools = info.data.get('tools', {})
        for agent_key, agent_config in v.items():
            for tool_name in agent_config.tools:
                if tool_name not in tools:
                    raise ValueError(f"Tool '{tool_name}' for agent '{agent_key}' not found")
        return v

    @model_validator(mode="after")
    def validate_tiers(self):
        """Tier and pool names are well formed and every tier's pool exists."""
        name = re.compile(_NAME)
        for pool in self.pools:
            if not name.fullmatch(pool) or pool == "default":
                raise ValueError(f"Pool name {pool!r} is not a lowercase name, or is the reserved 'default'")
        for tier_name, tier in self.tiers.items():
            if not name.fullmatch(tier_name):
                raise ValueError(f"Tier name {tier_name!r} is not a lowercase name")
            if tier.pool not in (None, "default") and tier.pool not in self.pools:
                raise ValueError(f"Tier '{tier_name}' uses pool '{tier.pool}', which is not defined under pools")
        if self.tiers and self.default_tier not in self.tiers:
            raise ValueError(f"default_tier '{self.default_tier}' is not one of the tiers: {', '.join(self.tiers)}")
        return self


class ImageUrl(BaseModel):
    """Image URL or base64 data."""
    url: str = Field(..., description="URL or base64-encoded image data (data:image/...;base64,...)")
    detail: Optional[Literal["auto", "low", "high"]] = Field(default="auto", description="Image detail level")


class ImageContent(BaseModel):
    """Image content part."""
    type: Literal["image_url"] = "image_url"
    image_url: ImageUrl


class TextContent(BaseModel):
    """Text content part."""
    type: Literal["text"] = "text"
    text: str


class FileImageContent(BaseModel):
    """File path image content (internal use)."""
    type: Literal["image_file"] = "image_file"
    file_path: str = Field(..., description="Local file path to image")
    detail: Optional[Literal["auto", "low", "high"]] = Field(default="auto", description="Image detail level")


ContentPart = Union[TextContent, ImageContent, FileImageContent]


class ContextMessage(BaseModel):
    """Message in conversation context with multimodal support."""
    role: str = Field(..., pattern=r'^(user|assistant|system)$')
    content: Union[str, List[ContentPart]] = Field(
        ...,
        description="Message content: string for text-only or list of content parts for multimodal"
    )
    timestamp: str
    metadata: Optional[Dict[str, Any]] = None

    def get_text_content(self) -> str:
        """Extract text content from message."""
        if isinstance(self.content, str):
            return self.content

        text_parts = []
        for part in self.content:
            if isinstance(part, TextContent):
                text_parts.append(part.text)
            elif isinstance(part, dict) and part.get("type") == "text":
                text_parts.append(part.get("text", ""))

        return " ".join(text_parts) if text_parts else "[multimodal content]"

    def get_images(self) -> List[Union[ImageContent, FileImageContent]]:
        """Extract image content from message."""
        if isinstance(self.content, str):
            return []

        images = []
        for part in self.content:
            if isinstance(part, (ImageContent, FileImageContent)):
                images.append(part)
            elif isinstance(part, dict) and part.get("type") in ["image_url", "image_file"]:
                if part.get("type") == "image_url":
                    images.append(ImageContent(**part))
                else:
                    images.append(FileImageContent(**part))

        return images

    def has_images(self) -> bool:
        """Check if message contains images."""
        return len(self.get_images()) > 0


class AgentExecution(BaseModel):
    """Agent execution tracking."""
    agent_name: str
    input_message: str
    start_time: float
    context_id: Optional[str] = None
    #: The turn this run belongs to, when the caller named one. Stored with the
    #: record so a run and its assistant message share one explicit join key.
    turn_id: Optional[str] = None
    end_time: Optional[float] = None
    output: Optional[str] = None
    error: Optional[str] = None
    tools_used: List[str] = Field(default_factory=list)
    token_usage: Optional[Dict[str, int]] = None


# =============================================================================
# COMPACT SYSTEM CONFIGURATION
# =============================================================================

class CompactMicroConfig(BaseModel):
    """Configuration for microcompact (tool result clearing)."""
    enabled: bool = True
    max_age_hours: float = Field(default=1.0, ge=0.1, description="Clear results older than this")
    gap_threshold_minutes: float = Field(
        default=60.0, ge=1.0,
        description="Minimum gap (min) since last assistant response for time-based microcompact"
    )
    preserve_last_n: int = Field(default=5, ge=1, description="Keep last N tool results")
    compactable_tools: List[str] = Field(
        default_factory=lambda: [
            "read_file", "read_text_file", "read_media_file",
            "list_directory", "list_directory_with_sizes", "directory_tree",
            "search_files", "execute_command",
            "web_fetch", "web_search",
            "git_diff", "git_log"
        ],
        description="Tools whose results can be cleared"
    )


class CompactAutoConfig(BaseModel):
    """Configuration for automatic compaction trigger."""
    enabled: bool = True
    max_context_tokens: int = Field(
        default=160_000,
        ge=0,
        description="Ceiling on the auto-compact threshold, however large the model's "
        "window: past this many estimated session tokens the context is summarized "
        "even on a 1M-token window, so a request never grows past what a model can "
        "still answer in (and a summarizer can read). 0 disables the ceiling.",
    )
    buffer_tokens: int = Field(
        default=13000,
        ge=1000,
        description="Tokens kept free beside the model's answer (its max_tokens, reserved apart): "
        "instructions, tool schemas and a margin",
    )
    warning_buffer_tokens: int = Field(default=20000, ge=1000, description="Buffer before warning threshold")
    error_buffer_tokens: int = Field(default=20000, ge=1000, description="Buffer before error threshold")
    manual_buffer_tokens: int = Field(default=3000, ge=100, description="Buffer before hard lock (manual compact)")
    max_output_tokens_for_summary: int = Field(default=20000, ge=1000, description="Reserve tokens for LLM summary")
    max_consecutive_failures: int = Field(default=3, ge=1, description="Circuit breaker: max consecutive errors")


class CompactConfig(BaseModel):
    """Complete configuration for the compact system.
    
    Compact manages context window limits through intelligent compaction:
    - Microcompact: Tool result clearing for token efficiency
    - Auto Compact: Automatic triggering on threshold
    - Reactive Compact: Handle context_length_exceeded errors
    """
    enabled: bool = True
    micro: CompactMicroConfig = Field(default_factory=CompactMicroConfig)
    auto: CompactAutoConfig = Field(default_factory=CompactAutoConfig)
    
    # Model for summarization (optional, uses default if None)
    summary_model: Optional[str] = None
    summary_max_output_tokens: int = Field(default=20000, ge=1000)


GridConfig.model_rebuild()
