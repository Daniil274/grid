from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from core.fallback_model import (
    AllModelsFailedError,
    FallbackModel,
    can_fallback,
    ModelCandidate,
    ModelSelection,
    model_selection,
    selected_model_key,
)


class FakeModel:
    def __init__(self, *, response=None, response_error=None, events=(), stream_error=None):
        self.response = response
        self.response_error = response_error
        self.events = list(events)
        self.stream_error = stream_error
        self.response_settings = []
        self.stream_settings = []
        self.response_tools = []
        self.stream_tools = []
        self.last_kwargs = {}

    async def get_response(self, *args, **kwargs):
        settings = args[2] if len(args) >= 3 else kwargs["model_settings"]
        self.response_settings.append(settings)
        self.response_tools.append(args[3] if len(args) >= 4 else kwargs.get("tools"))
        self.last_kwargs = kwargs
        if self.response_error:
            raise self.response_error
        return self.response

    async def stream_response(self, *args, **kwargs):
        settings = args[2] if len(args) >= 3 else kwargs["model_settings"]
        self.stream_settings.append(settings)
        self.stream_tools.append(args[3] if len(args) >= 4 else kwargs.get("tools"))
        for event in self.events:
            yield event
        if self.stream_error:
            raise self.stream_error


def _candidate(key, model):
    return ModelCandidate(key=key, model=model, settings=SimpleNamespace(key=key))


@pytest.mark.asyncio
async def test_get_response_uses_models_left_to_right_and_their_settings():
    primary = FakeModel(response_error=RuntimeError("primary unavailable"))
    backup = FakeModel(response="ok")
    model = FallbackModel([
        _candidate("primary", primary),
        _candidate("backup", backup),
    ])

    result = await model.get_response(None, "input", SimpleNamespace(key="outer"))

    assert result == "ok"
    assert [settings.key for settings in primary.response_settings] == ["primary"]
    assert [settings.key for settings in backup.response_settings] == ["backup"]


@pytest.mark.asyncio
async def test_stream_discards_initial_lifecycle_events_before_fallback():
    primary = FakeModel(events=[SimpleNamespace(type="response.created")], stream_error=RuntimeError("connection reset by peer"))
    backup = FakeModel(events=["complete", "done"])
    model = FallbackModel([
        _candidate("primary", primary),
        _candidate("backup", backup),
    ])

    events = [event async for event in model.stream_response(
        system_instructions=None,
        input="input",
        model_settings=SimpleNamespace(key="outer"),
        tools=[],
        output_schema=None,
        handoffs=[],
        tracing=None,
        previous_response_id=None,
        conversation_id=None,
        prompt=None,
    )]

    assert events == ["complete", "done"]
    assert [settings.key for settings in primary.stream_settings] == ["primary"]
    assert [settings.key for settings in backup.stream_settings] == ["backup"]


async def test_stream_delivers_content_before_provider_finishes():
    import asyncio
    release = asyncio.Event()

    class SlowModel(FakeModel):
        async def stream_response(self, *args, **kwargs):
            yield "first token"
            await release.wait()
            yield "last token"

    model = FallbackModel([_candidate("primary", SlowModel())])
    stream = model.stream_response(model_settings=None)
    try:
        assert await asyncio.wait_for(anext(stream), 1) == "first token"
        release.set()
        assert await anext(stream) == "last token"
    finally:
        await stream.aclose()


async def test_failure_after_content_does_not_mix_candidates():
    backup = FakeModel(events=["replacement"])
    model = FallbackModel([
        _candidate("primary", FakeModel(events=["partial"], stream_error=RuntimeError("broken"))),
        _candidate("backup", backup),
    ])
    stream = model.stream_response(model_settings=None)
    assert await anext(stream) == "partial"
    with pytest.raises(RuntimeError, match="broken"):
        await anext(stream)
    assert not backup.stream_settings


@pytest.mark.asyncio
async def test_all_models_failed_reports_each_candidate():
    model = FallbackModel([
        _candidate("primary", FakeModel(response_error=RuntimeError("rate limit exceeded"))),
        _candidate("backup", FakeModel(response_error=RuntimeError("upstream unavailable"))),
    ])

    with pytest.raises(AllModelsFailedError, match="primary.*backup"):
        await model.get_response(None, "input", SimpleNamespace(key="outer"))


@pytest.mark.asyncio
async def test_a_credential_refused_while_signing_is_reported_as_itself_not_as_a_connection_error():
    from openai import APIConnectionError

    from core.credentials import CredentialError, credential_error_in

    def connection_error(reason):
        # What the OpenAI SDK raises when httpx's auth flow raised CredentialError.
        try:
            try:
                raise CredentialError(reason)
            except CredentialError as cause:
                raise APIConnectionError(request=None) from cause
        except APIConnectionError as error:
            return error

    first = FakeModel(response_error=connection_error("Your opencode-go credential cannot be used right now. Reconnect it in the settings."))
    second = FakeModel(response_error=connection_error("Sign in with ChatGPT in the settings to use it."))
    model = FallbackModel([_candidate("glm-flash", first), _candidate("gpt-6-luna", second)])

    with pytest.raises(AllModelsFailedError) as failed:
        await model.get_response(None, "input", SimpleNamespace(key="outer"))

    assert "Connection error" not in str(failed.value)
    assert "glm-flash: CredentialError: Your opencode-go credential" in str(failed.value)
    assert "gpt-6-luna: CredentialError: Sign in with ChatGPT" in str(failed.value)
    assert credential_error_in(RuntimeError("plain")) is None


# -- only technical failures may move a request to another model -----------------

def test_policy_refusal_is_never_a_fallback_reason():
    from core.fallback_model import can_fallback

    for error in (
        RuntimeError("policy_deny: write to outside the workspace"),
        RuntimeError("Action declined by the user"),
        RuntimeError("content_filter triggered: safety"),
        RuntimeError("You are not allowed to run this command"),
        # An unrecognised error fails closed: it may be a refusal, not an outage.
        RuntimeError("unexpected parser state"),
    ):
        assert can_fallback(error) is False, str(error)


