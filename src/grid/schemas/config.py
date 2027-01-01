"""Optional persistent-memory runtime settings (host-owned identity)."""
from typing import Dict, Literal

from pydantic import BaseModel, ConfigDict, Field


class MemoryEmbeddingsConfig(BaseModel):
    """Semantic retrieval: which memories reach the prompt is decided by embeddings.

    The defaults were calibrated on real RU/EN memories: with Qwen3-Embedding-8B
    and its query instruction the wanted record ranked first for every request,
    while requests about something else stayed below 0.45.
    """
    provider: str | None = None       # key of providers:; None turns semantic retrieval off
    model: str = "qwen/qwen3-embedding-8b"
    query_instruction: str | None = None  # None: the one the default model was calibrated with
    min_similarity: float = Field(default=0.45, ge=-1.0, le=1.0)
    max_records: int = Field(default=6, ge=0, le=100)   # topical records in the prompt
    batch_size: int = Field(default=32, ge=1, le=512)


class MemoryConfig(BaseModel):
    enabled: bool = False
    backend: Literal["sqlite", "tencent", "hybrid"] = "sqlite"
    storage_path: str = ".grid/memory.sqlite"
    tencent_url: str = "http://127.0.0.1:8000"
    service_id: str = ""
    api_key_env: str | None = None
    auto_inject: bool = True
    auto_inject_tokens: int = Field(default=1000, ge=0, le=100000)
    extract_on_compact: bool = True
    extract_on_turn: bool = True      # distil each finished turn into memory
    snapshot_turns: bool = False      # ... and keep the exchange itself as an L0 record (the chat already does)
    extract_with_model: bool = True   # a model writes the turn's memories (heuristic only without a model)
    extract_model: str | None = None  # model key for it; default: compact.summary_model, else the agent's
    tenant_id: str = Field(default="default", min_length=1)
    team_id: str = "default"
    user_id: str = "default"
    agent_id: str = "grid"
    embeddings: MemoryEmbeddingsConfig = Field(default_factory=MemoryEmbeddingsConfig)


class VoiceSttConfig(BaseModel):
    """Speech recognition (STT): a local faster-whisper model or a remote provider.

    ``provider`` names an entry of the provider registry (``catalog/providers.yaml``
    or the config's ``providers`` section). Once it is set, transcription goes to
    that provider's OpenAI-compatible ``/audio/transcriptions`` endpoint with
    ``model`` as the model id; ``None``/``local``/``faster-whisper`` keeps the
    local faster-whisper engine, whose model is ``model`` or ``model_size``.

    So two fields are enough: ``provider`` and ``model``. Everything else
    (base URL, key, headers, timeout) comes from the provider definition, and
    an empty ``model`` falls back to that provider's working default. A literal
    ``api_key`` in YAML still works - it is accepted as an extra key rather than
    a schema field, so no secret shows up in the settings UI.
    """

    model_config = ConfigDict(extra="allow")

    backend: str = Field(
        default="faster-whisper",
        description=(
            "Where recognition runs: 'auto'/'local'/'faster-whisper' (local) or any "
            "remote provider key such as 'openai'/'openrouter'. A set `provider` "
            "always routes to the remote provider, so this usually stays default"
        ),
    )
    provider: str | None = Field(
        default=None,
        description=(
            "The one field that picks the source: None/'local'/'faster-whisper' keeps "
            "the local engine, any key of providers.yaml (openrouter, openai, chatgpt, "
            "opencode...) sends audio to that provider's /audio/transcriptions"
        ),
    )
    model: str | None = Field(
        default=None,
        description=(
            "One model field for both engines. Local faster-whisper: a size such as "
            "'tiny', 'small', 'large-v3-turbo'. Remote: a model id such as 'whisper-1' "
            "or 'openai/whisper-large-v3'; when empty, the provider's default is used"
        ),
    )
    model_size: str = Field(
        default="small",
        description="Legacy alias of `model` for the local engine; `model` wins when both are set",
    )
    device: str = Field(default="cuda", description="Local engine device: 'cuda' (falls back to CPU) or 'cpu'")
    device_index: int | list[int] | None = None
    compute_type: str = "int8_float16"
    language: str = Field(default="ru", description="Spoken language code sent to the engine")
    beam_size: int = 1
    initial_prompt: str | None = None
    base_url: str | None = Field(default=None, description="Overrides the provider's base URL")
    api_key_env: str | None = Field(default=None, description="Overrides the provider's key variable")
    timeout: float = Field(default=60.0, ge=0.0)


