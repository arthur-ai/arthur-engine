import logging
from datetime import datetime, timezone
from typing import Literal, Union, cast

from arthur_common.models.llm_model_providers import (
    LLMTool,
    MessageRole,
    ModelProvider,
    OpenAIMessage,
)
from pydantic import Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from db_models.task_models import DatabaseTask
from repositories.agentic_prompts_repository import AgenticPromptRepository
from schemas.agentic_prompt_schemas import AgenticPrompt
from schemas.request_schemas import CreateAgenticPromptRequest
from services.chatbot.chatbot_prompts import (
    CALL_ARTHUR_API_TOOL,
    SEARCH_ARTHUR_API_TOOL,
    SUMMARIZE_HISTORY_PROMPT,
    SYSTEM_PROMPT,
)
from services.onboarding.analysis_explore import (
    AGENT_PROMPT_NAME,
    EXPLORE_SYSTEM_PROMPT,
    EXPLORE_USER_MESSAGE,
    READER_PROMPT_NAME,
    READER_SYSTEM_PROMPT,
    READER_USER_MESSAGE,
    agent_definitions,
    reader_definitions,
)
from utils.constants import (
    ARTHUR_SYSTEM_TASK_ID,
    ARTHUR_SYSTEM_TASK_NAME,
    CHATBOT_PROMPT_NAME,
    CHATBOT_SUMMARIZER_PROMPT_NAME,
    EMPTY_MODEL_NAME,
    EMPTY_MODEL_PROVIDER,
    PRODUCTION_TAG,
    SYSTEM_ORG_ID,
)

logger = logging.getLogger(__name__)

# Arbitrary fixed ID used as a PostgreSQL advisory lock key to serialize
# system task initialization across concurrent workers/replicas.
_SYSTEM_TASK_INIT_LOCK_ID = 8675309

# Onboarding prompts the analysis no longer runs, deleted from the system task at start.
RETIRED_ONBOARDING_PROMPTS = (
    "onboarding_recommendation",
    "onboarding_understand",
    "onboarding_understand_more",
)


class SeededPromptRequest(CreateAgenticPromptRequest):
    """A prompt Arthur seeds, which may leave the model to the instance's default."""

    model_provider: Union[ModelProvider, Literal["empty"]] = Field(  # type: ignore[assignment]
        description="Provider of the LLM model, or 'empty' for the default model provider",
    )


def _default_model_prompt(
    system: str,
    user: str,
    tools: list[LLMTool],
) -> SeededPromptRequest:
    """A prompt Arthur ships that runs on the default model, with no answer format.

    It sets no answer limit: the model that will run it is not known here, and a fixed
    number is too low for a model that reasons before it answers and too high for a
    small one. With none set, the model's own maximum applies, as for the chatbot."""
    return SeededPromptRequest(
        model_name=EMPTY_MODEL_NAME,
        model_provider=cast(Literal["empty"], EMPTY_MODEL_PROVIDER),
        messages=[
            OpenAIMessage(role=MessageRole.SYSTEM, content=system),
            OpenAIMessage(role=MessageRole.USER, content=user),
        ],
        tools=tools,
        config=None,
    )


def onboarding_analysis_prompts() -> dict[str, SeededPromptRequest]:
    """The onboarding analysis prompts as Arthur ships them, by name, on the default
    model: the agent's instructions, its first message and its tools, as the run sends
    them, and the same for a helper that reads one slice of the traces for it."""
    return {
        AGENT_PROMPT_NAME: _default_model_prompt(
            EXPLORE_SYSTEM_PROMPT,
            EXPLORE_USER_MESSAGE,
            agent_definitions(),
        ),
        READER_PROMPT_NAME: _default_model_prompt(
            READER_SYSTEM_PROMPT,
            READER_USER_MESSAGE,
            reader_definitions(),
        ),
    }


