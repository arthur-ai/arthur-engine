import uuid
from typing import List, Optional, Type, Union, cast

from arthur_common.models.common_schemas import VariableTemplateValue
from arthur_common.models.llm_model_providers import (
    LLMConfigSettings,
    LLMResponseFormat,
    MessageRole,
    ModelProvider,
    OpenAIMessage,
)
from litellm import ModelResponse
from pydantic import BaseModel, TypeAdapter
from sqlalchemy.orm import Session

from clients.llm.llm_client import LLMClient
from db_models.llm_eval_models import DatabaseLLMEval, DatabaseLLMEvalVersionTag
from repositories.base_llm_repository import BaseLLMRepository
from repositories.model_provider_repository import ModelProviderRepository
from schemas.agentic_prompt_schemas import AgenticPrompt
from schemas.enums import EvalKind
from schemas.llm_eval_schemas import (
    BinaryOutputFormat,
    Eval,
    EvalOutputFormat,
    ReasonedScore,
)
from schemas.request_schemas import (
    BaseCompletionRequest,
    CreateEvalRequest,
    PromptCompletionRequest,
)
from schemas.response_schemas import (
    EvalRunResponse,
    LLMEvalsVersionListResponse,
    LLMVersionResponse,
)
from services.prompt.chat_completion_service import ChatCompletionService
from services.prompt.prompt_caching import (
    apply_eval_prompt_caching,
    eval_prompt_cache_key,
)
from services.prompt.scaledown_decisions import (
    VERDICT_QUESTION,
    decisions_question,
    decisions_text,
    score_decisions_answer,
)
from utils.judge_mode import JudgeMode, judge_mode

_OUTPUT_FORMAT: TypeAdapter[Optional[EvalOutputFormat]] = TypeAdapter(
    Optional[EvalOutputFormat],
)

llm_eval_system_instructions = """
You are a helpful assistant that adheres exactly to the following instructions.

You will be given a set of instructions and respond with a boolean score and a reason for your score.
The detail for how and what you should score will be provided in the instructions.
"""


