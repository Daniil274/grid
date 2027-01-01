"""The tools an agent gets: function tools, sub-agents and their limits.

Function tools resolve through the config's own project loader (and are
withheld in an isolated space unless confined, utils.tool_isolation); agent
tools run sub-agents that share the turn's context, policy chain and stop;
every output is bounded.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import re
import time
import uuid
from contextvars import ContextVar
from pathlib import Path
from typing import Any, List, Optional

from agents import Agent, RunContextWrapper, function_tool
from agents.exceptions import (
    MaxTurnsExceeded,
    ModelBehaviorError,
    UserError as AgentsUserError,
)

from core.action_policy import delegated_state
from core.deadlines import Deadline, waiting_for_delegate
from core.devices.hub import holding
from core.factory.run_context import GridRunContext, get_runner, runner_max_turns
from core.factory.turns import new_run_id, settle_task_bindings, start_lease_keeper
from core.conversation.instruction_snapshot import (
    append_section,
    record_instruction_delivery,
    refreshed_snapshot_of_context,
    snapshot_of_context,
    system_key_of_context,
    system_key_of_factory,
)
from core.interruption import StopRequested
from core.tool_packages import build_package_function_tool
from core.run_stream import interrupted_run_report, run_output_text
from schemas import AgentConfig, AgentExecution
from tools import group_of_tool, resolve_tool, tool_group, tool_isolation
from tools.message_tools import SAY_PUBLIC, say_public
from tools.parallel_tools import DEFAULT_MAX_PARALLEL, PARALLEL, parallel_tool
from utils.exceptions import ConfigError
from utils.logger import Logger
from utils.path_utils import reset_current_factory, set_current_factory
from utils.tool_isolation import is_confined

logger = logging.getLogger("grid.agent_factory")


CONTEXT_ID_REGEX = re.compile(r"ctx-[0-9a-fA-F]{8,}")

# Invocation-local handoff: never expose service IDs in model arguments.
_agent_tool_context_id: ContextVar[Optional[str]] = ContextVar("agent_tool_context_id", default=None)


class ToolAssembly:
    """Builds the tools of the factory's agents.

    Mixed into AgentFactory (core.agent_factory); relies on self.config,
    self.context_manager, self.container_id, the caches, self.models, PolicyWiring
    and TurnRunner.
    """

    def _native_group(self, tool_key: str, tool_cfg: Any = None) -> tuple:
        """The tools served in this process that a config key stands for, or ().

        Two declarations mean the same nine code-graph tools (core.codeindex.native):
        the group key a tool module declares (``codegraph``), and an old MCP
        declaration of the built-in index. Neither starts a server: a child in
        the agent's container has no ``core`` module to run, so the graph would
        answer nothing there.
        """
        from core.codeindex import native as codeindex_native

        declared = tool_group(tool_key)
        if declared:
            return declared
        if tool_cfg is None:
            tool_cfg = (getattr(getattr(self.config, "config", None), "tools", None) or {}).get(tool_key)
        if codeindex_native.serves_codeindex(tool_cfg):
            return tool_group(codeindex_native.GROUP_KEY)
        return ()

    def _served_in_process(self, tool_key: str, tool_cfg: Any = None) -> bool:
        """Whether *tool_key* is answered by tools of this process, not a server."""
        return bool(self._native_group(tool_key, tool_cfg))

    def _mcp_server_for_tool_name(self, name: str) -> Optional[str]:
        """The MCP server key behind a tool name such as ``codegraph_explore``.

        Models name the tools they see (``<server>_<tool>``), while a dynamic
        agent's tool list takes config keys; the longest matching key wins. A key
        served in this process is no server and names none.
        """
        tools = getattr(getattr(self.config, "config", None), "tools", None) or {}
        servers = [
            key for key, cfg in tools.items()
            if getattr(cfg, "type", None) == "mcp"
            and name.startswith(f"{key}_")
            and not self._served_in_process(key, cfg)
        ]
        return max(servers, key=len) if servers else None

    def _mcp_server_names(self, tool_keys: List[str]) -> List[str]:
        """The keys of *tool_keys* that really are MCP servers to start.

        A config that declares the built-in code index as an MCP server keeps
        loading, but its key is answered in this process (``_native_group``): it
        is left out here, and its tools arrive as function tools instead.
        """
        names: List[str] = []
        for tool_key in tool_keys:
            try:
                tool_cfg = self.config.get_tool(tool_key)
            except ConfigError:
                continue
            if tool_cfg.type == "mcp" and not self._served_in_process(tool_key, tool_cfg):
                names.append(tool_key)
        return names

    async def _resolve_tools_for_names(
        self, tool_names: List[str]
    ) -> tuple[List[Any], List[str], List[str]]:
        """
        Resolve a mixed list of tool keys (function/agent/mcp from config) into:
        - tools: SDK tool instances (function tools + agent tools)
        - mcp_server_names: MCP tool keys (servers) to attach to agent
        - missing: requested names the agent will not have

        Tool lists of dynamic agents are written by models: a name that is
        neither a config key nor a tool of a configured MCP server is left out,
        and reported back so the caller does not count on it.
        """
        function_tools: List[str] = []
        agent_tools: List[str] = []
        mcp_tools: List[str] = []
        missing: List[str] = []

        for tool_key in tool_names:
            try:
                tool_cfg = self.config.get_tool(tool_key)
            except ConfigError:
                # A model may name one tool of a group the config declares
                # (``codegraph_search`` for the key ``codegraph``).
                if group_of_tool(tool_key) is not None:
                    function_tools.append(tool_key)
                    continue
                server = self._mcp_server_for_tool_name(tool_key)
                if server is not None:
                    if server not in mcp_tools:
                        mcp_tools.append(server)
                    continue
                logger.warning("Unknown tool '%s' requested for a dynamic agent; skipped", tool_key)
                missing.append(tool_key)
                continue
            if tool_cfg.type == "function":
                function_tools.append(tool_key)
            elif tool_cfg.type == "agent":
                agent_tools.append(tool_key)
            elif tool_cfg.type == "mcp":
                if self._served_in_process(tool_key, tool_cfg):
                    # The code index: function tools of this process, not a server.
                    function_tools.append(tool_key)
                elif tool_key not in mcp_tools:
                    mcp_tools.append(tool_key)

        resolved: List[Any] = []
        bind_parallel = PARALLEL in function_tools
        for tool_key in function_tools:
            if tool_key == PARALLEL:
                continue
            found = self._resolve_function_tools([tool_key])
            if found:
                resolved.extend(found)
            else:
                missing.append(tool_key)

        if agent_tools:
            try:
                resolved.extend(
                    self._wrap_tool_with_policy(t, getattr(t, "name", "agent"), "agent")
                    for t in await self._create_agent_tools(agent_tools)
                )
            except Exception as exc:
                logger.debug("Failed to resolve agent tools: %s", exc, exc_info=exc)
                missing.extend(agent_tools)

        if bind_parallel:
            resolved.append(self._parallel_tool(resolved))
        return resolved, mcp_tools, missing

    @staticmethod
    def _estimate_tokens(text: str) -> int:
        """Estimates the number of tokens in a string (~4 chars = 1 token)."""
        return max(1, len(text) // 4)

    def _truncate_tool_output(self, output: Any, tool_name: str = "") -> Any:
        """Check tool output for limit violations.

        2. max_tool_output — truncates the string with a warning when exceeded.
        """
        settings = self.config.config.settings
        output_str = str(output) if not isinstance(output, str) else output

        # Token check — return error without truncation
        max_tokens = getattr(settings, "max_tool_output_tokens", None)
        if max_tokens is not None and isinstance(output, str):
            estimated = self._estimate_tokens(output_str)
            if estimated > max_tokens:
                logger.warning(
                    "Tool output rejected (token limit): %s (~%d tokens > %d limit)",
                    tool_name,
                    estimated,
                    max_tokens,
                )
                return (
                    f"ERROR: Tool output is too large (~{estimated} tokens, limit {max_tokens} tokens). "
                    f"The result of '{tool_name}' was not passed to avoid context overflow. "
                    f"Use more specific parameters or split the request into smaller parts."
                )

        # Character check — truncate with warning
        max_chars = getattr(settings, "max_tool_output", None)
        if (
            max_chars is not None
            and isinstance(output, str)
            and len(output) > max_chars
        ):
            original_length = len(output)
            truncated = output[:max_chars]
            truncated += (
                f"\n\n⚠️ Tool output truncated "
                f"(showing {max_chars} of {original_length} characters)"
            )
            logger.info(
                "Tool output truncated: %s (%d -> %d chars)",
                tool_name,
                original_length,
                max_chars,
            )
            return truncated

        return output

    async def _ensure_pipeline_for_run_context(
        self,
        run_context_obj: Any,
        orchestrator_name: str,
    ) -> tuple[Any, str, str]:
        """Attach the current execution tree to a shared serial pipeline."""
        from core.tracing.pipeline_registry import PipelineRegistry

        raw_ctx = getattr(run_context_obj, "context", run_context_obj)
        if raw_ctx is None:
            raise ValueError("Run context is missing")

        active_context_id = (
            getattr(raw_ctx, "context_id", None)
            or self.get_active_context_id()
            or self.context_manager.start_new_context()
        )
        user_id = getattr(raw_ctx, "user_id", None)
        pipeline_id = getattr(raw_ctx, "pipeline_id", None)

        registry = PipelineRegistry()
        if not pipeline_id:
            pipeline_id = await registry.get_or_create_pipeline(
                orchestrator_name=orchestrator_name,
                context_id=active_context_id,
                user_id=user_id,
            )

        if (
            hasattr(raw_ctx, "context_id")
            and getattr(raw_ctx, "context_id", None) is None
        ):
            raw_ctx.context_id = active_context_id
        if hasattr(raw_ctx, "pipeline_id"):
            raw_ctx.pipeline_id = pipeline_id
        if hasattr(raw_ctx, "step_id"):
            raw_ctx.step_id = registry.get_current_step_id(pipeline_id)
        if (
            hasattr(raw_ctx, "execution_mode")
            and getattr(raw_ctx, "execution_mode", None) is None
        ):
            raw_ctx.execution_mode = "serial_subtree"

        return registry, pipeline_id, active_context_id

    def _wrap_tool_with_output_limit(
        self,
        tool: Any,
        tool_key: Optional[str] = None,
        limit_output: bool = True,
        effect: Any = None,
    ) -> Any:
        """Wraps FunctionTool with pipeline serialization and output limits.

        ``limit_output`` False leaves the output whole: for a tool whose output
        is made of other tools' outputs, each limited already. ``effect`` is
        what the tool does, when its module cannot declare it (a tool package's).
        """
        settings = self.config.config.settings
        max_tokens = getattr(settings, "max_tool_output_tokens", None) if limit_output else None
        max_chars = getattr(settings, "max_tool_output", None) if limit_output else None
        if not hasattr(tool, "on_invoke_tool"):
            return tool

        original_invoke = tool.on_invoke_tool
        factory_ref = self
        tool_name = (
            tool_key or getattr(tool, "name", "") or getattr(tool, "__name__", "tool")
        )

        async def invoke_original(ctx, args):
            result = await original_invoke(ctx, args)
            if max_tokens is None and max_chars is None:
                return result
            return factory_ref._truncate_tool_output(
                result, getattr(tool, "name", "") or tool_name
            )

        async def limited_invoke(ctx, args):
            registry, pipeline_id, active_context_id = (
                await factory_ref._ensure_pipeline_for_run_context(
                    ctx,
                    f"tool:{tool_name}",
                )
            )
            raw_ctx = getattr(ctx, "context", None)
            if raw_ctx is not None:
                raw_ctx.context_id = active_context_id
                raw_ctx.pipeline_id = pipeline_id
                raw_ctx.execution_mode = "serial_subtree"

            async def execute_step():
                return await invoke_original(ctx, args)

            return await registry.run_serialized_step(
                pipeline_id=pipeline_id,
                agent_name=f"tool:{tool_name}",
                step_coro_factory=execute_step,
                metadata={
                    "kind": "function_tool",
                    "tool_name": tool_name,
                },
            )

        tool.on_invoke_tool = limited_invoke
        return self._wrap_tool_with_policy(tool, tool_name, "function", effect=effect)

    def _parallel_tool(self, siblings: List[Any]) -> Any:
        """The ``parallel`` tool bound to an agent's own tools (tools.parallel_tools).

        It runs as one serialized step, which its calls join, so they run side
        by side; their outputs were limited one by one, so its own is not.
        """
        try:
            max_parallel = self.config.get_tool(PARALLEL).max_parallel
        except ConfigError:
            max_parallel = DEFAULT_MAX_PARALLEL
        return self._wrap_tool_with_output_limit(
            parallel_tool(siblings, max_parallel=max_parallel), PARALLEL, limit_output=False
        )

    def _with_public_message_tool(self, tools: List[Any]) -> List[Any]:
        """Add the one explicit way a run speaks to people, beside *tools*.

        A run's answer is its last message and a sub-agent's prose is a tool
        result its caller reads: neither reaches the conversation by itself.
        ``say_public`` does, on every provider alike, because it is a tool call
        and not a message phase (``web_chat.observer.record_public_message``);
        the native ``commentary`` mark of the Responses API keeps working as it
        did. Every agent gets it, since the same agent can run at the top of a
        turn or as somebody's child, and a view with no public channel answers
        that nothing was sent. It says something and changes nothing, so the
        gate reads its declared effect and lets it through.
        """
        if any(getattr(tool, "name", None) == SAY_PUBLIC for tool in tools):
            return tools
        # A copy per agent, as for every function tool: the wrapper replaces the
        # tool's own invoke, and the objects in the registry are shared.
        # Its answer is a one-line receipt and it changes nothing, so it is not
        # limited; it is gated like every other call, with the effect its module
        # declares (utils.tool_effects: a read, never an action to ask about).
        return [*tools, self._wrap_tool_with_policy(copy.copy(say_public), SAY_PUBLIC, "function")]

    def _resolve_function_tools(self, tool_keys: List[str]) -> List[Any]:
        """Each function tool by key, from this factory's own config: its project
        tools first, then the system's. An unknown key is logged and left out;
        each tool keeps its own key for its output limit.

        The registries hand every factory the same tool objects, and wrapping
        replaces a tool's on_invoke_tool: each factory wraps a copy of its own.
        Wrapping the shared object would stack every factory's wrappers on it,
        and one user's calls would run through another's factory - its
        pipeline, its conversations, its limits."""
        loader = self.config.project_tools_loader
        tools: List[Any] = []
        for tool_key in tool_keys:
            declared = getattr(getattr(self.config, "config", None), "tools", None) or {}
            tool_cfg = declared.get(tool_key)
            group = self._native_group(tool_key, tool_cfg)
            if group:
                # One key in ``tools:`` may stand for several tools served in
                # this process (the code graph is nine). Each is resolved as the
                # function tool it is - its own isolation, its own limit - and
                # the key itself is not a tool of the registry.
                tools.extend(self._resolve_function_tools(list(group)))
                continue
            if getattr(tool_cfg, "tool_package", None):
                # One @function_tool of a tool package: it runs in the user's
                # container (or the host cache without one), where the agents'
                # own commands run - so an isolated space may have it.
                tool, effect = build_package_function_tool(
                    Path(self.config.config_path).parent,
                    tool_cfg.tool_package,
                    tool_key,
                    func_name=tool_cfg.name or tool_key,
                    description_override=tool_cfg.description,
                    default_container_id=self.container_id,
                    default_workdir=getattr(self, "_container_workdir", "/workspace"),
                    host_workdir=self.config.get_working_directory(),
                )
                if tool is None:
                    logger.warning("Tool '%s': its package '%s' cannot be used; skipped", tool_key, tool_cfg.tool_package)
                    continue
                tools.append(self._wrap_tool_with_output_limit(tool, tool_key, effect=effect))
                continue
            if self.confine_tools and not is_confined(tool_isolation(tool_key, loader)):
                logger.warning(
                    "Tool '%s' acts on the host, not in the user's container or workspace; "
                    "withheld from agents of an isolated space",
                    tool_key,
                )
                continue
            tool = resolve_tool(tool_key, loader)
            if tool is None:
                logger.warning("Tool '%s' not found in project or system tools; skipped", tool_key)
                continue
            tools.append(self._wrap_tool_with_output_limit(copy.copy(tool), tool_key))
        return tools

    async def _get_agent_tools(
        self, agent_config: AgentConfig, agent_key: Optional[str] = None
    ) -> List[Any]:
        """Get all tools for agent with caching."""
        cache_key = f"{agent_key}:{agent_config.name}:{hash(tuple(agent_config.tools))}"

        if cache_key in self._tool_cache:
            return self._tool_cache[cache_key]

        tools = []

        # Categorize tools
        function_tools = []
        mcp_tools = []
        agent_tools = []

        for tool_name in agent_config.tools:
            try:
                tool_config = self.config.get_tool(tool_name)

                if tool_config.type == "function":
                    function_tools.append(tool_name)
                elif tool_config.type == "mcp":
                    if self._served_in_process(tool_name, tool_config):
                        # Served in this process (the code index): function tools.
                        function_tools.append(tool_name)
                    else:
                        mcp_tools.append(tool_name)
                elif tool_config.type == "agent":
                    agent_tools.append(tool_name)

            except ConfigError as exc:
                logger.warning(
                    "Tool configuration missing for agent",
                    extra={"agent": agent_config.name, "tool": tool_name},
                    exc_info=exc,
                )

        tools.extend(self._resolve_function_tools([key for key in function_tools if key != PARALLEL]))

        # Add agent tools
        if agent_tools:
            try:
                agent_tool_instances = await self._create_agent_tools(
                    agent_tools, current_agent_key=agent_key
                )
                tools.extend(
                    self._wrap_tool_with_policy(t, getattr(t, "name", "agent"), "agent")
                    for t in agent_tool_instances
                )

            except Exception as e:
                logger.error(
                    "Failed to create agent tools %s: %s", agent_tools, e, exc_info=e
                )

        # Caller-specific closures must not be shared between agent keys. The
        # broker's policy-wrapped tools replace the same names a config may have
        # declared, so systems_list / system_delegate are never listed twice.
        access_tools = self._system_access_tools(agent_key)
        if access_tools:
            provided = {getattr(tool, "name", None) for tool in access_tools}
            tools = [tool for tool in tools if getattr(tool, "name", None) not in provided]
            tools.extend(access_tools)
        if PARALLEL in function_tools:
            tools.append(self._parallel_tool(tools))

        # Every agent can say something to people mid-run, on any provider.
        tools = self._with_public_message_tool(tools)

        # Cache tools
        self._tool_cache[cache_key] = tools

        return tools

    async def _create_agent_tools(
        self, agent_keys: List[str], current_agent_key: Optional[str] = None
    ) -> List[Any]:
        """Create agent tools with proper logging and context sharing."""
        tools = []

        for agent_tool_key in agent_keys:
            try:
                # Get tool configuration
                tool_config = self.config.get_tool(agent_tool_key)
                target_agent_key = (
                    getattr(tool_config, "target_agent", None) or agent_tool_key
                )
                target_agent_config = self.config.get_agent(target_agent_key)
                tool_name = tool_config.name or f"call_{target_agent_key}"

                # Self-referential coordinator tools must be lazy. Creating the
                # target eagerly while the parent agent is still being assembled
                # recurses through _get_agent_tools indefinitely.
                sub_agent = (
                    None
                    if target_agent_key == current_agent_key
                    else await self.create_agent(target_agent_key)
                )
                target_agent_name = (
                    getattr(sub_agent, "name", None) or target_agent_config.name
                )
                tool_description = (
                    tool_config.description or f"Calls {target_agent_name}"
                )

                # Get context sharing parameters from tool config
                context_strategy = getattr(
                    tool_config, "context_strategy", "conversation"
                )
                context_depth = getattr(tool_config, "context_depth", 5)
                include_tool_history = getattr(
                    tool_config, "include_tool_history", True
                )

                # Create context-aware tool (primary name)
                main_tool = self._create_context_aware_agent_tool(
                    agent_key=target_agent_key,
                    sub_agent=sub_agent,
                    tool_name=tool_name,
                    tool_description=tool_description,
                    context_strategy=context_strategy,
                    context_depth=context_depth,
                    include_tool_history=include_tool_history,
                )

                # Wrap for logging
                # Channel suffixes the model glues onto the name
                # ("<name>_commentary") are resolved by sdk_patches.resolve_model_tool_name.
                wrapped_main = self._wrap_agent_tool(main_tool, target_agent_name)
                tools.append(wrapped_main)

            except Exception as e:
                logger.error(
                    "Failed to configure agent tool",
                    extra={"agent_tool": agent_tool_key},
                    exc_info=e,
                )

        return tools

    def _wrap_agent_tool(self, agent_tool: Any, agent_name: str) -> Any:
        """Wrap agent tool for proper logging and execution tracking."""
        if not hasattr(agent_tool, "on_invoke_tool"):
            return agent_tool

        original_invoke = agent_tool.on_invoke_tool

        async def wrapped_invoke_tool(tool_context, tool_call_arguments):
            start_time = time.time()
            # Normalize and log tool arguments
            # The SDK passes the model's arguments as a JSON string; map every
            # allowed alias onto the single required 'input' field.
            arguments = tool_call_arguments
            if isinstance(arguments, str):
                try:
                    parsed = json.loads(arguments) if arguments.strip() else {}
                except ValueError:
                    parsed = None
                if isinstance(parsed, dict):
                    arguments = parsed
            preferred_text: Optional[str] = None
            if isinstance(arguments, dict):
                # Prioritize text aliases over input to avoid losing the task
                for alias in ("task", "message", "prompt", "input"):
                    value = arguments.get(alias)
                    if isinstance(value, str) and value.strip():
                        preferred_text = value.strip()
                        break
                # If null/None or empty strings — replace with empty string
                if not isinstance(preferred_text, str):
                    preferred_text = ""
            else:
                # Not a JSON object (plain text or malformed JSON): the text is the task
                preferred_text = str(arguments) if arguments is not None else ""
            normalized_args = {"input": preferred_text}
            if isinstance(arguments, dict):
                init_tools = arguments.get("init_tools")
                if isinstance(init_tools, list) and init_tools:
                    normalized_args["init_tools"] = json.dumps(init_tools, ensure_ascii=False)
                elif isinstance(init_tools, str) and init_tools.strip():
                    normalized_args["init_tools"] = init_tools

            # Safely convert arguments to string for logging
            requested_context_id = self._extract_context_id_from_text(preferred_text)
            sub_context_id = requested_context_id or f"ctx-{uuid.uuid4().hex[:8]}"

            # Safely convert arguments to string for logging
            input_data = str(normalized_args)

            execution = AgentExecution(
                agent_name=agent_name, start_time=start_time, input_message=input_data
            )
            execution.context_id = sub_context_id

            try:
                # Log tool call with a nice name
                tool_display_name = getattr(agent_tool, "name", agent_name)
                # Add prefix for agent-tools
                formatted_tool_name = f"Agent-Tool: {tool_display_name}"

                Logger("agent_factory").log_verbose(
                    f"TOOL CALL: {tool_display_name}", normalized_args
                )

                registry, pipeline_id, active_context_id = (
                    await self._ensure_pipeline_for_run_context(
                        tool_context,
                        formatted_tool_name,
                    )
                )
                raw_ctx = getattr(tool_context, "context", None)
                if raw_ctx is not None:
                    raw_ctx.context_id = active_context_id
                    raw_ctx.pipeline_id = pipeline_id
                    raw_ctx.execution_mode = "serial_subtree"

                async def execute_original():
                    token = _agent_tool_context_id.set(sub_context_id)
                    try:
                        result = original_invoke(
                            tool_context, json.dumps(normalized_args, ensure_ascii=False)
                        )
                        if hasattr(result, "__await__"):
                            return await result
                        return result
                    finally:
                        _agent_tool_context_id.reset(token)

                result = await registry.run_serialized_step(
                    pipeline_id=pipeline_id,
                    agent_name=formatted_tool_name,
                    step_coro_factory=execute_original,
                    metadata={
                        "kind": "agent_tool",
                        "tool_name": tool_display_name,
                        "target_agent": agent_name,
                    },
                )

                # ✅ CONTEXT ISOLATION: DO NOT inject multimodal output into the global context!
                # Each agent works with its own isolated context.
                # The parent agent should only see the text result (final_output).
                # Multimodal data (images) stays inside the sub-agent and does NOT leak upward.

                execution.end_time = time.time()

                # Prepare text representation for logs/history
                if isinstance(result, str):
                    result_text = result
                elif isinstance(result, list) and result:
                    # For object list (multimodal output), create a summary
                    result_text = f"[Multimodal Tool Output: {len(result)} items]"
                    # If all elements have a text representation, use it
                    if all(isinstance(x, str) for x in result):
                        result_text = str(result)
                else:
                    result_text = str(result)

                # The result carries no context id: the service id never
                # reaches the model. The execution record keeps its context_id
                # (set above) as metadata only.
                execution.output = result_text

                self.context_manager.add_execution(
                    execution, context_id=self._conversation_of(tool_context)
                )

                # Log the full tool call result in verbose mode
                Logger("agent_factory").log_verbose(
                    f"TOOL RESULT: {tool_display_name}",
                    result if isinstance(result, str) else str(result),
                )

                result = self._truncate_tool_output(result, tool_display_name)
                return result

            except Exception as e:
                execution.end_time = time.time()
                execution.error = str(e)

                self.context_manager.add_execution(
                    execution, context_id=self._conversation_of(tool_context)
                )

                raise

        agent_tool.on_invoke_tool = wrapped_invoke_tool
        return agent_tool

    def _create_context_aware_agent_tool(
        self,
        agent_key: str,
        sub_agent: Optional[Agent],
        tool_name: str,
        tool_description: str,
        context_strategy: str = "minimal",
        context_depth: int = 5,
        include_tool_history: bool = False,
    ) -> Any:
        """Create an agent tool that can share context with the sub-agent."""

        # Enhance tool description, but move common rules to the shared prompt (see settings.tools_common_rules)
        effective_description = tool_description or ""
        # Key local rules kept brief (one line), the rest in the shared block
        local_rule = 'Call: pass input (string; allowed aliases: task, message, prompt) and optional init_tools (JSON list of {"name": ..., "parameters": {...}} tool calls run before the agent starts).'
        if effective_description:
            effective_description = effective_description + "\n" + local_rule
        else:
            effective_description = local_rule

        @function_tool(
            name_override=tool_name,
            description_override=effective_description,
        )
        async def run_agent_with_context(
            context: RunContextWrapper,
            input: str,
            init_tools: Optional[str] = None,
        ) -> str:
            local_sub_agent = sub_agent
            if local_sub_agent is None:
                local_sub_agent = await self.create_agent(agent_key)

            # Prepare human-readable context for the sub-agent
            # At this level, input must be a string, as normalization happened in `wrapped_invoke_tool`
            if not isinstance(input, str) or not input.strip():
                return f"❌ Empty input for tool '{tool_name}'. Please provide a non-empty 'input' (string)."

            raw_input = input.strip()

            # Context is passed ONLY if a context_id is explicitly specified in
            # the request; it names the sub-agent session to continue.
            requested_context_id = self._extract_context_id_from_text(raw_input)
            should_include_context = requested_context_id is not None

            if should_include_context:
                enhanced_input = self.context_manager.get_context_for_agent_tool(
                    strategy=context_strategy,
                    depth=context_depth,
                    include_tools=include_tool_history,
                    task_input=raw_input,
                )
            else:
                # For new sessions, pass only the original request without context
                enhanced_input = raw_input

            # Inherit user_id from parent context
            parent_user_id = (
                context.context.user_id
                if hasattr(context, "context") and hasattr(context.context, "user_id")
                else None
            )

            # The sub-agent session is the requested context (a context id the
            # user typed into the task), or a new one. The session is keyed by
            # user: a named id never opens another user's session.
            inherited_context_id = _agent_tool_context_id.get()
            # Consume the handoff before running: nested calls allocate their own IDs.
            _agent_tool_context_id.set(None)
            sub_context_id = requested_context_id or inherited_context_id or f"ctx-{uuid.uuid4().hex[:8]}"
            session = self._get_agent_session(
                agent_key,
                f"{sub_context_id}@{parent_user_id}" if parent_user_id else sub_context_id,
            )
            # A legacy session may still hold answers with the service footer.
            await self._strip_legacy_context_footers(session)

            # Create GridRunContext for sub-agent with LOCAL session access
            parent_pipeline_id = (
                context.context.pipeline_id
                if hasattr(context, "context")
                and hasattr(context.context, "pipeline_id")
                else None
            )
            parent_step_id = (
                context.context.step_id
                if hasattr(context, "context") and hasattr(context.context, "step_id")
                else None
            )
            sub_run_ctx = GridRunContext(
                factory=self,
                agent_id=agent_key,
                system_access_active=getattr(
                    getattr(context, "context", None), "system_access_active", False
                ),
                context_id=sub_context_id,
                session=session,
                action_state=delegated_state(
                    getattr(getattr(context, "context", None), "action_state", None),
                    tool_name,
                    raw_input,
                ),
                action_depth=(
                    getattr(getattr(context, "context", None), "action_depth", 0) or 0
                )
                + 1,
                user_id=parent_user_id,
                container_id=self.container_id,
                pipeline_id=parent_pipeline_id,
                parent_step_id=parent_step_id,
                execution_mode="serial_subtree" if parent_pipeline_id else None,
                # The user's Stop reaches the sub-agent too: it ends after its step.
                run_control=getattr(getattr(context, "context", None), "run_control", None),
                # Its own identity: a task it claims is owned by this sub-agent
                # run, not by the user or by the run that called it.
                run_id=new_run_id("agent"),
                parent_run_id=getattr(getattr(context, "context", None), "run_id", None),
                # Пин инструкций проекта вызывающего хода: тот же объект,
                # дальше — рекурсивно вниз по дереву. Для broker-дерева
                # пин сразу пересекается с актуальной аудиторией хоста.
                project_instructions_snapshot=refreshed_snapshot_of_context(
                    getattr(context, "context", None),
                    audience_fn=getattr(self, "_project_instruction_audience", None),
                ),
                # Система дочернего запуска: та же, что у вызывающего дерева
                # (configured-делегат внутри одной системы).
                system_key=system_key_of_context(getattr(context, "context", None))
                or system_key_of_factory(self),
            )
            # A sub-agent reports into its caller's view (the web trace, not the
            # console), through a child that keeps its prose out of the answer
            # and nests its steps under the call that started it.
            sub_observer = (
                getattr(getattr(context, "context", None), "stream_observer", None)
                or self._stream_observer
            )
            nested_observer = hasattr(sub_observer, "nested")
            if nested_observer:
                # The badge shows the delegate's catalog name, not its bare
                # key; the block title keeps the key, the colour its stable
                # system/agent key below.
                try:
                    delegate_name = getattr(self.config.get_agent(agent_key), "name", None) or agent_key
                except Exception:
                    delegate_name = agent_key
                sub_observer = sub_observer.nested(
                    agent_key,
                    call_id=getattr(context, "tool_call_id", None),
                    # The configured agent of this factory's system: the same
                    # ``system/agent`` key routing writes when that agent
                    # answers directly, so its badge keeps one colour across
                    # both paths and never merges with a same-named agent of
                    # another system. A freshly minted context id would be
                    # an ephemeral run, not an identity, so it stays out.
                    author_key=self.agent_author_key(agent_key),
                    author_label=delegate_name,
                    tool_name=tool_name,
                )
            sub_run_ctx.stream_observer = sub_observer

            # Внутренний исполнитель получает весь активный снимок как
            # корень (для broker-дерева он уже сужен): агент на этот вызов —
            # клон, кеш фабрики с инструкциями этого чата не мутируем.
            _child_section = (
                sub_run_ctx.project_instructions_snapshot.render_root()
                if sub_run_ctx.project_instructions_snapshot is not None
                else None
            )
            _cached_sub_agent = local_sub_agent
            if _child_section:
                _clone = getattr(self, "_per_turn_agent", None)
                local_sub_agent = _clone(local_sub_agent) if callable(_clone) else copy.copy(local_sub_agent)
                local_sub_agent.instructions = append_section(
                    getattr(local_sub_agent, "instructions", None), _child_section
                )

            preamble = await self._auto_run_preamble(
                agent_key,
                self.config.get_agent(agent_key),
                local_sub_agent,
                sub_run_ctx,
                user_message=enhanced_input,
            )
            init_info = ""
            if init_tools:
                try:
                    parsed_init_tools = json.loads(init_tools) if isinstance(init_tools, str) else init_tools
                    if not isinstance(parsed_init_tools, list):
                        raise ValueError("init_tools must be a JSON list")
                except (ValueError, TypeError) as exc:
                    # An init_tool list the caller wrote badly is a required
                    # preparation that did not happen: the agent must not start
                    # as if it had its context. The caller sees the error.
                    logger.warning("Invalid init_tools for agent %s: %s", agent_key, exc)
                    # Nothing was run under this run id, but its preparation
                    # may already have claimed a task: settle it, don't leave
                    # it owned by a run that never starts.
                    settle_task_bindings(
                        sub_run_ctx, "not_started", "the init_tools could not be read"
                    )
                    return (
                        f"❌ Agent '{agent_key}' did not start: its init_tools are "
                        f"not a valid JSON list ({type(exc).__name__}: {exc}). "
                        "Nothing was run; fix init_tools and call again."
                    )
                # init_tools are the caller's calls made before the agent
                # starts. They may use only the tools the target is given, plus
                # (for a configured agent) its own declared auto_run_tools: a
                # name it does not have is refused, never fetched from the
                # registry.
                init_pool = await self._resolve_init_tool_pool(
                    parsed_init_tools,
                    list(local_sub_agent.tools or []),
                    agent_key=agent_key,
                )
                init_info = await self._execute_init_tools(
                    parsed_init_tools, init_pool, sub_run_ctx
                )
                if not init_info.ok:
                    # Required preparation failed (tool raised, was missing,
                    # returned a failure, or the policy refused it): report the
                    # real reason to the caller instead of running the model on
                    # partial or refused context. A policy refusal is not
                    # retried or bypassed.
                    logger.warning(
                        "init_tools of agent %s did not finish: %s",
                        agent_key, init_info.failure_report(),
                    )
                    # A step that succeeded before the failure may have claimed
                    # a task. The model never starts, so this run must hand it
                    # back as not started instead of leaving it claimed forever.
                    settle_task_bindings(
                        sub_run_ctx, "not_started", "the required preparation did not finish"
                    )
                    return (
                        f"❌ Agent '{agent_key}' did not start: "
                        f"{init_info.failure_report('its required init_tools')}. "
                        "Nothing it was asked to do was run."
                    )
            if preamble or init_info:
                prefix = "\n\n".join(part for part in (preamble, init_info) if part)
                enhanced_input = f"{prefix}\n\n[Current user request]\n\n{enhanced_input}"

            # Непосредственно перед запуском потомка: отзыв аудитории во
            # время подготовки (create/preamble/init_tools) обрежет секцию
            # в клоне и в контексте запуска. Только broker-дерево; обычный
            # пин не перепроверяется.
            if sub_run_ctx.system_access_active:
                _refreshed = refreshed_snapshot_of_context(
                    sub_run_ctx,
                    audience_fn=getattr(self, "_project_instruction_audience", None),
                )
                if _refreshed is not sub_run_ctx.project_instructions_snapshot:
                    sub_run_ctx.project_instructions_snapshot = _refreshed
                    _fresh_section = (
                        _refreshed.render_root()
                        if _refreshed is not None else None
                    )
                    if _fresh_section and local_sub_agent is _cached_sub_agent:
                        _clone = getattr(self, "_per_turn_agent", None)
                        local_sub_agent = (
                            _clone(local_sub_agent) if callable(_clone)
                            else copy.copy(local_sub_agent))
                    local_sub_agent.instructions = append_section(
                        getattr(_cached_sub_agent, "instructions", None), _fresh_section)

            set_current_factory(self)
            run_error: Optional[str] = None
            result = None
            # The sub-agent is bounded by its own limit; its caller's clock
            # stops meanwhile (core.deadlines), so a coordinator is never cut
            # off while it waits for the agents it called.
            timeout = self.config.get_agent_timeout(agent_key)
            deadline = Deadline(timeout)
            # How the caller continues it after a stop: its session is kept.
            resume_note = (
                f"\n\nIts session is kept: call {tool_name} again with input that "
                f"includes {sub_context_id} to continue it where it stopped."
            )
            caller = getattr(getattr(context, "context", None), "context_id", None) or "default"
            # How this sub-agent run ended, for the tasks it holds.
            ending = "error"
            # Its preparation and its model share one run identity: keep the
            # tasks they claimed live while it works (core.tracker_lifecycle).
            lease_keeper = start_lease_keeper(sub_run_ctx)
            try:
                # The devices it uses are its own while it runs (core.devices.hub).
                with waiting_for_delegate(), holding(f"{agent_key}-{sub_context_id}", default=caller):
                    async with deadline:
                        # Дочерняя секция уже в клоне агента, а init/preamble
                        # выше не отказали: модель действительно стартует —
                        # только теперь включение в запрос считается фактом.
                        record_instruction_delivery(
                            self, snapshot_of_context(sub_run_ctx),
                            path="configured_delegate", agent=local_sub_agent,
                            context=sub_run_ctx, agent_key=agent_key,
                            prefer_root=True,
                        )
                        result = get_runner().run_streamed(
                            starting_agent=local_sub_agent,
                            input=enhanced_input,
                            context=sub_run_ctx,
                            session=session,
                            max_turns=runner_max_turns(self.config.get_max_turns(agent_key)),
                            run_config=self._run_config(agent_key, observer=sub_observer),
                        )
                        control = sub_run_ctx.run_control
                        if control is not None:
                            control.attach(result)
                        try:
                            await self._consume_stream(
                                result,
                                observer=sub_observer,
                                agent_key=agent_key,
                                action_state=sub_run_ctx.action_state,
                            )
                        finally:
                            if control is not None:
                                control.detach(result)
                if control is not None and control.stop_requested and result.final_output is None:
                    # Its finished steps are in its session; the caller is told
                    # it stopped, then stops after this step itself.
                    ending = "cancelled"
                    output = interrupted_run_report(result, f"Agent {agent_key}", StopRequested())
                else:
                    ending = "completed"
                    output = run_output_text(result, f"Agent {agent_key}")
            except (MaxTurnsExceeded, ModelBehaviorError, AgentsUserError) as exc:
                # The sub-agent stopped, but its caller goes on: it gets what the
                # sub-agent did so far instead of a bare error, and can decide
                # whether to retry without repeating work already done.
                run_error = str(exc) or type(exc).__name__
                ending = "attempt_limit" if isinstance(exc, MaxTurnsExceeded) else "error"
                logger.warning("Sub-agent %s stopped: %s: %s", agent_key, type(exc).__name__, run_error)
                output = interrupted_run_report(result, f"Agent {agent_key}", exc)
                if isinstance(exc, MaxTurnsExceeded):
                    output += resume_note
            except TimeoutError as exc:
                ending = "timeout"
                if timeout <= 0 or not deadline.expired():
                    ending = "error"
                    run_error = str(exc) or type(exc).__name__
                    raise
                from core.factory.turns import TIMEOUT_REPORT, limit_report_seconds

                run_error = f"no answer within the agent timeout ({timeout:g} s)"
                logger.warning("Sub-agent %s stopped after %s s", agent_key, timeout)
                control = sub_run_ctx.run_control
                report = ""
                if not (control is not None and control.stop_requested):
                    report, _ = await self._report_after_turn_limit(
                        local_sub_agent, sub_run_ctx, session, sub_observer, agent_key,
                        sub_run_ctx.action_state, message=TIMEOUT_REPORT, seconds=limit_report_seconds(timeout),
                    )
                output = (
                    f"[Agent {agent_key} ran out of time ({timeout:g} s); its report of the work so far:]\n{report}"
                    if report
                    else interrupted_run_report(result, f"Agent {agent_key}", TimeoutError(run_error))
                ) + resume_note
            except BaseException as exc:
                ending = "cancelled" if isinstance(exc, asyncio.CancelledError) else "error"
                run_error = str(exc) or type(exc).__name__
                raise
            finally:
                # The tasks this sub-agent claimed say how its run ended before
                # its caller sees the answer (core.tracker_lifecycle).
                if lease_keeper is not None:
                    lease_keeper.stop()
                settle_task_bindings(sub_run_ctx, ending)
                reset_current_factory()
                if nested_observer and hasattr(sub_observer, "finish"):
                    try:
                        sub_observer.finish(error=run_error)
                    except Exception:
                        logger.debug("Failed to settle sub-agent trace", exc_info=True)

            # Record the result as an assistant message so the main agent can discuss and provide corrections
            try:
                self.context_manager.add_tool_result_as_message(
                    tool_name, output, context_id=self._conversation_of(context)
                )
            except Exception as exc:
                logger.debug(
                    "Failed to record tool result in context: %s", exc, exc_info=exc
                )

            return output

        return run_agent_with_context

    def _conversation_of(self, tool_context: Any) -> Optional[str]:
        """The conversation a tool call belongs to, when its run names one.

        None - the running turn's own, which the context manager knows - for a
        run whose context id is not a conversation (a sub-agent's session).
        """
        context_id = getattr(getattr(tool_context, "context", None), "context_id", None)
        return context_id if self.context_manager.has_context(context_id) else None

    def _extract_context_id_from_text(self, text: Optional[str]) -> Optional[str]:
        """Extract context identifier (ctx-XXXXXXXX) from arbitrary text."""
        if not text:
            return None
        match = CONTEXT_ID_REGEX.search(text)
        return match.group(0).lower() if match else None