class SystemTaskRepository:
    def __init__(self, db_session: Session):
        self.db_session = db_session
        self.agentic_prompt_repo = AgenticPromptRepository(db_session)

    def _create_chatbot_prompt(self) -> None:
        """
        Create the chatbot system prompt if it doesn't already exist.
        If a production-tagged prompt already exists, leave it as-is to preserve
        user-configured model provider and model name.
        """
        model_provider = ModelProvider.ANTHROPIC
        model_name = "claude-sonnet-4-6"

        try:
            existing = cast(
                AgenticPrompt,
                self.agentic_prompt_repo.get_llm_item_by_tag(
                    task_id=ARTHUR_SYSTEM_TASK_ID,
                    item_name=CHATBOT_PROMPT_NAME,
                    tag="production",
                ),
            )

            # Preserve the user's configured model. If the stored value is the
            # "empty" SDG sentinel (shouldn't happen for chatbot), fall back to
            # the default above.
            if existing.model_provider != EMPTY_MODEL_PROVIDER:
                model_provider = ModelProvider(existing.model_provider)
            model_name = existing.model_name

            self.agentic_prompt_repo.delete_llm_item(
                ARTHUR_SYSTEM_TASK_ID,
                CHATBOT_PROMPT_NAME,
            )
            logger.info("Deleting old chatbot prompt.")
        except ValueError:
            pass

        prompt = self.agentic_prompt_repo.save_llm_item(
            task_id=ARTHUR_SYSTEM_TASK_ID,
            item_name=CHATBOT_PROMPT_NAME,
            item=CreateAgenticPromptRequest(
                model_name=model_name,
                model_provider=model_provider,
                messages=[
                    OpenAIMessage(role=MessageRole.SYSTEM, content=SYSTEM_PROMPT),
                ],
                tools=[SEARCH_ARTHUR_API_TOOL, CALL_ARTHUR_API_TOOL],
                config=None,
            ),
        )
        self.agentic_prompt_repo.add_tag_to_llm_item_version(
            task_id=ARTHUR_SYSTEM_TASK_ID,
            item_name=CHATBOT_PROMPT_NAME,
            item_version=str(prompt.version),
            tag="production",
        )
        logger.info("Chatbot prompt created.")

    def _create_chatbot_summarizer_prompt(self) -> None:
        """Create the chatbot summarizer prompt for compressing conversation history."""
        model_provider = ModelProvider.ANTHROPIC
        model_name = "claude-sonnet-4-6"

        try:
            existing = cast(
                AgenticPrompt,
                self.agentic_prompt_repo.get_llm_item_by_tag(
                    task_id=ARTHUR_SYSTEM_TASK_ID,
                    item_name=CHATBOT_SUMMARIZER_PROMPT_NAME,
                    tag="production",
                ),
            )

            # Preserve the user's configured model. If the stored value is the
            # "empty" SDG sentinel (shouldn't happen for chatbot), fall back to
            # the default above.
            if existing.model_provider != EMPTY_MODEL_PROVIDER:
                model_provider = ModelProvider(existing.model_provider)
            model_name = existing.model_name

            self.agentic_prompt_repo.delete_llm_item(
                ARTHUR_SYSTEM_TASK_ID,
                CHATBOT_SUMMARIZER_PROMPT_NAME,
            )
            logger.info("Deleting old chatbot summarizer prompt.")
        except ValueError:
            pass

        messages = [
            OpenAIMessage(
                role=MessageRole.SYSTEM,
                content=SUMMARIZE_HISTORY_PROMPT,
            ),
            OpenAIMessage(
                role=MessageRole.USER,
                content="""PREVIOUS CONVERSATION:

                {{prev_conversation}}""",
            ),
        ]

        prompt = self.agentic_prompt_repo.save_llm_item(
            task_id=ARTHUR_SYSTEM_TASK_ID,
            item_name=CHATBOT_SUMMARIZER_PROMPT_NAME,
            item=CreateAgenticPromptRequest(
                model_name=model_name,
                model_provider=model_provider,
                messages=messages,
                tools=[],
                config=None,
            ),
        )
        self.agentic_prompt_repo.add_tag_to_llm_item_version(
            task_id=ARTHUR_SYSTEM_TASK_ID,
            item_name=CHATBOT_SUMMARIZER_PROMPT_NAME,
            item_version=str(prompt.version),
            tag="production",
        )
        logger.info("Chatbot summarizer prompt created.")

    def _seed_prompt(self, name: str, prompt: CreateAgenticPromptRequest) -> None:
        """Save Arthur's version of a prompt and tag it `production`, unless a version is
        already `production`. That version is left as it is, whatever its number, so a
        user's choice is never replaced; unlike the chatbot's prompts, these are never
        deleted and recreated.
        """
        try:
            production = cast(
                AgenticPrompt,
                self.agentic_prompt_repo.get_llm_item_by_tag(
                    task_id=ARTHUR_SYSTEM_TASK_ID,
                    item_name=name,
                    tag=PRODUCTION_TAG,
                ),
            )
        except ValueError:
            pass
        else:
            logger.info(
                f"Prompt {name} version {production.version} is production; leaving it.",
            )
            return

        saved = self.agentic_prompt_repo.save_llm_item(
            task_id=ARTHUR_SYSTEM_TASK_ID,
            item_name=name,
            item=prompt,
        )
        self.agentic_prompt_repo.add_tag_to_llm_item_version(
            task_id=ARTHUR_SYSTEM_TASK_ID,
            item_name=name,
            item_version=str(saved.version),
            tag=PRODUCTION_TAG,
        )
        logger.info(f"Prompt {name} version {saved.version} created.")

    def _seed_onboarding_prompts(self) -> None:
        for name in RETIRED_ONBOARDING_PROMPTS:
            try:
                self.agentic_prompt_repo.delete_llm_item(ARTHUR_SYSTEM_TASK_ID, name)
            except ValueError:
                continue
            logger.info(f"Retired prompt {name} deleted.")
        for name, prompt in onboarding_analysis_prompts().items():
            self._seed_prompt(name, prompt)

    def _ensure_system_task(self) -> None:
        """Create the Arthur system task, which holds Arthur's own prompts, unless it
        exists."""
        existing = self.db_session.get(DatabaseTask, ARTHUR_SYSTEM_TASK_ID)
        if existing is None:
            now = datetime.now(timezone.utc)
            self.db_session.add(
                DatabaseTask(
                    id=ARTHUR_SYSTEM_TASK_ID,
                    name=ARTHUR_SYSTEM_TASK_NAME,
                    created_at=now,
                    updated_at=now,
                    is_agentic=True,
                    is_autocreated=False,
                    is_system_task=True,
                    org_id=SYSTEM_ORG_ID,
                ),
            )
            self.db_session.commit()
            logger.info("Arthur system task created.")

    def _create_chatbot_prompts(self) -> None:
        self._create_chatbot_prompt()
        self._create_chatbot_summarizer_prompt()

    def _is_postgresql(self) -> bool:
        return (
            self.db_session.bind is not None
            and self.db_session.bind.dialect.name == "postgresql"
        )

    def initialize_system_tasks(self) -> None:
        # Use a non-blocking advisory lock so only the first worker runs the
        # delete-and-recreate sequence. Other workers skip immediately.
        # Advisory locks are PostgreSQL-specific; skip locking on other backends
        # (e.g. SQLite in tests).
        if self._is_postgresql():
            logger.info("Acquiring system task initialization lock.")
            result = self.db_session.execute(
                text("SELECT pg_try_advisory_lock(:lock_id)"),
                {"lock_id": _SYSTEM_TASK_INIT_LOCK_ID},
            )
            acquired = result.scalar()

            if not acquired:
                logger.info(
                    "System task initialization already in progress on another worker, skipping.",
                )
                return

        try:
            # The system task first: both sets of prompts are saved in it.
            self._ensure_system_task()
            self._create_chatbot_prompts()
            self._seed_onboarding_prompts()
        finally:
            if self._is_postgresql():
                self.db_session.execute(
                    text("SELECT pg_advisory_unlock(:lock_id)"),
                    {"lock_id": _SYSTEM_TASK_INIT_LOCK_ID},
                )
                logger.info("Released system task initialization lock.")
