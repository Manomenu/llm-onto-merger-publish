#!/usr/bin/env python3
"""Have an independent LLM judge whether new relations are true.

The judge sees only labels and definitions from the input ontologies, in random order,
mixed with control relations whose answer is known; it is not told which is which or
what produced them.  Its result can be trusted only as far as it gets the controls
right, so both are reported.  Use a model from another family than the merging one, and
have a person confirm a sample (the output CSV has an empty column for that).

    uv run python tests/new_knowledge.py ... --export relations.csv --controls 40
    OPENROUTER_API_KEY=... uv run python tests/judge_new_relations.py \\
        --relations relations.csv --model google/gemini-3.8-flash --output judged.csv
"""

import argparse
import asyncio
import csv
import os
import random
from collections import Counter, defaultdict
from pathlib import Path
from typing import Literal

from openai import AsyncOpenAI
from pydantic import BaseModel

from new_knowledge import Relation, read_relations

_BATCH = 15
_ATTEMPTS = 3
_INSTRUCTIONS = """You check statements about concepts of the domain: {domain}.
Each statement is "SUBJECT -- relation -- OBJECT". Names joined by " / " are synonyms.
"is a" means that every instance of the subject is an instance of the object.
Judge what the statement says, not whether it is useful. Give one verdict:
- correct: true as stated
- incorrect: false as stated; this includes a part, member or stage of the object
  stated as a kind of it, the two directions swapped, and unrelated concepts
- same: subject and object are the same concept, so neither is a kind of the other
- unclear: the names and definitions do not let an expert decide
"""


class Verdict(BaseModel):
    number: int
    reason: str
    verdict: Literal["correct", "incorrect", "same", "unclear"]


class Verdicts(BaseModel):
    verdicts: list[Verdict]


def _statement(number: int, r: Relation) -> str:
    text = f"{number}. {r.subject_label} -- {r.predicate_label} -- {r.object_label}"
    for role, definition in (("subject", r.subject_definition), ("object", r.object_definition)):
        if definition:
            text += f"\n   {role} defined as: {definition[:400]}"
    return text


async def _judge(
    client: AsyncOpenAI, model: str, domain: str, batch: list[Relation], limit: asyncio.Semaphore
) -> tuple[dict[int, Verdict], float]:
    statements = "\n".join(_statement(i, r) for i, r in enumerate(batch, 1))
    cost = 0.0
    for _ in range(_ATTEMPTS):
        async with limit:
            answer = await client.chat.completions.parse(
                model=model, response_format=Verdicts, max_tokens=16_000,
                extra_body={"usage": {"include": True}},
                messages=[
                    {"role": "system", "content": _INSTRUCTIONS.format(domain=domain)},
                    {"role": "user", "content": statements},
                ],
            )
        cost += getattr(answer.usage, "cost", None) or 0.0
        parsed = answer.choices[0].message.parsed
        verdicts = {v.number: v for v in parsed.verdicts} if parsed else {}
        if set(verdicts) == set(range(1, len(batch) + 1)):
            return verdicts, cost
    return {}, cost


async def judge(
    relations: list[Relation], model: str, domain: str, parallel: int = 4
) -> tuple[list[tuple[Relation, Verdict | None]], float]:
    relations = random.Random(0).sample(relations, len(relations))
    batches = [relations[i:i + _BATCH] for i in range(0, len(relations), _BATCH)]
    limit = asyncio.Semaphore(parallel)
    async with AsyncOpenAI(
        base_url="https://openrouter.ai/api/v1", api_key=os.environ["OPENROUTER_API_KEY"]
    ) as client:
        answers = await asyncio.gather(*(_judge(client, model, domain, b, limit) for b in batches))
    judged = [
        (relation, verdicts.get(i))
        for batch, (verdicts, _) in zip(batches, answers) for i, relation in enumerate(batch, 1)
    ]
    return judged, sum(cost for _, cost in answers)


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--relations", required=True, type=Path)
    parser.add_argument("--model", required=True, help="OpenRouter model id of the judge")
    parser.add_argument("--domain", required=True, help="e.g. 'mouse and human anatomy'")
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()

    judged, cost = asyncio.run(judge(read_relations(args.relations), args.model, args.domain))
    counts: dict[str, Counter] = defaultdict(Counter)
    with args.output.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(
            f, fieldnames=[*Relation.model_fields, "verdict", "reason", "verdict_of_a_person"]
        )
        writer.writeheader()
        for relation, verdict in judged:
            given = verdict.verdict if verdict else "no answer"
            counts[relation.origin][given] += 1
            reason = verdict.reason if verdict else ""
            writer.writerow(relation.model_dump() | {"verdict": given, "reason": reason})

    columns = ("correct", "incorrect", "same", "unclear", "no answer")
    print("origin", "relations", *columns, sep=",")
    for origin, verdicts in counts.items():
        print(origin, verdicts.total(), *(verdicts[c] for c in columns), sep=",")
    print(f"cost: {cost:.4f} USD")


if __name__ == "__main__":
    main()