def test_technical_unavailability_is_a_fallback_reason():
    import asyncio

    import httpx
    from openai import APIConnectionError, APIStatusError, RateLimitError

    from core.fallback_model import can_fallback

    def response(code):
        return httpx.Response(code, request=httpx.Request("POST", "https://example.test/v1"))

    assert can_fallback(APIStatusError("x", response=response(429), body=None)) is True
    assert can_fallback(APIStatusError("x", response=response(503), body=None)) is True
    # A provider's 400 is its verdict on the request as sent to it: the next
    # model of the chain may take the same request without change.
    assert can_fallback(APIStatusError("x", response=response(400), body=None)) is True
    assert can_fallback(asyncio.TimeoutError()) is True
    assert can_fallback(httpx.ConnectError("connection error")) is True
    assert can_fallback(APIConnectionError(request=None)) is True
    # CLI backends report quota exhaustion as text.
    assert can_fallback(RuntimeError("You've hit your limit \u00b7 resets 3pm")) is True
    assert can_fallback(RuntimeError("usage limit reached for this subscription")) is True
    assert can_fallback(RateLimitError("x", response=response(429), body=None)) is True
    assert can_fallback(RuntimeError("The Claude Code CLI exited with status 1.")) is True
    assert can_fallback(RuntimeError("Claude Code CLI 'claude' was not found on PATH.")) is True

    # Account-level limits arrive as words on a bare APIError (no status_code
    # on a streaming error chunk) or named only by the exception class.
    assert can_fallback(_bare_api_error(
        "The ChatGPT user has reached their Subscription Sharing usage limit. "
        "Ask the user to try again after their usage limit resets or use an API key instead."
    )) is True
    assert can_fallback(_bare_api_error("Your subscription has ended. Please upgrade your plan.")) is True
    assert can_fallback(RuntimeError("subscription expired for this account")) is True
    assert can_fallback(RuntimeError("billing quota exceeded for this key")) is True
    assert can_fallback(RuntimeError("insufficient balance")) is True


class GoUsageLimit(Exception):
    pass


def test_a_limit_named_only_by_the_exception_class_falls_back():
    assert can_fallback(GoUsageLimit()) is True
    assert can_fallback(GoUsageLimit("plan usage exhausted")) is True


def _bare_api_error(message):
    # Как бросает openai SDK из SSE error-chunk: голый APIError без status_code.
    import httpx
    from openai import APIError

    return APIError(
        message,
        request=httpx.Request("POST", "https://example.invalid/v1/responses"),
        body=None,
    )


_SUBSCRIPTION_LIMIT = (
    "The ChatGPT user has reached their Subscription Sharing usage limit. "
    "Ask the user to try again after their usage limit resets or use an API key instead."
)


def _reasoning_prefix():
    # Порядок SSE ChatGPT перед error-chunk: lifecycle, reasoning-item, reasoning-текст.
    return [
        SimpleNamespace(type="response.created"),
        SimpleNamespace(type="response.in_progress"),
        SimpleNamespace(
            type="response.output_item.added",
            item=SimpleNamespace(type="reasoning", summary=[]),
        ),
        SimpleNamespace(type="response.reasoning_summary_part.added", part=SimpleNamespace(type="summary_text", text="")),
        SimpleNamespace(type="response.reasoning_summary_text.delta", delta="Planning the answer"),
    ]


@pytest.mark.asyncio
async def test_reasoning_prefix_then_subscription_limit_falls_back_without_mixing():
    primary = FakeModel(events=_reasoning_prefix(), stream_error=_bare_api_error(_SUBSCRIPTION_LIMIT))
    backup = FakeModel(events=[
        SimpleNamespace(type="response.created"),
        SimpleNamespace(type="response.output_text.delta", delta="kimi answer"),
    ])
    model = FallbackModel([
        _candidate("gpt-spent", primary),
        _candidate("kimi", backup),
    ])

    selection = ModelSelection()
    keys = []
    with model_selection(selection):
        events = await _stream_events(model)
        keys.append(selected_model_key())

    # Буфер primary (reasoning) отброшен: потребитель видит только поток kimi.
    assert [getattr(event, "type", None) for event in events] == [
        "response.created", "response.output_text.delta",
    ]
    assert backup.stream_settings and primary.stream_settings
    assert keys == ["kimi"]
    assert selection.key == "kimi"
    failures = selection.take_failures()
    assert [failure.key for failure in failures] == ["gpt-spent"]


@pytest.mark.asyncio
async def test_empty_text_delta_then_limit_falls_back():
    primary = FakeModel(
        events=[
            SimpleNamespace(type="response.created"),
            SimpleNamespace(type="response.output_item.added", item=SimpleNamespace(type="message", content=[])),
            SimpleNamespace(type="response.content_part.added", part=SimpleNamespace(type="output_text", text="")),
            SimpleNamespace(type="response.output_text.delta", delta=""),
        ],
        stream_error=_bare_api_error(_SUBSCRIPTION_LIMIT),
    )
    backup = FakeModel(events=[SimpleNamespace(type="response.output_text.delta", delta="reserve answer")])
    model = FallbackModel([
        _candidate("gpt-spent", primary),
        _candidate("kimi", backup),
    ])

    events = await _stream_events(model)

    assert [getattr(event, "delta", None) for event in events] == ["reserve answer"]
    assert backup.stream_settings


@pytest.mark.asyncio
async def test_response_failed_with_limit_after_reasoning_falls_back():
    failed = SimpleNamespace(
        type="response.failed",
        response=SimpleNamespace(error=SimpleNamespace(
            code="rate_limit_exceeded", message=_SUBSCRIPTION_LIMIT,
        )),
    )
    primary = FakeModel(events=[*_reasoning_prefix(), failed])
    backup = FakeModel(events=[SimpleNamespace(type="response.output_text.delta", delta="kimi answer")])
    model = FallbackModel([
        _candidate("gpt-spent", primary),
        _candidate("kimi", backup),
    ])

    events = await _stream_events(model)

    assert [getattr(event, "delta", None) for event in events] == ["kimi answer"]
    assert backup.stream_settings


@pytest.mark.asyncio
async def test_visible_text_still_commits_so_a_later_limit_does_not_mix():
    primary = FakeModel(
        events=[
            SimpleNamespace(type="response.created"),
            SimpleNamespace(type="response.reasoning_summary_text.delta", delta="Planning"),
            SimpleNamespace(type="response.output_text.delta", delta="partial answer"),
        ],
        stream_error=_bare_api_error(_SUBSCRIPTION_LIMIT),
    )
    backup = FakeModel(events=[SimpleNamespace(type="response.output_text.delta", delta="reserve answer")])
    model = FallbackModel([
        _candidate("primary", primary),
        _candidate("backup", backup),
    ])

    stream = model.stream_response(model_settings=None)
    seen = [await anext(stream), await anext(stream), await anext(stream)]
    from openai import APIError as _BareAPIError

    with pytest.raises(_BareAPIError):
        await anext(stream)

    # Reasoning+видимый текст уже у потребителя: вторая модель не подмешивается.
    assert [getattr(event, "type", None) for event in seen] == [
        "response.created", "response.reasoning_summary_text.delta", "response.output_text.delta",
    ]
    assert not backup.stream_settings


