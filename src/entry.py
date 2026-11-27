
import json
import math
from collections.abc import Sequence
from typing import Protocol, TypedDict, cast

from workers import Request, Response, WorkerEntrypoint


class EmbeddingResult(TypedDict):
    data: list[list[float]]


class AIService(Protocol):
    async def run(self, model: str, inputs: dict[str, list[str]]) -> EmbeddingResult: ...


class WorkerEnvironment(Protocol):
    AI: AIService


def cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    return dot / (norm_a * norm_b)


class Default(WorkerEntrypoint):
    async def fetch(self, _request: Request) -> Response:
        reports = [
            "operation: upload; symptom: crash; entity: pdf; trigger: large file",
            "operation: upload; symptom: crash; entity: document; trigger: large file",
            "operation: download; symptom: freeze; entity: pdf; trigger: large file",
            "operation: login; symptom: authentication failure; trigger: incorrect password",
        ]

        environment = cast(WorkerEnvironment, self.env)
        result = await environment.AI.run(
            "@cf/baai/bge-m3",
            {"text": reports},
        )

        vectors = result["data"]

        return Response(
            json.dumps(
                {
                    reports[i]: cosine_similarity(vectors[0], vectors[i])
                    for i in range(1, len(reports))
                }
            ),
            headers={"content-type": "application/json"},
        )