class VoiceTtsConfig(BaseModel):
    """Speech synthesis (TTS): a local Silero/Windows voice or a remote provider.

    ``provider`` names an entry of the provider registry; synthesis then goes to
    an OpenAI-compatible ``/audio/speech`` endpoint with ``model`` and ``voice``.
    Without it, ``backend`` selects the local ``silero``/``windows`` engine (or
    ``auto`` to choose one), where ``voice``/``speaker`` pick the Silero voice
    and ``model``/``model_path`` the model file.

    So two fields are enough: ``provider`` and ``voice`` (plus ``model`` when
    the provider's default is not wanted). A literal ``api_key`` in YAML still
    works - it is accepted as an extra key, not a schema field.
    """

    model_config = ConfigDict(extra="allow")

    backend: str = Field(
        default="silero",
        description=(
            "'auto', 'silero', 'windows' (local) or any provider key such as "
            "'openrouter'/'openai'. A set `provider` also routes to the remote provider"
        ),
    )
    provider: str | None = Field(
        default=None,
        description=(
            "The one field that picks the source: None/'silero'/'windows'/'auto' keeps "
            "the local engine, any key of providers.yaml sends the text to that "
            "provider's /audio/speech"
        ),
    )
    model: str | None = Field(
        default=None,
        description=(
            "One model field for both engines. Remote: 'tts-1', 'gpt-4o-mini-tts', "
            "'x-ai/grok-voice-tts-1.0' (the provider's default when empty). Local: a "
            "path to a Silero .pt model, same as `model_path`"
        ),
    )
    voice: str | None = Field(
        default=None,
        description=(
            "The voice, either engine. Local Silero: 'xenia', 'aidar', 'kseniya', "
            "'baya', 'eugene'. Remote: 'alloy', 'nova', 'echo', 'onyx', 'fable', "
            "'shimmer', 'ash', 'coral', 'sage', 'eve' (the provider's default when empty)"
        ),
    )
    model_path: str = "speech-text/model.pt"
    device: str = "cpu"
    speaker: str = Field(default="xenia", description="Legacy alias of `voice`; an explicit `voice` wins")
    sample_rate: int = Field(default=24000, ge=1000, le=192000)
    base_url: str | None = Field(default=None, description="Overrides the provider's base URL")
    api_key_env: str | None = Field(default=None, description="Overrides the provider's key variable")
    timeout: float = Field(default=60.0, ge=0.0)
    pronunciations: Dict[str, str] = Field(
        default_factory=dict,
        description="Words the engine mispronounces → how to say them; used by every engine",
    )


class VoiceConfig(BaseModel):
    """Voice in the web chat: recognition, synthesis and spoken-turn routing."""

    model_config = ConfigDict(extra="allow")

    enabled: bool = False
    decision_model: str | None = None
    auto_route: bool = False
    stt: VoiceSttConfig = Field(default_factory=VoiceSttConfig)
    tts: VoiceTtsConfig = Field(default_factory=VoiceTtsConfig)


class SearchEmbeddingConfig(BaseModel):
    """Dense-канал поиска по чатам: эмбеддинги через Embedder (OpenAI-совместимый API).

    По умолчанию провайдер не задан — dense выключен, поиск остаётся lexical.
    Разрешены только локальные (loopback) сервисы, пока админ явно не разрешит
    внешний провайдер флагом ``allow_external``: текст чатов наружу не уходит.
    """

    provider: str | None = None
    model: str = "local/multilingual-e5-small"
    query_instruction: str = ""
    dimensions: int | None = Field(default=None, ge=1, le=4096)
    timeout_seconds: float = Field(default=0.4, gt=0, le=30.0)
    batch_size: int = Field(default=32, ge=1, le=256)
    max_chars: int = Field(default=4000, ge=100, le=32000)
    allow_external: bool = False


