"""
Unit tests for core/agent_factory.py module.
"""

import copy
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import yaml
import pytest

from core.agent_factory import AgentFactory
from core.config import Config
from core.config.prompt_sections import PromptSection
from core.credentials import CredentialError
from core.factory.failures import is_retriable
from core.factory.models import ModelProvider
from core.fallback_model import AllModelsFailedError, FallbackModel
from core.model_access import ModelAccess
from utils.exceptions import AgentError


class TestAgentFactory:
    """Test AgentFactory class functionality."""

    @pytest.mark.parametrize("reasoning", [None, {"effort": "low"}])
    def test_parallel_tool_calls_follow_the_agent_setting(self, reasoning):
        """Off unless the agent opts in, with or without reasoning overrides."""
        models = ModelProvider(config=None, runtime_support=None, compact_config=None)
        model_config = Mock(max_tokens=100, reasoning=reasoning, modalities=None)

        assert models.settings(model_config).parallel_tool_calls is False
        assert models.settings(model_config, True).parallel_tool_calls is True

    def test_coordinator_example_batches_tool_calls(self):
        config = Config("examples/coordinator-pipeline/config.yaml")
        assert config.get_agent("coordinator").parallel_tool_calls is True
        assert config.get_agent("general_purpose").parallel_tool_calls is False

    def test_openai_client_uses_configured_provider_headers(self):
        provider = Mock(default_headers={"User-Agent": "grid-test/1.0"})
        config = Mock()
        config.get_provider.return_value = provider
        config.get_proxy_for_provider.return_value = None
        models = ModelProvider(config=config, runtime_support=None, compact_config=None)

        with patch("core.model_access.AsyncOpenAI") as client_class:
            models.make_client(
                api_key="test-key",
                base_url="https://api.example.com/v1",
                provider_key="example",
            )

        assert client_class.call_args.kwargs["default_headers"] == {
            "User-Agent": "grid-test/1.0"
        }
    
    def test_agent_factory_init(self, config_file):
        """Test agent factory initialization."""
        config = Config(str(config_file))
        factory = AgentFactory(config)
        
        assert factory.config is config
        assert factory.context_manager is not None
        assert len(factory._agent_cache) == 0
        assert len(factory._tool_cache) == 0
        assert len(factory.mcp) == 0
        assert len(factory._agent_sessions) == 0
    
    def test_agent_factory_init_with_working_directory(self, config_file, temp_dir):
        """Test agent factory initialization with working directory override."""
        config = Config(str(config_file))
        factory = AgentFactory(config, str(temp_dir))
        
        # AgentFactory calls config.set_working_directory with the override
        # Since allow_path_override is True in sample_config, it should update the working directory
        assert factory.config is config
        
        # We verify the factory updated the config's working directory
        assert factory.config.get_working_directory() == str(temp_dir)
    
    @pytest.mark.asyncio
    async def test_agent_factory_initialize(self, config_file):
        """Test agent factory async initialization."""
        config = Config(str(config_file))
        factory = AgentFactory(config)
        
        # Should not raise any exceptions
        result = await factory.initialize()
        assert result is None
    
    def test_resolve_model_key_with_none(self, config_file):
        """Test resolving model key when None provided."""
        config = Config(str(config_file))
        factory = AgentFactory(config)
        
        # Should return default agent's model
        model_key = factory.resolve_model_key(None)
        assert model_key == "gpt-4"  # From sample config
    
    def test_resolve_model_key_with_model_key(self, config_file):
        """Test resolving model key when valid model key provided."""
        config = Config(str(config_file))
        factory = AgentFactory(config)
        
        model_key = factory.resolve_model_key("gpt-4")
        assert model_key == "gpt-4"
    
    def test_resolve_model_key_with_agent_key(self, config_file):
        """Test resolving model key when agent key provided."""
        config = Config(str(config_file))
        factory = AgentFactory(config)
        
        model_key = factory.resolve_model_key("test_agent")
        assert model_key == "gpt-4"  # test_agent uses gpt-4 model
    
    def test_resolve_model_key_with_invalid_key(self, config_file):
        """Test resolving model key with invalid key falls back to default."""
        config = Config(str(config_file))
        factory = AgentFactory(config)
        
        model_key = factory.resolve_model_key("invalid_key")
        assert model_key == "gpt-4"  # Should fallback to default
    
    def test_get_openai_client_for_model(self, config_file):
        """Test getting OpenAI client for model."""
        config = Config(str(config_file))
        factory = AgentFactory(config)
        
        with patch.dict('os.environ', {'OPENAI_API_KEY': 'test-key'}):
            client, model_name = factory.get_openai_client_for_model("gpt-4")
            
            assert client is not None
            assert hasattr(client, 'chat')  # AsyncOpenAI client
            assert model_name == "gpt-4"
    
    def test_get_openai_client_for_model_no_api_key(self, config_file):
        """Test getting OpenAI client with missing API key."""
        config = Config(str(config_file))
        factory = AgentFactory(config)
        
        with patch.dict('os.environ', {}, clear=True):
            with pytest.raises(AgentError, match="API key not found"):
                factory.get_openai_client_for_model("gpt-4")
    
    def test_get_agent_session_creates_new(self, config_file):
        """Test that _get_agent_session creates new session."""
        config = Config(str(config_file))
        factory = AgentFactory(config)
        
        with patch('core.agent_factory.FileSQLiteSession') as mock_session_class:
            mock_session = Mock()
            mock_session_class.return_value = mock_session
            
            session = factory._get_agent_session("test_agent", "test_context")
            
            assert session is mock_session
            assert ("test_agent", "test_context") in factory._agent_sessions
            mock_session_class.assert_called_once_with(
                "agent_test_agent_test_context", factory._agent_session_db_path, codec=None
            )
    
    def test_get_agent_session_reuses_existing(self, config_file):
        """Test that _get_agent_session reuses existing session."""
        config = Config(str(config_file))
        factory = AgentFactory(config)
        
        # First call
        with patch('core.agent_factory.FileSQLiteSession') as mock_session_class:
            mock_session = Mock()
            mock_session_class.return_value = mock_session
            
            session1 = factory._get_agent_session("test_agent", "test_context")
            session2 = factory._get_agent_session("test_agent", "test_context")
            
            assert session1 is session2
            mock_session_class.assert_called_once()  # Only called once

    def test_persistent_session_db_path_lives_under_user_logs(self, config_file, monkeypatch, tmp_path):
        """Test durable session DB path is created under ~/.grid/logs by default."""
        grid_home = tmp_path / "grid_home"
        monkeypatch.setenv("USERPROFILE", str(grid_home))  # Windows
        monkeypatch.setenv("HOME", str(grid_home))

        config = Config(str(config_file))
        factory = AgentFactory(config)

        expected = grid_home / ".grid" / "logs" / "agent_sessions.db"
        assert Path(factory._agent_session_db_path).resolve() == expected.resolve()
        assert expected.parent.exists()

    def test_transient_provider_failures_are_retried(self):
        """Test transient provider/network failures are treated as retriable."""
        assert is_retriable(Exception("Connection error while streaming response"))
        assert is_retriable(AgentError("rate limit exceeded by provider"))
        assert is_retriable(Exception("all providers exhausted"))
        assert is_retriable(Exception("HTTP 503: upstream_unavailable"))
        assert is_retriable(AgentError("upstream unavailable"))
        assert is_retriable(Exception("server_error: Сервис временно недоступен"))
        assert not is_retriable(Exception("tool arguments are invalid"))

    def test_all_models_failed_is_not_retried(self):
        assert not is_retriable(AllModelsFailedError("all failed"))

    def test_a_spent_account_is_not_retried(self):
        """A 429 that names a spent account does not clear by waiting: the same
        model would answer the same way, and the chain behind it can work."""
        assert not is_retriable(
            AgentError(
                "Error code: 429 - {'error': {'type': 'exceeded_current_quota_error', "
                "'message': 'Your account is suspended due to insufficient balance, "
                "please recharge your account or check your plan and billing details'}}"
            )
        )
        assert not is_retriable(Exception("Error code: 429 - insufficient_quota"))
        # A bare 429 is still a burst of traffic, and is worth waiting out.
        assert is_retriable(Exception("Error code: 429 - rate limit reached for requests"))
        # A bare streaming APIError names the spent plan only in words; the
        # word "provider" must not reclassify it as a transient outage, and a
        # refusal named only by the exception class counts as spent too.
        assert not is_retriable(Exception(
            "The ChatGPT user has reached their Subscription Sharing usage limit. "
            "Ask the user to try again after their usage limit resets or use an API key instead. (provider)"
        ))
        assert not is_retriable(Exception("Your subscription has ended. Please upgrade your plan."))
        assert not is_retriable(Exception("billing quota exhausted for this key"))
        go_usage_limit = type("GoUsageLimit", (Exception,), {})
        assert not is_retriable(go_usage_limit())
    
    def test_is_reasoning_model_name(self, config_file):
        """Test reasoning model detection."""
        config = Config(str(config_file))
        factory = AgentFactory(config)
        
        # Reasoning models
        assert factory.models.is_reasoning_model_name("o3-mini")
        assert factory.models.is_reasoning_model_name("o4-mini-high")
        assert factory.models.is_reasoning_model_name("deepseek-r1")
        assert factory.models.is_reasoning_model_name("reasoning-model")
        assert factory.models.is_reasoning_model_name("thinking-ai")
        
        # Non-reasoning models
        assert not factory.models.is_reasoning_model_name("gpt-4")
        assert not factory.models.is_reasoning_model_name("claude-3")
        assert not factory.models.is_reasoning_model_name("llama2")
        assert not factory.models.is_reasoning_model_name("")
        assert not factory.models.is_reasoning_model_name(None)

    @pytest.mark.asyncio
    async def test_create_agent_success(self, config_file):
        """Test successful agent creation."""
        config = Config(str(config_file))
        factory = AgentFactory(config)
        
        with patch('core.factory.models.AsyncOpenAI') as mock_openai, \
             patch('core.factory.models.VisionChatCompletionsModel') as mock_model, \
             patch('core.agent_factory.Agent') as mock_agent_class, \
             patch.dict('os.environ', {'OPENAI_API_KEY': 'test-key'}), \
             patch.object(factory, '_get_agent_tools', return_value=[], new_callable=AsyncMock), \
             patch.object(factory, '_build_agent_instructions', return_value="Test instructions"), \
             patch.object(factory.mcp, 'for_tools', return_value=[], new_callable=AsyncMock):
            
            mock_client = Mock()
            mock_openai.return_value = mock_client
            
            mock_model_instance = Mock()
            mock_model.return_value = mock_model_instance
            
            mock_agent = Mock()
            mock_agent_class.return_value = mock_agent
            
            agent = await factory.create_agent("test_agent")
            
            assert agent is mock_agent
            assert "test_agent" in factory._agent_cache
            mock_agent_class.assert_called_once()
            
            # Verify agent creation call
            call_args = mock_agent_class.call_args
            assert call_args[1]['name'] == "Test Agent"
            assert call_args[1]['instructions'] == "Test instructions"
            # One model still goes through FallbackModel (it keeps images from a blind model).
            assert [c.model for c in call_args[1]['model'].candidates] == [mock_model_instance]

    @pytest.mark.asyncio
    async def test_create_agent_builds_ordered_model_fallback(self, config_file):
        """A model list becomes one SDK model that preserves configured order."""
        config = Config(str(config_file))
        config.config.models["gpt-4-backup"] = config.config.models["gpt-4"].model_copy(
            update={"name": "gpt-4-backup"}
        )
        config.config.agents["test_agent"].model = ["gpt-4", "gpt-4-backup"]
        factory = AgentFactory(config, str(config_file.parent))

        first_model = Mock()
        backup_model = Mock()
        with patch('core.factory.models.VisionChatCompletionsModel', side_effect=[first_model, backup_model]), \
             patch('core.agent_factory.Agent') as mock_agent_class, \
             patch.dict('os.environ', {'OPENAI_API_KEY': 'test-key'}), \
             patch.object(factory, '_get_agent_tools', return_value=[], new_callable=AsyncMock), \
             patch.object(factory, '_build_agent_instructions', return_value="Test instructions"), \
             patch.object(factory.mcp, 'for_tools', return_value=[], new_callable=AsyncMock):
            mock_agent_class.return_value = Mock()
            await factory.create_agent("test_agent")

        fallback = mock_agent_class.call_args.kwargs["model"]
        assert isinstance(fallback, FallbackModel)
        assert [candidate.key for candidate in fallback.candidates] == [
            "gpt-4",
            "gpt-4-backup",
        ]
        assert [candidate.model for candidate in fallback.candidates] == [
            first_model,
            backup_model,
        ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("missing_first", [False, True])
    async def test_create_agent_skips_models_without_credentials(self, config_file, missing_first):
        """An optional ChatGPT login must not block an available API model."""
        config = Config(str(config_file))
        config.config.providers["chatgpt"] = config.get_provider("openai").model_copy(
            update={"name": "chatgpt", "auth": "chatgpt"}
        )
        config.config.models["plan-model"] = config.get_model("gpt-4").model_copy(
            update={"name": "plan-model", "provider": "chatgpt"}
        )
        keys = ["plan-model", "gpt-4"] if missing_first else ["gpt-4", "plan-model"]
        config.config.agents["test_agent"].model = keys
        source = Mock()
        source.available.side_effect = lambda provider: provider.auth != "chatgpt"
        factory = AgentFactory(
            config, str(config_file.parent), model_access=ModelAccess(source)
        )
        available_model = Mock()
        with patch('core.factory.models.VisionChatCompletionsModel', return_value=available_model), \
             patch('core.agent_factory.Agent') as agent_class, \
             patch.object(factory, '_get_agent_tools', return_value=[], new_callable=AsyncMock), \
             patch.object(factory, '_build_agent_instructions', return_value="Test instructions"):
            agent_class.return_value = Mock()
            await factory.create_agent("test_agent")

        assert [c.model for c in agent_class.call_args.kwargs["model"].candidates] == [available_model]
        assert agent_class.call_args.kwargs["model_settings"].store is None
        assert factory._agent_cache["test_agent"]._grid_model_key == "gpt-4"

    @pytest.mark.asyncio
    async def test_create_agent_reports_when_no_model_has_credentials(self, config_file):
        config = Config(str(config_file))
        source = Mock()
        source.available.return_value = False
        factory = AgentFactory(config, model_access=ModelAccess(source))

        with pytest.raises(AgentError, match="No credential for provider 'openai'") as error:
            await factory.create_agent("test_agent")
        assert isinstance(error.value.__cause__, CredentialError)

    @pytest.mark.asyncio
    async def test_an_edited_models_list_applies_to_the_next_turn(self, config_file, sample_config):
        """A cached agent must not outlive its config: a turn runs the chain on disk."""
        config = Config(str(config_file))
        factory = AgentFactory(config, str(config_file.parent))

        with patch('core.factory.models.VisionChatCompletionsModel') as chat_model, \
             patch('core.agent_factory.Agent') as agent_class, \
             patch.dict('os.environ', {'OPENAI_API_KEY': 'test-key'}), \
             patch.object(factory, '_get_agent_tools', return_value=[], new_callable=AsyncMock), \
             patch.object(factory, '_build_agent_instructions', return_value="Test instructions"), \
             patch.object(factory.mcp, 'for_tools', return_value=[], new_callable=AsyncMock):
            agent_class.return_value = Mock()
            await factory.create_agent("test_agent")
            await factory.create_agent("test_agent")
            assert agent_class.call_count == 1  # unchanged config: one cached agent

            edited = copy.deepcopy(sample_config)
            edited["models"]["gpt-4-backup"] = {
                "name": "gpt-4-backup",
                "provider": "openai",
                "temperature": 0.7,
                "max_tokens": 4000,
                "use_responses_api": False,
            }
            edited["agents"]["test_agent"]["model"] = ["gpt-4", "gpt-4-backup"]
            config_file.write_text(yaml.dump(edited), encoding="utf-8")

            await factory.create_agent("test_agent")

        assert agent_class.call_count == 2  # the edit rebuilt the agent
        chain = agent_class.call_args.kwargs["model"].candidates
        assert [candidate.key for candidate in chain] == ["gpt-4", "gpt-4-backup"]

    @pytest.mark.asyncio
    async def test_an_edited_model_binding_applies_to_the_next_turn(self, config_file, sample_config):
        """The slug a model sends follows its entry on disk, not the one at process start."""
        config = Config(str(config_file))
        factory = AgentFactory(config, str(config_file.parent))

        with patch('core.factory.models.VisionChatCompletionsModel') as chat_model, \
             patch('core.agent_factory.Agent') as agent_class, \
             patch.dict('os.environ', {'OPENAI_API_KEY': 'test-key'}), \
             patch.object(factory, '_get_agent_tools', return_value=[], new_callable=AsyncMock), \
             patch.object(factory, '_build_agent_instructions', return_value="Test instructions"), \
             patch.object(factory.mcp, 'for_tools', return_value=[], new_callable=AsyncMock):
            agent_class.return_value = Mock()
            await factory.create_agent("test_agent")

            edited = copy.deepcopy(sample_config)
            edited["models"]["gpt-4"]["name"] = "gpt-4-edited"
            config_file.write_text(yaml.dump(edited), encoding="utf-8")

            await factory.create_agent("test_agent")

        assert agent_class.call_count == 2
        assert chat_model.call_args.kwargs["model"] == "gpt-4-edited"

    @pytest.mark.asyncio
    async def test_a_broken_edit_keeps_the_last_good_agent_running(self, config_file):
        """An invalid edit is refused and logged; the running chain never stops."""
        config = Config(str(config_file))
        factory = AgentFactory(config, str(config_file.parent))

        with patch('core.factory.models.VisionChatCompletionsModel') as chat_model, \
             patch('core.agent_factory.Agent') as agent_class, \
             patch.dict('os.environ', {'OPENAI_API_KEY': 'test-key'}), \
             patch.object(factory, '_get_agent_tools', return_value=[], new_callable=AsyncMock), \
             patch.object(factory, '_build_agent_instructions', return_value="Test instructions"), \
             patch.object(factory.mcp, 'for_tools', return_value=[], new_callable=AsyncMock):
            agent_class.return_value = Mock()
            await factory.create_agent("test_agent")

            config_file.write_text("providers: [this is not yaml", encoding="utf-8")
            await factory.create_agent("test_agent")

        assert agent_class.call_count == 1  # no rebuild and no crash: the cached agent serves on

    @pytest.mark.asyncio
    async def test_create_dynamic_agent_passes_model_config_flags(self, config_file):
        """Dynamic agents must apply the same VisionChatCompletionsModel flags as create_agent."""
        config = Config(str(config_file))
        factory = AgentFactory(config)

        model_cfg = config.get_model("gpt-4")
        model_cfg.preserve_reasoning_content = True

        with patch('core.factory.models.AsyncOpenAI'), \
             patch('core.factory.models.VisionChatCompletionsModel') as mock_model, \
             patch('core.agent_factory.Agent') as mock_agent_class, \
             patch.dict('os.environ', {'OPENAI_API_KEY': 'test-key'}), \
             patch.object(factory, '_resolve_tools_for_names', return_value=([], [], []), new_callable=AsyncMock), \
             patch.object(factory, '_build_dynamic_agent_instructions', return_value="instr"), \
             patch.object(factory.models, 'is_allowed', return_value=True):

            mock_model.return_value = Mock()
            mock_agent_class.return_value = Mock()

            await factory.create_dynamic_agent(
                name="dyn-test",
                instructions="do work",
                model_key="gpt-4",
            )

            mock_model.assert_called_once()
            assert mock_model.call_args.kwargs["preserve_reasoning_content"] is True

    @pytest.mark.asyncio
    async def test_create_dynamic_agent_falls_back_past_a_model_without_login(self, config_file):
        """An executor whose default model lost its login runs on the caller's next model."""
        config = Config(str(config_file))
        factory = AgentFactory(config)
        primary, fallback = Mock(name="primary"), Mock(name="fallback")

        def sdk_models(key):
            if key == "broken":
                raise CredentialError("No credential for provider 'zai'")
            return [(primary if key == "gpt-4" else fallback, config.get_model("gpt-4"), "")]

        with patch('core.agent_factory.Agent') as mock_agent_class, \
             patch.object(factory, '_resolve_tools_for_names', return_value=([], [], []), new_callable=AsyncMock), \
             patch.object(factory, '_build_dynamic_agent_instructions', return_value="instr"), \
             patch.object(factory, 'resolve_model_key', side_effect=lambda key: key), \
             patch.object(factory.models, 'is_allowed', return_value=True), \
             patch.object(factory.models, 'sdk_models', side_effect=sdk_models):
            mock_agent_class.return_value = Mock()

            await factory.create_dynamic_agent(
                name="dyn-test", instructions="x", model_key="broken",
                fallback_model_keys=["gpt-4", "gpt-4", "other"],
            )
            model = mock_agent_class.call_args.kwargs["model"]
            assert isinstance(model, FallbackModel)
            assert [c.key for c in model.candidates] == ["gpt-4", "other"]

            await factory.create_dynamic_agent(
                name="dyn-test", instructions="x", model_key="gpt-4",
            )
            assert [c.model for c in mock_agent_class.call_args.kwargs["model"].candidates] == [primary]
    
    @pytest.mark.asyncio
    async def test_create_agent_with_force_reload(self, config_file):
        """Test agent creation with force reload."""
        config = Config(str(config_file))
        factory = AgentFactory(config)
        
        with patch('core.factory.models.AsyncOpenAI'), \
             patch('core.factory.models.VisionChatCompletionsModel'), \
             patch('core.agent_factory.Agent') as mock_agent_class, \
             patch.dict('os.environ', {'OPENAI_API_KEY': 'test-key'}), \
             patch.object(factory, '_get_agent_tools', return_value=[], new_callable=AsyncMock), \
             patch.object(factory, '_build_agent_instructions', return_value="Test instructions"), \
             patch.object(factory.mcp, 'for_tools', return_value=[], new_callable=AsyncMock):
            
            mock_agent1 = Mock()
            mock_agent2 = Mock()
            mock_agent_class.side_effect = [mock_agent1, mock_agent2]
            
            # First creation
            agent1 = await factory.create_agent("test_agent")
            assert agent1 is mock_agent1
            
            # Force reload should create new agent
            agent2 = await factory.create_agent("test_agent", force_reload=True)
            assert agent2 is mock_agent2
            assert agent1 is not agent2
            
            assert mock_agent_class.call_count == 2
    
    @pytest.mark.asyncio
    async def test_create_agent_uses_cache(self, config_file):
        """Test that agent creation uses cache."""
        config = Config(str(config_file))
        factory = AgentFactory(config)
        
        with patch('core.factory.models.AsyncOpenAI'), \
             patch('core.factory.models.VisionChatCompletionsModel'), \
             patch('core.agent_factory.Agent') as mock_agent_class, \
             patch.dict('os.environ', {'OPENAI_API_KEY': 'test-key'}), \
             patch.object(factory, '_get_agent_tools', return_value=[], new_callable=AsyncMock), \
             patch.object(factory, '_build_agent_instructions', return_value="Test instructions"), \
             patch.object(factory.mcp, 'for_tools', return_value=[], new_callable=AsyncMock):
            
            mock_agent = Mock()
            mock_agent_class.return_value = mock_agent
            
            # First creation
            agent1 = await factory.create_agent("test_agent")
            assert agent1 is mock_agent
            
            # Second creation should use cache
            agent2 = await factory.create_agent("test_agent")
            assert agent2 is mock_agent
            assert agent1 is agent2
            
            # Agent should only be created once
            mock_agent_class.assert_called_once()
    
    @pytest.mark.asyncio
    async def test_create_agent_invalid_agent_key(self, config_file):
        """Test agent creation with invalid agent key."""
        config = Config(str(config_file))
        factory = AgentFactory(config)
        
        with pytest.raises(AgentError, match="Failed to create agent"):
            await factory.create_agent("invalid_agent")
    


    def test_build_agent_instructions_include_prompt_and_paths(self, config_file):
        """Instructions come from the instructions builder: prompt, paths, context reference."""
        config = Config(str(config_file))
        factory = AgentFactory(config)
        base = [PromptSection(key="base_prompt", content="Base prompt", scope="static")]

        with patch.object(config, "build_agent_prompt_sections", return_value=base):
            instructions = factory._build_agent_instructions("test_agent", "/test/context")

        assert instructions.startswith("Base prompt")
        assert "Path information:" in instructions
        assert "Context path: /test/context" in instructions
        assert "Context ID: " not in instructions  # the service id never reaches the model

    
    @pytest.mark.asyncio
    async def test_get_agent_tools_caching(self, config_file):
        """Test agent tools caching."""
        config = Config(str(config_file))
        factory = AgentFactory(config)
        
        agent_config = config.get_agent("test_agent")
        
        # Mock the tool configs to be found properly
        with patch.object(config, 'get_tool') as mock_get_tool, \
             patch('core.factory.tools.resolve_tool', side_effect=lambda name, loader: Mock()) as mock_resolve:
            
            # Mock tool configs as function type
            mock_tool_config = Mock()
            mock_tool_config.type = "function"
            mock_get_tool.return_value = mock_tool_config
            
            # First call
            tools1 = await factory._get_agent_tools(agent_config)
            
            # Second call should use cache
            tools2 = await factory._get_agent_tools(agent_config)
            assert tools1 is tools2
            
            # Each function tool was resolved once, with this config's loader
            assert [call.args for call in mock_resolve.call_args_list] == [
                ("file_read", config.project_tools_loader),
                ("file_write", config.project_tools_loader),
            ]
    


    def test_context_management_methods(self, config_file):
        """Test context management methods."""
        config = Config(str(config_file))
        factory = AgentFactory(config)
        
        # Test add_to_context
        factory.add_to_context("user", "test message")
        
        # Test get_context_info
        info = factory.get_context_info()
        assert "conversation_messages" in info
        assert "execution_history" in info
        
        # Test clear_context
        factory.clear_context()
        info_after_clear = factory.get_context_info()
        assert info_after_clear["conversation_messages"] == 0
    
    def test_cache_management(self, config_file):
        """Test cache management."""
        config = Config(str(config_file))
        factory = AgentFactory(config)
        
        # Add something to cache
        factory._agent_cache["test"] = Mock()
        factory._tool_cache["test"] = [Mock()]
        
        assert len(factory._agent_cache) == 1
        assert len(factory._tool_cache) == 1
        
        # Clear cache
        factory.clear_cache()
        
        assert len(factory._agent_cache) == 0
        assert len(factory._tool_cache) == 0
    
    @pytest.mark.asyncio
    async def test_cleanup(self, config_file):
        """Test cleanup method."""
        config = Config(str(config_file))
        factory = AgentFactory(config)
        
        # Add mock sessions and servers
        mock_session = Mock()
        factory._agent_sessions["test"] = mock_session
        
        mock_server = Mock()
        mock_server.cleanup = AsyncMock()
        factory.mcp._servers["test"] = mock_server
        
        await factory.cleanup()
        
        # Should call cleanup methods
        mock_session.close.assert_called_once()
        mock_session.clear_session.assert_not_called()
        mock_server.cleanup.assert_called_once()
        
        # Should clear caches
        assert len(factory._agent_sessions) == 0
        assert len(factory.mcp) == 0
        assert len(factory._agent_cache) == 0
    
    @pytest.mark.asyncio
    async def test_cleanup_with_exceptions(self, config_file):
        """Test cleanup method handles exceptions gracefully."""
        config = Config(str(config_file))
        factory = AgentFactory(config)
        
        # Add mock session that raises exception
        mock_session = Mock()
        mock_session.close.side_effect = Exception("Cleanup error")
        factory._agent_sessions["test"] = mock_session
        
        # Should not raise exception
        await factory.cleanup()
        
        # Should still clear caches despite exception
        assert len(factory._agent_sessions) == 0


def test_runner_max_turns_zero_means_no_limit():
    """0 is handed to the SDK runner as an infinite budget, not a literal 0."""
    import math

    from core.factory.run_context import runner_max_turns

    assert runner_max_turns(0) == math.inf
    assert runner_max_turns(5) == 5
    # An infinite bound never trips the SDK's `current_turn > max_turns` check.
    assert not (10_000 > runner_max_turns(0))


def test_an_unreadable_env_file_does_not_stop_the_import(monkeypatch):
    from core import agent_factory

    def unreadable():
        raise PermissionError(13, "Permission denied", ".env")

    monkeypatch.setattr(agent_factory, "load_dotenv", unreadable)

    agent_factory._load_env()
