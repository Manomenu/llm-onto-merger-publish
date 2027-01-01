"""What a run does when the LLM cannot be reached, tested with a stand-in LLM.

Run: uv run pytest tests/test_failed_calls.py
"""

import asyncio
from types import SimpleNamespace

import httpx
import pytest
from openai import APIStatusError
from test_anonymous_expressions import _write
from test_merge_decisions import FIRST, PREFIXES, SECOND, A, B

from llm_onto_merger import merger
from llm_onto_merger.alignment.alignment import Alignment
from llm_onto_merger.load_arguments import LoadedArguments
from llm_onto_merger.merge_environments import module

# U+2028 in a comment must not be read as the end of a saved answer.
COMMENT = {"uri": "zz:New", "tuples": [("zz:New", "af:comment", "one\u2028two")]}
ANSWER = {"Merged_Ontology": [COMMENT], "Was_Alignment_Applied": True}


class StandInLLM:
    """Refuses the calls whose numbers are in *refused* and answers the others."""

    default_options: dict = {}

    def __init__(self, refused=(), answer=ANSWER, error=None):
        self.calls, self.refused, self.answer = 0, refused, answer
        self.error = error or ConnectionError("no connection")

    async def run(self, request, options):
        self.calls += 1
        if self.calls in self.refused:
            raise RuntimeError("the client wraps the error") from self.error
        return SimpleNamespace(value=self.answer, usage_details=None)


def refusal(status, **headers):
    response = httpx.Response(status, headers=headers, request=httpx.Request("POST", "http://llm"))
    return APIStatusError("refused", response=response, body=None)


class TwoPairs:
    async def create_alignment(self, base, candidate):
        return [
            Alignment(entity1=A + a, entity2=B + b, measure=1.0, relation="=")
            for a, b in (("Lung", "Lung"), ("Plant", "Body_Part"))
        ]


@pytest.fixture
def run(tmp_path, monkeypatch):
    waits = []

    async def sleep(seconds):
        waits.append(seconds)

    monkeypatch.setattr(module.asyncio, "sleep", sleep)
    monkeypatch.setattr(module.random, "uniform", lambda low, high: low)
    base, candidate = _write(tmp_path, PREFIXES + FIRST, PREFIXES + SECOND)
    out = tmp_path / "out"

    def _run(llm, **options):
        monkeypatch.setattr(merger, "build_merge_agent", lambda *_: llm)
        args = LoadedArguments(
            base_path=str(base), candidate_path=str(candidate), output_dir=str(out),
            parallel_llm_request_count=1, **options,
        )
        asyncio.run(merger.LLMOntologyMerger.merge(args, TwoPairs()))

    _run.out, _run.waits = out, waits
    return _run


def test_refused_call_is_repeated_after_a_growing_wait(run):
    llm = StandInLLM(refused=(1, 2))
    run(llm)
    assert (llm.calls, run.waits) == (4, list(module._RETRY_WAITS[:2]))
    assert (run.out / "merged_ontology.owl").is_file()


def test_the_wait_the_provider_asks_for_is_kept(run):
    run(StandInLLM(refused=(1,), error=refusal(402, **{"Retry-After": "45"})))
    assert run.waits == [45]


@pytest.mark.parametrize("status", [401, 402, 403])
def test_spent_or_refused_key_stops_the_run_at_once(run, status):
    llm = StandInLLM(refused=range(1, 100), error=refusal(status))
    with pytest.raises(module.UnansweredRequestError):
        run(llm)
    assert run.waits == []


def test_run_stops_when_the_llm_stays_silent_and_resume_asks_only_for_the_rest(run):
    with pytest.raises(module.UnansweredRequestError, match="--resume"):
        run(StandInLLM(refused=range(2, 100)))
    assert not (run.out / "merged_ontology.owl").exists()
    assert len((run.out / "answers.jsonl").read_text().split("\n")) - 1 == 1

    llm = StandInLLM()
    run(llm, resume=True)
    assert llm.calls == 1
    assert len((run.out / "answers.jsonl").read_text().split("\n")) - 1 == 2
    assert (run.out / "merged_ontology.owl").is_file()


def test_answer_that_does_not_parse_is_kept_as_the_models_failure(run):
    llm = StandInLLM(answer="not an ontology")
    run(llm)
    assert (llm.calls, run.waits) == (2, [])
    assert (run.out / "answers.jsonl").read_text().count('"answer":null') == 2


def test_replay_never_calls_the_llm(run):
    run(StandInLLM())
    replay = str(run.out / "answers.jsonl")
    llm = StandInLLM()
    run(llm, replay=replay)
    assert llm.calls == 0
    (run.out / "answers.jsonl").write_text("")
    with pytest.raises(KeyError, match="no saved answer"):
        run(llm, replay=replay)