@pytest.mark.asyncio
async def test_a_policy_refusal_stops_the_chain_and_the_backup_is_not_called():
    backup = FakeModel(response="would leak past the policy")
    model = FallbackModel([
        _candidate("primary", FakeModel(response_error=RuntimeError("policy_deny: rm -rf"))),
        _candidate("backup", backup),
    ])

    with pytest.raises(RuntimeError, match="policy_deny"):
        await model.get_response(None, "input", SimpleNamespace(key="outer"))

    assert backup.response_settings == []


@pytest.mark.asyncio
async def test_a_policy_refusal_in_a_stream_is_propagated_not_retried():
    backup = FakeModel(events=["replacement"])
    model = FallbackModel([
        _candidate("primary", FakeModel(events=[SimpleNamespace(type="response.created")],
                                        stream_error=RuntimeError("policy_filter: blocked by the chat filter"))),
        _candidate("backup", backup),
    ])

    stream = model.stream_response(model_settings=None)
    with pytest.raises(RuntimeError, match="policy_filter"):
        await anext(stream)
    assert backup.stream_settings == []


async def _stream_events(model, **kwargs):
    return [event async for event in model.stream_response(model_settings=None, **kwargs)]


@pytest.mark.asyncio
async def test_a_quota_limit_moves_to_the_next_model_with_the_same_request():
    primary = FakeModel(response_error=RuntimeError("rate limit exceeded: try again later"))
    backup = FakeModel(response="ok")
    model = FallbackModel([
        _candidate("opus-5-5", primary),
        _candidate("gpt-6-luna", backup),
    ])
    tools = [SimpleNamespace(name="bash_tool")]
    settings = SimpleNamespace(key="outer", parallel_tool_calls=True)

    result = await model.get_response(
        SimpleNamespace(model="opus-5-5"),
        [{"role": "user", "content": "work"}],
        settings,
        tools=tools,
        previous_response_id="resp-1",
        conversation_id="chat-of-tenant-a",
    )

    assert result == "ok"
    # Each model gets its own settings, as the SDK expects.
    assert [s.key for s in primary.response_settings] == ["opus-5-5"]
    # Same tools, tenant context and response chain: only the model changed.
    assert backup.last_kwargs["tools"] is tools
    assert backup.last_kwargs["previous_response_id"] == "resp-1"
    assert backup.last_kwargs["conversation_id"] == "chat-of-tenant-a"
    assert [s.key for s in backup.response_settings] == ["gpt-6-luna"]


@pytest.mark.asyncio
async def test_a_provider_failure_event_is_retried_and_its_code_is_reported():
    from types import SimpleNamespace as NS

    failed = NS(type="response.failed", response=NS(error=NS(code="server_error", message="upstream unavailable")))
    backup = FakeModel(events=["complete"])
    model = FallbackModel([
        _candidate("primary", FakeModel(events=[failed])),
        _candidate("backup", backup),
    ])

    assert await _stream_events(model) == ["complete"]
    assert backup.stream_settings


@pytest.mark.asyncio
async def test_a_refusal_reported_as_a_failure_event_is_not_retried():
    from types import SimpleNamespace as NS

    refused = NS(type="response.failed", response=NS(error=NS(code="content_policy", message="content_filter")))
    backup = FakeModel(events=["replacement"])
    model = FallbackModel([
        _candidate("primary", FakeModel(events=[refused])),
        _candidate("backup", backup),
    ])

    with pytest.raises(Exception, match="content_policy"):
        await _stream_events(model)
    assert backup.stream_settings == []


@pytest.mark.asyncio
async def test_a_non_technical_error_is_final_even_if_the_primary_is_down():
    backup = FakeModel(response="ok")
    model = FallbackModel([
        _candidate("primary", FakeModel(response_error=ValueError("malformed tool call from the caller"))),
        _candidate("backup", backup),
    ])
    with pytest.raises(ValueError):
        await model.get_response(None, "input", SimpleNamespace(key="outer"))
    assert backup.response_settings == []


@pytest.mark.asyncio
async def test_a_shortened_chain_names_the_models_it_never_tried():
    """The failure of the last candidate must not read as "this model is broken"
    when the chain was already cut: a model skipped for want of a key is the
    reason the run died, and the person cannot fix what is not named."""
    only = FakeModel(response_error=RuntimeError(
        "The ChatGPT user has reached their Subscription Sharing usage limit."
    ))
    model = FallbackModel(
        [_candidate("gpt-6-luna", only)],
        skipped=[
            ("kimi-k3.1-pro", "model 'kimi-k3.1-pro' has no usable credential (provider 'kimi')"),
            ("deepseek-flash-latest", "not in this user's plan"),
        ],
    )

    with pytest.raises(AllModelsFailedError) as failed:
        await model.get_response(None, "input", SimpleNamespace(key="outer"))

    message = str(failed.value)
    assert "Subscription Sharing usage limit" in message
    assert "Not tried: kimi-k3.1-pro" in message and "MOONSHOT" not in message
    assert "deepseek-flash-latest (not in this user's plan)" in message


@pytest.mark.asyncio
async def test_one_failing_model_and_nothing_skipped_keeps_the_provider_error_as_is():
    model = FallbackModel([_candidate("primary", FakeModel(response_error=RuntimeError("rate limit exceeded")))])

    with pytest.raises(RuntimeError, match="rate limit exceeded"):
        await model.get_response(None, "input", SimpleNamespace(key="outer"))


def test_a_status_the_backend_names_in_words_is_an_outage_not_a_refusal():
    """A backend may carry its status in the text instead of the exception type;
    the chain must move on for a 5xx or 429 whichever way it is reported, while
    a policy refusal stays fail-closed."""
    from core.fallback_model import can_fallback

    assert can_fallback(RuntimeError("Upstream 503"))
    assert can_fallback(RuntimeError("Error code: 429 - too many requests"))
    assert not can_fallback(RuntimeError("policy_deny: write to outside the workspace"))


# -- a refused route moves on; a refused request does not ----------------------

def _status_error(cls, code, *, message="Failed", body=None):
    import httpx

    return cls(
        message,
        response=httpx.Response(code, request=httpx.Request("POST", "https://api.example.test/v1")),
        body=body,
    )


