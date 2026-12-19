from abc import ABC, abstractmethod
from typing import Any, Dict

from schemas.response_schemas import EvalRunResponse


class SkippedEvalRunResponse(EvalRunResponse):
    """Result of an ML eval that could not evaluate the text, e.g. its model is not loaded.

    Continuous evals record it as a skipped run with this reason rather than as a
    failure. Callers that only read score and reason see score 0 and the reason.
    """


class BaseMLScorer(ABC):
    @abstractmethod
    def run(self, text: str, config: Dict[str, Any]) -> EvalRunResponse:
        raise NotImplementedError
