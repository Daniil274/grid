"""Application-layer support services for agent runtime orchestration."""

from __future__ import annotations

from typing import Callable, Iterable, Optional

from agents import SQLiteSession

from core.config.config import Config
from core.conversation.context import ContextManager
from core.managers.instructions_builder import InstructionsBuilder
from core.managers.model_manager import ModelManager
from core.models.model_access import ModelAccess
from core.managers.session_manager import SessionManager


class AgentRuntimeSupport:
    """Compose runtime support services used by AgentFactory."""

    def __init__(
        self,
        *,
        config: Config,
        context_manager: ContextManager,
        container_id: Optional[str] = None,
        session_factory: Optional[Callable[[str], SQLiteSession]] = None,
        session_namespace: Optional[str] = None,
        session_db_path: Optional[str] = None,
        model_access: Optional[ModelAccess] = None,
    ) -> None:
        self.model_manager = ModelManager(config, model_access)
        self.instructions_builder = InstructionsBuilder(
            config=config,
            context_manager=context_manager,
            container_id=container_id,
        )
        # The file the sessions live in, so the manager can delete the sessions
        # of a deleted conversation as well as close them (SessionManager).
        self.session_manager = SessionManager(
            session_factory=session_factory,
            namespace=session_namespace,
            db_path=session_db_path,
        )

    @property
    def access(self) -> ModelAccess:
        return self.model_manager.access

    @property
    def agent_sessions(self) -> dict[tuple[str, str], SQLiteSession]:
        """Expose cached sessions for compatibility with existing callers/tests."""
        return self.session_manager._agent_sessions

    def resolve_model_key(self, key: Optional[str]) -> str:
        return self.model_manager.resolve_model_key(key)

    def get_openai_client_for_model(self, model_key: str):
        return self.model_manager.get_openai_client_for_model(model_key)

    def is_reasoning_model_name(self, model_name: str) -> bool:
        return self.model_manager.is_reasoning_model_name(model_name)

    def get_agent_session(self, agent_key: str, context_id: str) -> SQLiteSession:
        return self.session_manager.get_agent_session(agent_key, context_id)

    async def cleanup_sessions(self) -> None:
        await self.session_manager.cleanup_sessions()

    def delete_context_sessions(self, context_ids: Iterable[str]) -> int:
        """The sessions of conversations that are gone, deleted
        (SessionManager.delete_context_sessions); the rows removed."""
        return self.session_manager.delete_context_sessions(context_ids)

    def sessions_stats(self) -> dict:
        """What the session cache holds now (SessionManager.stats)."""
        return self.session_manager.stats()