def test_a_typed_route_status_is_a_fallback_reason():
    """401/402/403/404 name the route - this key, account or model - not the
    request: another provider may still serve it."""
    from openai import (
        APIStatusError,
        AuthenticationError,
        NotFoundError,
        PermissionDeniedError,
    )

    from core.fallback_model import can_fallback

    for error in (
        _status_error(AuthenticationError, 401),
        _status_error(APIStatusError, 402),
        _status_error(PermissionDeniedError, 403, message="permission denied"),
        _status_error(NotFoundError, 404),
    ):
        assert can_fallback(error) is True, error

    # A payment refusal is a dead route, not the person declining an action.
    assert can_fallback(_status_error(APIStatusError, 402, message="card declined")) is True


def test_a_typed_route_status_does_not_excuse_a_policy_refusal():
    """A provider that blocks the request itself says so in the body; the status
    it chose (403, 400) must not turn a refusal into a fallback."""
    from openai import BadRequestError, PermissionDeniedError

    from core.fallback_model import can_fallback

    blocked = {"error": {"type": "content_policy_violation", "message": "blocked by the safety system"}}
    refused = {"error": {"type": "invalid_request_error", "message": "content_filter triggered"}}

    assert can_fallback(_status_error(PermissionDeniedError, 403, body=blocked)) is False
    assert can_fallback(_status_error(BadRequestError, 400, body=refused)) is False


def test_a_providers_invalid_request_is_a_fallback_reason():
    """A 400 that only says the request is invalid is that upstream's verdict on
    it - an image it does not take, a parameter it refuses - and the same request
    may be ordinary fare for the next model of the chain."""
    from openai import BadRequestError

    from core.fallback_model import can_fallback

    body = {"error": {
        "param": None,
        "type": "invalid_request_error",
        "message": (
            "Upstream request failed: [invalid_request] the request is invalid "
            "(request_id: gw-bc52fba25aee-88f8)"
        ),
    }}
    assert can_fallback(_status_error(BadRequestError, 400, body=body)) is True
    assert can_fallback(_status_error(BadRequestError, 400)) is True


@pytest.mark.asyncio
async def test_an_invalid_request_moves_the_turn_to_the_next_model():
    """The 400 that ended the turns of a chat with an image attached must not
    end the turn: the array's next model answers the same request."""
    from openai import BadRequestError

    body = {"error": {
        "type": "invalid_request_error",
        "message": "Upstream request failed: [invalid_request] the request is invalid",
    }}
    backup = FakeModel(response="reserve answered")
    model = FallbackModel([
        _candidate("first", FakeModel(response_error=_status_error(BadRequestError, 400, body=body))),
        _candidate("second", backup),
    ])

    assert await model.get_response(None, "input", SimpleNamespace(key="outer")) == "reserve answered"
    assert [settings.key for settings in backup.response_settings] == ["second"]


@pytest.mark.asyncio
async def test_a_refused_route_moves_the_request_to_the_reserve():
    """A revoked key (401), an unpaid account (402), a plan without the route
    (403) and a model that is not there (404) are that route's problem, not the
    request's: the chain must still run on the model behind it."""
    from openai import (
        APIStatusError,
        AuthenticationError,
        NotFoundError,
        PermissionDeniedError,
    )

    for error in (
        _status_error(AuthenticationError, 401),
        _status_error(APIStatusError, 402),
        _status_error(PermissionDeniedError, 403),
        _status_error(NotFoundError, 404),
    ):
        backup = FakeModel(response="reserve answered")
        model = FallbackModel([
            _candidate("kimi-k3.1-pro", FakeModel(response_error=error)),
            _candidate("gpt-6-luna", backup),
        ])

        assert await model.get_response(None, "input", SimpleNamespace(key="outer")) == "reserve answered"
        assert backup.response_settings


@pytest.mark.asyncio
async def test_a_refused_request_with_a_route_status_does_not_reach_the_reserve():
    from openai import PermissionDeniedError

    blocked = {"error": {"type": "content_policy_violation", "message": "blocked by the safety system"}}
    backup = FakeModel(response="must not answer")
    model = FallbackModel([
        _candidate("primary", FakeModel(response_error=_status_error(PermissionDeniedError, 403, body=blocked))),
        _candidate("backup", backup),
    ])

    with pytest.raises(PermissionDeniedError):
        await model.get_response(None, "input", SimpleNamespace(key="outer"))
    assert backup.response_settings == []


@pytest.mark.asyncio
async def test_a_failure_event_without_a_reason_falls_back_but_an_incomplete_does_not():
    """An unexplained ``response.failed`` is an outage of that backend; a
    ``response.incomplete`` is this model's own cut-off and stays final."""
    from types import SimpleNamespace as NS

    failed = NS(type="response.failed")
    backup = FakeModel(events=["complete"])
    model = FallbackModel([
        _candidate("primary", FakeModel(events=[failed])),
        _candidate("backup", backup),
    ])

    assert await _stream_events(model) == ["complete"]
    assert backup.stream_settings

    cut_short = NS(type="response.incomplete", response=NS(
        error=None, incomplete_details=NS(reason="max_output_tokens")
    ))
    backup = FakeModel(events=["replacement"])
    model = FallbackModel([
        _candidate("primary", FakeModel(events=[cut_short])),
        _candidate("backup", backup),
    ])

    with pytest.raises(Exception, match="max_output_tokens"):
        await _stream_events(model)
    assert backup.stream_settings == []


@pytest.mark.asyncio
async def test_a_shortened_chain_keeps_the_retry_of_a_transient_failure():
    """The wrapped error still names the models that were skipped, and the one
    model that failed keeps its own verdict: a 429 is worth another attempt."""
    from core.factory.failures import is_retriable

    transient = FakeModel(response_error=RuntimeError("rate limit exceeded"))
    model = FallbackModel(
        [_candidate("gpt-6-luna", transient)],
        skipped=[("kimi-k3.1-pro", "model 'kimi-k3.1-pro' has no usable credential")],
    )

    with pytest.raises(AllModelsFailedError) as failed:
        await model.get_response(None, "input", SimpleNamespace(key="outer"))

    assert "Not tried: kimi-k3.1-pro" in str(failed.value)
    assert is_retriable(failed.value) is True