class LLMEvalsRepository(
    BaseLLMRepository[DatabaseLLMEval, DatabaseLLMEvalVersionTag, CreateEvalRequest],
):
    db_model: Type[DatabaseLLMEval] = DatabaseLLMEval
    tag_db_model: Type[DatabaseLLMEvalVersionTag] = DatabaseLLMEvalVersionTag
    version_list_response_model: Type[BaseModel] = LLMEvalsVersionListResponse
    # eval_types = None → no filter; this repo handles all types stored in llm_evals
    default_eval_type = EvalKind.LLM_AS_A_JUDGE

    def __init__(self, db_session: Session):
        super().__init__(db_session)
        self.model_provider_repo = ModelProviderRepository(db_session)
        self.chat_completion_service = ChatCompletionService()

    def from_db_model(self, db_eval: DatabaseLLMEval) -> Eval:
        tags = self._get_all_tags_for_item_version(db_eval)

        return Eval(
            name=db_eval.name,
            eval_kind=db_eval.eval_type or EvalKind.LLM_AS_A_JUDGE,
            model_name=db_eval.model_name,
            model_provider=(
                ModelProvider(db_eval.model_provider)
                if db_eval.model_provider
                else None
            ),
            instructions=db_eval.instructions,
            variables=db_eval.variables,
            tags=tags,
            config=db_eval.config if db_eval.config else None,
            created_at=db_eval.created_at,
            deleted_at=db_eval.deleted_at,
            version=db_eval.version,
            output_format=_OUTPUT_FORMAT.validate_python(db_eval.output_format),
        )

    def _to_versions_reponse_item(
        self,
        db_item: DatabaseLLMEval,
        tags: Optional[List[str]] = None,
    ) -> LLMVersionResponse:
        tags = self._get_all_tags_for_item_version(db_item)

        return LLMVersionResponse(
            version=db_item.version,
            eval_kind=db_item.eval_type,
            created_at=db_item.created_at,
            deleted_at=db_item.deleted_at,
            model_provider=(
                ModelProvider(db_item.model_provider)
                if db_item.model_provider
                else None
            ),
            model_name=db_item.model_name,
            tags=tags,
        )

    def _clear_db_item_data(self, db_item: DatabaseLLMEval) -> None:
        db_item.model_name = ""
        db_item.instructions = ""
        db_item.config = None
        db_item.output_format = None

    def _extract_variables_from_item(self, item: CreateEvalRequest) -> List[str]:
        return list(
            self.chat_completion_service.find_undeclared_variables_in_text(
                item.instructions,
            ),
        )

    def from_llm_eval_to_agentic_prompt(
        self,
        llm_eval: Eval,
        response_format: Optional[Union[LLMResponseFormat, Type[BaseModel]]] = None,
    ) -> AgenticPrompt:
        if llm_eval.model_name is None:
            raise ValueError(
                f"LLM eval '{llm_eval.name}' has no model_name configured.",
            )
        if llm_eval.model_provider is None:
            raise ValueError(
                f"LLM eval '{llm_eval.name}' has no model_provider configured.",
            )
        if llm_eval.instructions is None:
            raise ValueError(
                f"LLM eval '{llm_eval.name}' has no instructions configured.",
            )
        messages = [
            OpenAIMessage(
                role=MessageRole.SYSTEM,
                content=llm_eval_system_instructions,
            ),
            OpenAIMessage(role=MessageRole.USER, content=llm_eval.instructions),
        ]

        config_dict = {}
        if llm_eval.config:
            if isinstance(llm_eval.config, dict):
                config_dict = {
                    k: v for k, v in llm_eval.config.items() if v is not None
                }
            else:
                config_dict = llm_eval.config.model_dump(exclude_none=True)

        self.model_provider_repo.apply_eval_defaults(
            llm_eval.model_provider,
            llm_eval.model_name,
            config_dict,
        )

        if response_format is not None:
            config_dict["response_format"] = response_format

        return AgenticPrompt(
            name=llm_eval.name,
            model_name=llm_eval.model_name,
            model_provider=llm_eval.model_provider,
            messages=messages,
            version=llm_eval.version,
            created_at=llm_eval.created_at,
            deleted_at=llm_eval.deleted_at,
            config=LLMConfigSettings(**config_dict),
            tools=None,
        )

    def save_llm_item(
        self,
        task_id: str,
        item_name: str,
        item: CreateEvalRequest,
        commit: bool = True,
    ) -> Eval:
        if item.model_name == "":
            raise ValueError("Model name cannot be empty.")
        return cast(
            Eval,
            super().save_llm_item(task_id, item_name, item, commit=commit),
        )

    def run_llm_eval(
        self,
        task_id: str,
        eval_name: str,
        org_id: uuid.UUID,
        version: str = "latest",
        completion_request: Optional[BaseCompletionRequest] = None,
        add_cache_breakpoint: bool = True,
    ) -> EvalRunResponse:
        if not self.model_provider_repo:
            raise ValueError("Model provider repository not initialized")

        # get the llm eval
        llm_eval = self.get_llm_item(task_id, eval_name, version)

        if llm_eval.deleted_at is not None:
            raise ValueError(
                f"Cannot run this llm eval because it was deleted on: {llm_eval.deleted_at}",
            )

        if llm_eval.model_provider is None:
            raise ValueError(
                f"LLM eval '{llm_eval.name}' has no model_provider configured.",
            )
        if llm_eval.model_name is None:
            raise ValueError(
                f"LLM eval '{llm_eval.name}' has no model_name configured.",
            )

        # get the llm client
        llm_client = self.model_provider_repo.get_model_provider_client(
            provider=llm_eval.model_provider,
        )

        variables = []
        if completion_request and completion_request.variables:
            variables = completion_request.variables

        mode = judge_mode(llm_eval.model_provider, llm_eval.model_name)
        if mode == JudgeMode.SCALEDOWN_DECISIONS:
            return self._run_scaledown_decisions_eval(
                llm_eval=llm_eval,
                llm_client=llm_client,
                variables=variables,
                org_id=org_id,
            )
        if mode is None:
            raise ValueError(
                f"Model {llm_eval.model_name} with provider {llm_eval.model_provider} does not support structured outputs",
            )

        # create the full completion request
        prompt_completion_request = PromptCompletionRequest(
            variables=variables,
            stream=False,
            strict=True,
        )

        # run the chat completion
        agentic_prompt = self.from_llm_eval_to_agentic_prompt(
            llm_eval=llm_eval,
            response_format=ReasonedScore,
        )

        model, completion_params = self.chat_completion_service._get_completion_params(
            agentic_prompt,
            prompt_completion_request,
        )
        apply_eval_prompt_caching(
            completion_params,
            provider=llm_eval.model_provider,
            model_name=llm_eval.model_name,
            instructions=llm_eval.instructions or "",
            cache_key=eval_prompt_cache_key(task_id, eval_name, llm_eval.version),
            add_cache_breakpoint=add_cache_breakpoint,
        )
        llm_model_response = llm_client.completion(
            model=model,
            org_id=org_id,
            **completion_params,
        )

        if llm_model_response.structured_output_response is None:
            raise ValueError(
                f"No structured output response from model {llm_eval.model_name} with provider {llm_eval.model_provider}",
            )

        if not isinstance(
            llm_model_response.structured_output_response,
            ReasonedScore,
        ):
            raise TypeError("Structured output is not a ReasonedScore instance")

        return EvalRunResponse(
            reason=llm_model_response.structured_output_response.reason,
            score=llm_model_response.structured_output_response.score,
            cost=llm_model_response.cost or "",
        )

    def _run_scaledown_decisions_eval(
        self,
        llm_eval: Eval,
        llm_client: LLMClient,
        variables: List[VariableTemplateValue],
        org_id: uuid.UUID,
    ) -> EvalRunResponse:
        """Run a judge through ScaleDown's decisions API. It takes no system prompt
        and no response_format, so the eval's instructions become the question and
        its variables the text being judged. The eval's LLM config does not apply.

        The question refers to variables by name: with their values pasted in, the
        judge gets the same text twice and its yes/no answers become unreliable.
        """
        output_format = llm_eval.output_format or BinaryOutputFormat()
        instructions = self.chat_completion_service.replace_variables(
            {
                variable.name: variable.name if variable.value else ""
                for variable in variables
            },
            [OpenAIMessage(role=MessageRole.USER, content=llm_eval.instructions)],
        )[0].content
        if not isinstance(instructions, str):
            raise TypeError("Rendered eval instructions are not text")
        if llm_eval.model_name is None:
            raise ValueError(
                f"LLM eval '{llm_eval.name}' has no model_name configured."
            )

        llm_model_response = llm_client.completion(
            model=(
                f"{ModelProvider.SCALEDOWN.value}/"
                f"{llm_eval.model_name.removeprefix(f'{ModelProvider.SCALEDOWN.value}/')}"
            ),
            org_id=org_id,
            messages=[
                {"role": "user", "content": decisions_text(variables, instructions)},
            ],
            questions={
                VERDICT_QUESTION: decisions_question(output_format, instructions),
            },
        )

        response = llm_model_response.response
        content = (
            response.choices[0].message.get("content")
            if isinstance(response, ModelResponse) and response.choices
            else None
        )
        if not isinstance(content, str) or not content:
            raise ValueError("No answer from ScaleDown decisions")
        score, reason = score_decisions_answer(output_format, content)
        return EvalRunResponse(
            reason=reason,
            score=score,
            cost=llm_model_response.cost or "",
        )

    def get_llm_item(
        self,
        task_id: str,
        item_name: str,
        item_version: str = "latest",
    ) -> Eval:
        return cast(
            Eval,
            super().get_llm_item(task_id, item_name, item_version),
        )