class SearchRerankConfig(BaseModel):
    """Опциональный этап реранжирования; выключен по умолчанию."""

    enabled: bool = False
    provider: str | None = None
    model: str | None = None
    top_n: int = Field(default=20, ge=1, le=100)
    timeout_seconds: float = Field(default=0.8, gt=0, le=30.0)


class SearchConfig(BaseModel):
    """Гибридный поиск по чатам: производный индекс, лимиты и деградация.

    ``mode=lexical`` — только BM25 (FTS5); ``mode=hybrid`` — BM25 + dense через
    Embedder и слияние RRF. Без настроенной модели hybrid безопасно деградирует
    до lexical. Все лимиты — защита от DoS и больших индексов.
    """

    enabled: bool = True
    mode: Literal["lexical", "hybrid"] = "lexical"
    embedding: SearchEmbeddingConfig = Field(default_factory=SearchEmbeddingConfig)
    rerank: SearchRerankConfig = Field(default_factory=SearchRerankConfig)
    chunk_chars: int = Field(default=1200, ge=200, le=8000)
    chunk_max_chars: int = Field(default=1800, ge=200, le=16000)
    chunk_overlap: float = Field(default=0.15, ge=0.0, le=0.5)
    max_message_chars: int = Field(default=32000, ge=256, le=1_000_000)
    max_chunks_chat: int = Field(default=10000, ge=1, le=100000)
    max_chunks_user: int = Field(default=200000, ge=1, le=2_000_000)
    index_max_mb: int = Field(default=256, ge=1, le=4096)
    max_dense_scan: int = Field(default=50000, ge=1, le=1_000_000)
    #: Батч dense-скана: память на батч ≈ dense_batch_size × dims × 4 байт.
    dense_batch_size: int = Field(default=1024, ge=16, le=8192)
    #: Без numpy чистый Python допускается только для малого числа кандидатов;
    #: больше — быстрый явный degraded, без неограниченного скана.
    dense_pure_max: int = Field(default=512, ge=1, le=10000)
    #: Минимальный cosine для dense-кандидата; ниже — не считаем совпадением
    #: (иначе семантический канал отвечал бы на любой запрос).
    dense_min_similarity: float = Field(default=0.2, ge=0.0, le=1.0)
    #: Более высокий порог для dense-only выдачи (лексика ничего не нашла):
    #: без лексической опоры семантический шум на общих словах заметнее.
    dense_only_min_similarity: float = Field(default=0.7, ge=0.0, le=1.0)
    rate_burst: int = Field(default=10, ge=1, le=1000)
    rate_per_second: float = Field(default=5.0, gt=0, le=1000)
    rate_per_minute: int = Field(default=300, ge=1, le=100000)
    lexical_timeout_ms: int = Field(default=150, ge=1, le=5000)
    dense_timeout_ms: int = Field(default=400, ge=1, le=10000)
    rerank_timeout_ms: int = Field(default=800, ge=1, le=10000)
    query_timeout_ms: int = Field(default=1000, ge=1, le=20000)
    max_query_chars: int = Field(default=512, ge=1, le=4096)
    max_terms: int = Field(default=32, ge=1, le=128)
    max_results: int = Field(default=50, ge=1, le=200)
    max_offset: int = Field(default=200, ge=0, le=10000)
    snippet_chars: int = Field(default=320, ge=80, le=1000)
    query_cache_size: int = Field(default=256, ge=0, le=4096)
    query_cache_seconds: float = Field(default=300.0, gt=0, le=3600)
    debounce_seconds: float = Field(default=1.5, ge=0.0, le=60.0)
    backfill_pause_seconds: float = Field(default=0.01, ge=0.0, le=10.0)