@pytest.mark.asyncio
async def test_a_shortened_chain_does_not_retry_a_spent_account_or_a_refused_key():
    """Retrying does not clear a spent account or a credential the user has to
    fix, so those stay final even when the chain was shortened."""
    import httpx
    from openai import RateLimitError

    from core.credentials import CredentialError
    from core.factory.failures import is_retriable

    spent = RateLimitError(
        "Error code: 429 - {'error': {'type': 'exceeded_current_quota_error', "
        "'message': 'Your account is suspended due to insufficient balance, please recharge'}}",
        response=httpx.Response(429, request=httpx.Request("POST", "https://api.example.test/v1")),
        body=None,
    )
    revoked = CredentialError("Your kimi-code credential cannot be used right now. Reconnect it in the settings.")

    for error in (spent, revoked):
        model = FallbackModel(
            [_candidate("gpt-6-luna", FakeModel(response_error=error))],
            skipped=[("kimi-k3.1-pro", "model 'kimi-k3.1-pro' has no usable credential")],
        )
        with pytest.raises(AllModelsFailedError) as failed:
            await model.get_response(None, "input", SimpleNamespace(key="outer"))
        assert is_retriable(failed.value) is False, error


def test_the_wrapped_chain_failure_keeps_the_single_models_verdict():
    """is_retriable reads the one failure behind a shortened chain; a chain of
    several failures has no single verdict and stays final."""
    import httpx
    from openai import RateLimitError

    from core.credentials import CredentialError
    from core.factory.failures import is_retriable

    transient = RateLimitError(
        "rate limit reached for requests",
        response=httpx.Response(429, request=httpx.Request("POST", "https://api.example.test/v1")),
        body=None,
    )

    assert is_retriable(AllModelsFailedError("all failed. Not tried: kimi", cause=transient)) is True
    assert is_retriable(AllModelsFailedError("all failed. Not tried: kimi", cause=CredentialError("no key"))) is False
    assert is_retriable(AllModelsFailedError("all failed")) is False


# -- reporting the model that actually answers -----------------------------
#
# The web chat shows the model of the turn, including one reached by fallback.
# The fact is transient: it goes into a ModelSelection bound for the turn, not
# into the response text or anything stored.


@pytest.mark.asyncio
async def test_a_live_stream_reports_the_model_that_answers():
    primary = FakeModel(events=["first token", "last token"])
    backup = FakeModel(events=["replacement"])
    model = FallbackModel([
        _candidate("primary", primary),
        _candidate("backup", backup),
    ])

    seen = ModelSelection()
    keys = []
    with model_selection(seen):
        async for _event in model.stream_response(model_settings=None):
            keys.append(selected_model_key())

    assert keys == ["primary", "primary"]
    assert seen.key == "primary"
    assert not backup.stream_settings


@pytest.mark.asyncio
async def test_a_fallback_that_answers_reports_its_own_model_not_the_failed_one():
    primary = FakeModel(
        events=[SimpleNamespace(type="response.created")],
        stream_error=RuntimeError("connection reset by peer"),
    )
    backup = FakeModel(events=["complete"])
    model = FallbackModel([
        _candidate("primary", primary),
        _candidate("backup", backup),
    ])

    seen = ModelSelection()
    keys = []
    with model_selection(seen):
        async for _event in model.stream_response(model_settings=None):
            keys.append(selected_model_key())

    # The primary never committed content, so it is never named.
    assert keys == ["backup"]
    assert seen.key == "backup"


@pytest.mark.asyncio
async def test_a_candidate_that_only_emits_lifecycle_events_is_not_reported():
    class EndingAfterLifecycle(FakeModel):
        async def stream_response(self, *args, **kwargs):
            yield SimpleNamespace(type="response.created")

    model = FallbackModel([_candidate("silent", EndingAfterLifecycle())])

    seen = ModelSelection()
    with model_selection(seen):
        events = [event async for event in model.stream_response(model_settings=None)]

    assert [event.type for event in events] == ["response.created"]
    assert seen.key is None


@pytest.mark.asyncio
async def test_the_selection_binding_is_reset_when_the_turn_ends():
    model = FallbackModel([_candidate("primary", FakeModel(events=["token"]))])

    assert selected_model_key() is None
    with model_selection(ModelSelection()):
        await _stream_events(model)
        assert selected_model_key() == "primary"
    assert selected_model_key() is None


@pytest.mark.asyncio
async def test_the_consumer_task_sees_the_model_streamed_by_the_run_task():
    """The Agents SDK runs the model in a child task; the consumer reads the
    turn's selection in the task that started it. The object is shared by
    reference, so the child's record is visible to the parent."""
    import asyncio

    model = FallbackModel([_candidate("primary", FakeModel(events=["token"]))])

    async def run_stream():
        assert [event async for event in model.stream_response(model_settings=None)] == ["token"]

    seen = ModelSelection()
    with model_selection(seen):
        await asyncio.create_task(run_stream())
        assert selected_model_key() == "primary"

    assert seen.key == "primary"


@pytest.mark.asyncio
async def test_concurrent_turns_keep_their_own_selection():
    import asyncio

    async def turn(key):
        model = FallbackModel([_candidate(key, FakeModel(events=[f"{key} token"]))])
        seen = ModelSelection()
        with model_selection(seen):
            async for _event in model.stream_response(model_settings=None):
                await asyncio.sleep(0)
            return selected_model_key()

    assert await asyncio.gather(turn("alpha"), turn("beta")) == ["alpha", "beta"]
    # A concurrent turn's binding never leaks into this context.
    assert selected_model_key() is None


@pytest.mark.asyncio
async def test_failed_attempts_are_kept_for_the_turn_report():
    from openai import BadRequestError

    primary = FakeModel(response_error=_status_error(
        BadRequestError, 400, message="Error code: 400 - upstream refused"
    ))
    backup = FakeModel(response="ok")
    model = FallbackModel([
        _candidate("primary", primary),
        _candidate("backup", backup),
    ])
    selection = ModelSelection()

    with model_selection(selection):
        assert await model.get_response(None, "input", SimpleNamespace(key="outer")) == "ok"

    failures = selection.take_failures()
    assert [failure.key for failure in failures] == ["primary"]
    assert "400" in failures[0].reason and "upstream refused" in failures[0].reason
    assert selection.take_failures() == []


@pytest.mark.asyncio
async def test_stream_failures_reach_the_turn_report_too():
    primary = FakeModel(
        events=[SimpleNamespace(type="response.created")],
        stream_error=RuntimeError("connection reset by peer"),
    )
    backup = FakeModel(events=["done"])
    model = FallbackModel([
        _candidate("primary", primary),
        _candidate("backup", backup),
    ])
    selection = ModelSelection()

    with model_selection(selection):
        events = [event async for event in model.stream_response(
            system_instructions=None,
            input="input",
            model_settings=SimpleNamespace(key="outer"),
            tools=[],
            output_schema=None,
            handoffs=[],
            tracing=None,
            previous_response_id=None,
            conversation_id=None,
            prompt=None,
        )]

    assert events == ["done"]
    failures = selection.take_failures()
    assert [failure.key for failure in failures] == ["primary"]
    assert "connection reset by peer" in failures[0].reason


# ── A strict tool schema is an optimization, not a reason to lose the model ──

STRICT_REFUSAL = {
    "type": "error",
    "error": {
        "type": "invalid_request_error",
        "message": (
            "tools[0].function.strict: google cannot guarantee OpenAI strict "
            "function schema semantics"
        ),
    },
}


@dataclass(frozen=True)
class StrictTool:
    """The part of a FunctionTool the fallback reads: its name and its flag."""

    name: str = "memory_recall"
    strict_json_schema: bool = True


def _strict_error():
    from openai import BadRequestError

    return _status_error(BadRequestError, 400, body=STRICT_REFUSAL)


def test_a_providers_refusal_of_a_strict_schema_is_recognised_in_its_own_words():
    from core.fallback_model import refuses_strict_tools

    assert refuses_strict_tools(_strict_error()) is True
    assert refuses_strict_tools(RuntimeError("connection reset by peer")) is False


def test_plain_tools_drop_the_flag_and_keep_the_schema():
    from core.fallback_model import without_strict_tools

    strict = StrictTool()
    plain, untouchable = without_strict_tools([strict, "free-form"])[:2]

    assert strict.strict_json_schema is True  # the shared tool is not mutated
    assert plain == StrictTool(strict_json_schema=False)
    assert untouchable == "free-form"


@pytest.mark.asyncio
async def test_a_model_that_refuses_a_strict_schema_answers_the_same_request_without_it(monkeypatch):
    """The 400 that ends a turn on a Google route: the strict flag is what the
    provider refuses, so the model is asked again without it - and answers."""
    from core import fallback_model as module

    monkeypatch.setattr(module, "_NO_STRICT_TOOLS", set())
    replies = [_strict_error(), "answered"]

    class Refusing(FakeModel):
        async def get_response(self, *args, **kwargs):
            reply = replies.pop(0)
            self.response_tools.append(args[3] if len(args) >= 4 else kwargs.get("tools"))
            if isinstance(reply, BaseException):
                raise reply
            return reply

    refusing = Refusing()
    model = FallbackModel([_candidate("gemini-4-argon", refusing)])

    assert await model.get_response(
        None, "input", SimpleNamespace(key="outer"), tools=[StrictTool()]
    ) == "answered"
    assert refusing.response_tools == [
        [StrictTool()],
        [StrictTool(strict_json_schema=False)],
    ]


@pytest.mark.asyncio
async def test_a_strict_schema_refusal_retries_its_own_model_ahead_of_the_reserve(monkeypatch):
    """The refused flag is not the model's failure: it is asked again first,
    and only a model that refuses the plain request too joins the chain's
    failures."""
    from core import fallback_model as module

    monkeypatch.setattr(module, "_NO_STRICT_TOOLS", set())
    primary = FakeModel(response_error=_strict_error())
    backup = FakeModel(response_error=RuntimeError("connection reset by peer"))
    model = FallbackModel([
        _candidate("first", primary),
        _candidate("second", backup),
    ])
    selection = ModelSelection()

    with model_selection(selection):
        with pytest.raises(AllModelsFailedError):
            await model.get_response(
                None, "input", SimpleNamespace(key="outer"), tools=[StrictTool()]
            )

    assert [settings.key for settings in primary.response_settings] == ["first", "first"]
    assert [settings.key for settings in backup.response_settings] == ["second"]
    assert primary.response_tools[1] == [StrictTool(strict_json_schema=False)]
    assert [failure.key for failure in selection.take_failures()] == ["first", "second"]


@pytest.mark.asyncio
async def test_a_streamed_turn_retries_the_same_model_without_the_strict_flag(monkeypatch):
    from core import fallback_model as module

    monkeypatch.setattr(module, "_NO_STRICT_TOOLS", set())
    primary = FakeModel(
        events=[SimpleNamespace(type="response.created")],
        stream_error=_strict_error(),
    )
    model = FallbackModel([_candidate("gemini-4-argon", primary)])

    with pytest.raises(Exception):
        [event async for event in model.stream_response(
            system_instructions=None,
            input="input",
            model_settings=SimpleNamespace(key="outer"),
            tools=[StrictTool()],
            output_schema=None,
            handoffs=[],
            tracing=None,
            previous_response_id=None,
            conversation_id=None,
            prompt=None,
        )]

    assert primary.stream_tools == [
        [StrictTool()],
        [StrictTool(strict_json_schema=False)],
    ]


@pytest.mark.asyncio
async def test_a_plain_tool_schema_is_remembered_for_the_next_turn(monkeypatch):
    from core import fallback_model as module

    monkeypatch.setattr(module, "_NO_STRICT_TOOLS", set())
    first = FakeModel(response_error=_strict_error())
    model = FallbackModel([_candidate("gemini-4-argon", first)])
    with pytest.raises(Exception):
        await model.get_response(None, "input", SimpleNamespace(key="outer"), tools=[StrictTool()])
    assert "gemini-4-argon" in module._NO_STRICT_TOOLS

    second = FakeModel(response="answered")
    later = FallbackModel([_candidate("gemini-4-argon", second)])
    assert await later.get_response(
        None, "input", SimpleNamespace(key="outer"), tools=[StrictTool()]
    ) == "answered"
    assert second.response_tools == [[StrictTool(strict_json_schema=False)]]


@pytest.mark.asyncio
async def test_a_model_that_refuses_the_plain_schema_too_still_fails_the_chain(monkeypatch):
    from core import fallback_model as module

    monkeypatch.setattr(module, "_NO_STRICT_TOOLS", set())
    primary = FakeModel(response_error=_strict_error())
    model = FallbackModel([_candidate("gemini-4-argon", primary)])

    with pytest.raises(Exception):
        await model.get_response(None, "input", SimpleNamespace(key="outer"), tools=[StrictTool()])
    # One plain retry, then the provider's own verdict - never a loop.
    assert len(primary.response_settings) == 2


# -- several keys of one model on one long-lived chain ----------------------
#
# The agent cache keeps one FallbackModel across turns, and a provider that
# lists several keys turns them into several candidates of one model. A key the
# provider refused must not be asked first on the next request: the same
# instance has to start from a healthy key, without dropping the refused one.


def _keyed_candidate(model_key, model, *, provider, label):
    return ModelCandidate(
        key=model_key,
        model=model,
        settings=SimpleNamespace(key=label),
        provider=provider,
        label=label,
    )


@pytest.mark.asyncio
async def test_a_key_refused_for_credentials_is_not_asked_first_again():
    from openai import AuthenticationError

    from core import key_health

    provider = "test-credential-route"
    key_health.clear(provider)
    primary = FakeModel(response_error=_status_error(
        AuthenticationError,
        401,
        message="Error code: 401 - Incorrect API key provided: sk-secret-abc123",
    ))
    reserve = FakeModel(response="ok")
    model = FallbackModel([
        _keyed_candidate("muse", primary, provider=provider, label="primary-key"),
        _keyed_candidate("muse", reserve, provider=provider, label="reserve-key"),
    ])
    selection = ModelSelection()

    with model_selection(selection):
        # First request: the primary key is refused, the reserve answers.
        assert await model.get_response(None, "input", SimpleNamespace(key="outer")) == "ok"
        # Same instance: the refused key is not spent again first.
        assert await model.get_response(None, "input", SimpleNamespace(key="outer")) == "ok"

    assert len(primary.response_settings) == 1
    assert len(reserve.response_settings) == 2

    failures = selection.take_failures()
    assert len(failures) == 1
    assert failures[0].key == "muse"
    assert failures[0].label == "primary-key"
    assert failures[0].kind == "credentials"
    # The provider's words stay as diagnostics, a credential in them does not.
    assert "401" in failures[0].reason
    assert "sk-secret-abc123" not in failures[0].reason
    key_health.clear(provider)


@pytest.mark.asyncio
async def test_a_key_in_cooldown_is_tried_after_its_healthy_reserve():
    import httpx
    from openai import RateLimitError

    from core import key_health

    provider = "test-quota-route"
    key_health.clear(provider)
    primary = FakeModel(response_error=RateLimitError(
        "Error code: 429 - rate limit reached for requests",
        response=httpx.Response(429, request=httpx.Request("POST", "https://api.example.test/v1")),
        body=None,
    ))
    reserve = FakeModel(response="ok")
    model = FallbackModel([
        _keyed_candidate("muse", primary, provider=provider, label="primary-key"),
        _keyed_candidate("muse", reserve, provider=provider, label="reserve-key"),
    ])
    selection = ModelSelection()

    with model_selection(selection):
        assert await model.get_response(None, "input", SimpleNamespace(key="outer")) == "ok"
        assert await model.get_response(None, "input", SimpleNamespace(key="outer")) == "ok"

    assert len(primary.response_settings) == 1
    assert len(reserve.response_settings) == 2
    failures = selection.take_failures()
    assert [failure.kind for failure in failures] == ["cooldown"]
    key_health.clear(provider)


@pytest.mark.asyncio
async def test_all_keys_failing_is_not_hidden_and_keeps_each_diagnostic():
    import httpx
    from openai import AuthenticationError, RateLimitError

    from core import key_health

    provider = "test-both-fail-route"
    key_health.clear(provider)
    primary = FakeModel(response_error=_status_error(
        AuthenticationError, 401, message="Error code: 401 - key revoked"
    ))
    reserve = FakeModel(response_error=RateLimitError(
        "Error code: 429 - rate limit reached",
        response=httpx.Response(429, request=httpx.Request("POST", "https://api.example.test/v1")),
        body=None,
    ))
    model = FallbackModel([
        _keyed_candidate("muse", primary, provider=provider, label="primary-key"),
        _keyed_candidate("muse", reserve, provider=provider, label="reserve-key"),
    ])
    selection = ModelSelection()

    with model_selection(selection):
        with pytest.raises(AllModelsFailedError) as failed:
            await model.get_response(None, "input", SimpleNamespace(key="outer"))

    # Every key's verdict survives: one refused credential, one spent window.
    message = str(failed.value)
    assert "401" in message and "429" in message
    failures = selection.take_failures()
    assert [(failure.label, failure.kind) for failure in failures] == [
        ("primary-key", "credentials"),
        ("reserve-key", "cooldown"),
    ]
    key_health.clear(provider)


@pytest.mark.asyncio
async def test_a_single_key_chain_keeps_its_own_error():
    """Reordering never drops or wraps the only key: its own failure is raised."""
    from core import key_health

    provider = "test-single-route"
    key_health.clear(provider)
    error = RuntimeError("connection reset by peer")
    model = FallbackModel([
        _keyed_candidate("solo", FakeModel(response_error=error), provider=provider, label="only-key"),
    ])

    with pytest.raises(RuntimeError) as failed:
        await model.get_response(None, "input", SimpleNamespace(key="outer"))

    assert failed.value is error
    key_health.clear(provider)


def test_a_rested_key_changes_the_agent_cache_signature():
    """The cache signature follows key health, so a rebuilt agent starts healthy."""
    from core import key_health

    provider = "test-signature-route"
    key_health.clear(provider)
    before = key_health.signature()

    key_health.note_failure(provider, "key-1", "AuthenticationError: Error code: 401 - revoked")

    after = key_health.signature()
    assert after != before
    assert f"{provider}:key-1" in after
    key_health.clear(provider)


def test_a_failure_verdict_is_read_typed_not_from_numbers_in_the_text():
    """A count or a request id is not a status: only the type is a verdict.

    The review's probes: a 429 whose message counts tokens ("Used 401") and a
    5xx naming "request id 4013" must not be read as a refused credential, and
    a 403 that names a plan must not rest the key at all.
    """
    from core import key_health

    assert key_health.failure_kind(
        "RateLimitError: Error code: 429 - Used 401 tokens this minute", 429
    ) == "cooldown"
    # No typed status: a bare number in prose decides nothing.
    assert key_health.failure_kind("RateLimitError: Used 401 tokens this minute") is None
    assert key_health.failure_kind("InternalServerError: request id 4013") is None
    assert key_health.failure_kind("InternalServerError: request id 4013", 500) is None
    assert key_health.failure_kind(
        "ForbiddenError: Error code: 403 - this plan does not include the model", 403
    ) is None
    assert key_health.failure_kind("ForbiddenError: 403 the key was revoked", 403) == "credentials"
    assert key_health.failure_kind(
        "AuthenticationError: Error code: 401 - Incorrect API key provided", 401
    ) == "credentials"
    # A typed 429 is a cooldown whatever its message counts.
    assert key_health.failure_kind("RateLimitError: HTTP 429 - slow down", 429) == "cooldown"

    provider = "test-verdict-route"
    key_health.clear(provider)
    # A healthy key is not rested on a number that is not a verdict.
    key_health.note_failure(provider, "healthy", "RateLimitError: Used 401 tokens this minute")
    assert key_health.exhausted_until(provider, "healthy") is None
    key_health.note_failure(provider, "healthy", "ForbiddenError: plan does not include it", status=403)
    assert key_health.exhausted_until(provider, "healthy") is None
    key_health.note_failure(provider, "healthy", "AuthenticationError: revoked", status=401)
    assert key_health.exhausted_until(provider, "healthy") is not None
    key_health.clear(provider)


def test_redaction_closes_the_whole_secret_and_leaves_a_word_that_only_ends_in_sk():
    from core.redaction import redacted

    text = (
        "client: Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.abc "
        "and access_token=abcdef1234567890"
    )
    clean = redacted(text)
    assert "eyJhbGciOiJIUzI1NiJ9.abc" not in clean
    assert "abcdef1234567890" not in clean
    assert clean.count("[redacted]") == 2

    for secret in (
        "sk-live-abc123456789",
        "SK-PROJ-abc123456789",
        "gsk_abc123456789012345",
        "AIzaSyD-abcdefghijklmnop123456",
    ):
        assert secret not in redacted(f"the provider rejected {secret}"), secret

    # A word that merely ends in "sk-" is not a key.
    assert redacted("task-sk-123456789") == "task-sk-123456789"


def test_a_failed_key_reorders_only_its_own_models_keys():
    """Keys move inside their model; the models keep the agent's order."""
    from core import key_health

    provider = "test-order-route"
    key_health.clear(provider)
    model = FallbackModel([
        _keyed_candidate("first", FakeModel(response="one"), provider=provider, label="primary"),
        _keyed_candidate("first", FakeModel(response="one"), provider=provider, label="reserve"),
        _keyed_candidate("second", FakeModel(response="two"), provider=provider, label="primary"),
    ])
    key_health.rest(provider, "primary")

    order = [(candidate.key, candidate.label) for candidate in model._ordered_candidates()]
    # The first model's reserve leads it; the second model keeps its one key and
    # never overtakes the first model.
    assert order == [
        ("first", "reserve"),
        ("first", "primary"),
        ("second", "primary"),
    ]
    key_health.clear(provider)


def test_a_rest_is_bound_to_one_provider_and_one_label():
    """The same label on another provider (or another label) is untouched."""
    from types import SimpleNamespace

    from core import key_health

    first, second = "test-provider-a", "test-provider-b"
    key_health.clear(first)
    key_health.clear(second)
    key_health.rest(first, "main")

    assert key_health.exhausted_until(first, "main") is not None
    assert key_health.exhausted_until(first, "reserve") is None
    assert key_health.exhausted_until(second, "main") is None
    entries = [SimpleNamespace(label="main"), SimpleNamespace(label="reserve")]
    ordered = key_health.healthy_first(second, entries, label=lambda entry: entry.label)
    assert [entry.label for entry in ordered] == ["main", "reserve"]
    key_health.clear(first)


@pytest.mark.asyncio
async def test_a_streamed_fallback_between_two_keys_reports_and_reorders():
    from openai import AuthenticationError

    from core import key_health

    provider = "test-stream-key-route"
    key_health.clear(provider)
    primary = FakeModel(stream_error=_status_error(
        AuthenticationError, 401, message="Error code: 401 - Incorrect API key provided: sk-live-abc123456789"
    ))
    reserve = FakeModel(events=[SimpleNamespace(type="response.output_text.delta", delta="hello")])
    model = FallbackModel([
        _keyed_candidate("muse", primary, provider=provider, label="primary-key"),
        _keyed_candidate("muse", reserve, provider=provider, label="reserve-key"),
    ])
    selection = ModelSelection()

    async def run() -> list:
        return [event async for event in model.stream_response(model_settings=SimpleNamespace(key="outer"))]

    with model_selection(selection):
        assert [event.delta for event in await run()] == ["hello"]
        assert [event.delta for event in await run()] == ["hello"]

    assert selection.key == "muse"
    failures = selection.take_failures()
    assert [(failure.label, failure.kind) for failure in failures] == [("primary-key", "credentials")]
    assert "sk-live-abc123456789" not in failures[0].reason
    # The refused key is not streamed first on the next request of the turn.
    assert len(primary.stream_settings) == 1
    assert len(reserve.stream_settings) == 2
    key_health.clear(provider)


@pytest.mark.asyncio
async def test_an_answer_clears_the_rest_of_the_key_that_served():
    """A key that answers is healthy again: a rotated secret or a reset window
    must not keep it behind its reserve for the whole rest."""
    from openai import AuthenticationError

    from core import key_health

    provider = "test-recovery-route"
    key_health.clear(provider)
    key_health.rest(provider, "primary-key")
    key_health.rest(provider, "reserve-key")
    model = FallbackModel([
        _keyed_candidate(
            "muse",
            FakeModel(response_error=_status_error(AuthenticationError, 401, message="revoked")),
            provider=provider,
            label="primary-key",
        ),
        _keyed_candidate("muse", FakeModel(response="ok"), provider=provider, label="reserve-key"),
    ])

    assert await model.get_response(None, "input", SimpleNamespace(key="outer")) == "ok"

    assert key_health.exhausted_until(provider, "reserve-key") is None
    assert key_health.exhausted_until(provider, "primary-key") is not None
    key_health.clear(provider)


def test_the_published_terminal_error_keeps_no_secret():
    """A chain of one model re-raises its own error - the contract - and the
    publication boundary redacts what the provider echoed in it."""
    from openai import AuthenticationError

    from web_chat.session import _published_error

    error = _status_error(
        AuthenticationError, 401,
        message="Error code: 401 - Incorrect API key provided: sk-live-abc123456789",
    )
    published = _published_error(error)

    assert "sk-live-abc123456789" not in published
    assert "[redacted]" in published
    assert "401" in published
    # The exception itself still carries its type and status for retry logic.
    assert isinstance(error, AuthenticationError)
    assert error.status_code == 401
