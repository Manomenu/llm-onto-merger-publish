import asyncio
import hashlib
import os
import random
from pathlib import Path

from openai import APIStatusError
from pydantic import BaseModel
from rdflib import OWL, Graph, URIRef

from llm_onto_merger.cost_tracker import CostTracker
from llm_onto_merger.extract_environments.merge_environment import MergeEnvironment
from llm_onto_merger.logger import get_logger
from llm_onto_merger.ontology import (
    DropReport,
    Entity,
    entities_to_graph,
    local_name,
)

log = get_logger(__name__)

# Verbose error diagnostics: set LLM_MERGE_DEBUG=1 to dump the raw LLM response
# for environments that produced an empty merged graph DESPITE non-empty input
# (the genuinely interesting failures).  Used by scenario_4.sh.
_VERBOSE_ERRORS = os.environ.get("LLM_MERGE_DEBUG", "") not in ("", "0")


class MergedOntology(BaseModel):
    Merged_Ontology: list[Entity]
    Was_Alignment_Applied: bool


# Seconds to wait before each repeated call when the provider does not say how long.
# Doubling is what OpenRouter's documentation asks for; where it ends, after about 10
# minutes, is our choice: it changes when a dead run stops, never a result.
_RETRY_WAITS = (10, 20, 40, 80, 160, 320)

_MERGED_ONTOLOGY_SCHEMA = MergedOntology.model_json_schema()


def _local_keys(g: Graph) -> set[tuple[str, str, str]]:
    return {
        (local_name(str(s)), local_name(str(p)), local_name(str(o)))
        for s, p, o in g
        if isinstance(s, URIRef) and isinstance(o, URIRef)
    }


def _audit_merge(
    idx: int,
    env: MergeEnvironment,
    merged: Graph,
    n_entities: int | None = None,
    drop: DropReport | None = None,
    was_applied: bool | None = None,
    raw=None,
) -> None:
    """Per-env sanity checks. Emits warnings for suspicious merge outcomes."""
    input_graph = Graph()
    for t in env.onto_1:
        input_graph.add(t)
    for t in env.onto_2:
        input_graph.add(t)

    input_keys = _local_keys(input_graph)
    merged_keys = _local_keys(merged)
    added = merged_keys - input_keys
    deleted = input_keys - merged_keys
    kept = input_keys & merged_keys

    input_disjoint = sum(1 for _ in input_graph.triples((None, OWL.disjointWith, None)))
    merged_disjoint = sum(1 for _ in merged.triples((None, OWL.disjointWith, None)))

    log.info(
        "env %d audit | input=%d kept=%d added=%d deleted=%d | disjointWith %d→%d",
        idx,
        len(input_keys),
        len(kept),
        len(added),
        len(deleted),
        input_disjoint,
        merged_disjoint,
    )

    if len(merged) == 0:
        cause = ("DEGENERATE (empty input env — nothing to merge)"
                 if len(input_keys) == 0
                 else "REAL (non-empty input produced nothing)")
        log.error(
            "env %d: LLM returned EMPTY merged graph — cause: %s | input_keys=%d "
            "entities_received=%s dropped(invalid=%s,bad_subj=%s,bad_pred=%s) "
            "alignment_applied=%s",
            idx, cause, len(input_keys),
            n_entities if n_entities is not None else "?",
            len(drop.invalid_entities) if drop else "?",
            len(drop.bad_subject_entities) if drop else "?",
            len(drop.bad_predicate_triples) if drop else "?",
            was_applied,
        )
        if _VERBOSE_ERRORS and raw is not None and len(input_keys) > 0:
            log.error("env %d: EMPTY-with-input DEBUG | raw LLM response: %s",
                      idx, str(raw)[:4000])
    if len(added) == 0 and len(input_keys) > 0:
        log.warning(
            "env %d: LLM added 0 new triples (deleted %d) — possible dead merge",
            idx,
            len(deleted),
        )
    if len(input_keys) and len(kept) / len(input_keys) < 0.5:
        log.warning(
            "env %d: kept only %.1f%% of input triples — suspicious shrinkage",
            idx,
            100 * len(kept) / len(input_keys),
        )
    if input_disjoint and merged_disjoint > input_disjoint * 5:
        log.warning(
            "env %d: disjointWith count exploded %d → %d (>5x) — likely over-generation",
            idx,
            input_disjoint,
            merged_disjoint,
        )


class SavedAnswer(BaseModel):
    """One LLM answer, stored so that a run can be repeated without the LLM."""

    request_sha256: str
    answer: MergedOntology | None  # None: the answer did not parse


def _retry_wait(exc: Exception | None, default: int) -> float | None:
    """Seconds to wait before repeating the call that raised *exc*; None: do not repeat.

    A spent or refused key does not recover by waiting.  OpenRouter marks the 402 that
    does, too many calls in flight, with a Retry-After header.
    """
    while exc is not None and not isinstance(exc, APIStatusError):
        exc = exc.__cause__ or exc.__context__
    try:
        asked = float(exc.response.headers["Retry-After"]) if exc else 0.0
    except (KeyError, ValueError):
        asked = 0.0
    if exc is not None and exc.status_code in (401, 402, 403) and not asked:
        return None
    return max(asked, default) * random.uniform(1, 1.25)  # not all calls at one moment


class UnansweredRequestError(RuntimeError):
    """A call kept failing.  Merging the pair without the LLM would look like its decision."""


class MergeEnvironmentsModule:
    def __init__(
        self,
        agent,
        model: str | None = None,
        saved_answers: list[SavedAnswer] | None = None,
        answers_path: Path | None = None,
    ) -> None:
        """A request with a saved answer takes it; any other goes to *agent*.

        Each new answer is appended to *answers_path* at once, so a run that stops
        keeps what it has already paid for.
        """
        self._agent = agent
        self._saved = {a.request_sha256: a for a in saved_answers or []}
        self._answers_path = answers_path
        self._instruction_len = len(agent.default_options.get("instructions") or "") if agent else 0
        self.cost_tracker = CostTracker(model)

    async def merge(
        self, merge_environment: MergeEnvironment, idx: int = 0, total: int = 0
    ) -> tuple[Graph, DropReport, bool]:
        request, code_to_uri = merge_environment.to_string()
        n_triples = len(merge_environment.onto_1) + len(merge_environment.onto_2)
        log.info(
            "Passing %d triples from merge environment %d/%d to agent",
            n_triples,
            idx,
            total,
        )
        log.info(
            "Sending merge request | instruction: %d chars | request: %d chars | total: %d chars",
            self._instruction_len,
            len(request),
            self._instruction_len + len(request),
        )

        sha = hashlib.sha256(request.encode()).hexdigest()
        if sha in self._saved:
            merged, failure = self._saved[sha].answer, ValueError("failed in the saved run")
        elif self._agent is None:
            raise KeyError(
                f"environment {idx}: no saved answer for this prompt; the inputs, "
                "alignment, options or instruction differ from the saved run"
            )
        else:
            merged, failure = await self._ask(request, idx)
            if self._answers_path is not None:
                answer = SavedAnswer(request_sha256=sha, answer=merged)
                with self._answers_path.open("a", encoding="utf-8") as file:
                    file.write(answer.model_dump_json() + "\n")
        if merged is None:
            return self._fallback_merge(merge_environment, idx, failure)

        log.info("Received %d entities in merged ontology", len(merged.Merged_Ontology))
        if not merged.Was_Alignment_Applied:
            seed_label = (
                merge_environment.alignments[0].to_string()
                if merge_environment.alignments
                else "<unknown>"
            )
            log.info(
                "env %d: alignment NOT applied by LLM (seed: %s) — pair kept as separate entities",
                idx,
                seed_label,
            )
        merged_graph, drop_report = entities_to_graph(
            merged.Merged_Ontology, code_to_uri, merge_environment.expressions(),
            merge_environment.literals(),
        )
        _audit_merge(
            idx, merge_environment, merged_graph,
            n_entities=len(merged.Merged_Ontology),
            drop=drop_report,
            was_applied=merged.Was_Alignment_Applied,
            raw=merged,
        )
        return merged_graph, drop_report, merged.Was_Alignment_Applied

    async def _ask(self, request: str, idx: int) -> tuple[MergedOntology | None, Exception | None]:
        """Ask the LLM.  Returns (answer, None) or (None, what went wrong).

        A failed call (no connection, a refusal, a cut response) says nothing about the
        model: it is repeated, and when it keeps failing the run stops.  An answer that
        breaks the schema despite structured output is the model's failure and is kept.
        """
        for call, default_wait in enumerate((*_RETRY_WAITS, None), start=1):
            try:
                response = await self._agent.run(
                    request,
                    options={"response_format": _MERGED_ONTOLOGY_SCHEMA},
                )
                break
            except Exception as exc:
                wait = None if default_wait is None else _retry_wait(exc, default_wait)
                if wait is None:
                    raise UnansweredRequestError(
                        f"environment {idx}: the LLM did not answer "
                        f"(calls: {call}), last error: {exc}. The answers "
                        "received so far are saved; repeat the command with --resume."
                    ) from exc
                log.warning("env %d: call failed, next in %.0f s: %s", idx, wait, exc)
                await asyncio.sleep(wait)

        # Tokens are consumed (and billed) as soon as the call above succeeds,
        # regardless of whether the response body parses cleanly below.
        self.cost_tracker.record(idx, response.usage_details)
        try:
            return MergedOntology.model_validate(response.value), None
        except Exception as exc:
            return None, exc

    @staticmethod
    def _fallback_merge(
        env: MergeEnvironment, idx: int, exc: Exception
    ) -> tuple[Graph, DropReport, bool]:
        """Used when the LLM response can't be parsed: the environment is kept as it
        was and its pair counts as accepted, so integration merges it.  Every input
        triple survives; no relations or comments are added."""
        seed_label = (
            env.alignments[0].to_string() if env.alignments else "<unknown>"
        )
        log.warning(
            "env %d: LLM response could not be parsed (%s: %s) — "
            "falling back to a plain merge of the pair for this env "
            "(seed: %s, %d alignment(s)).",
            idx,
            exc.__class__.__name__,
            str(exc).split("\n", 1)[0][:200],
            seed_label,
            len(env.alignments),
        )
        return env.onto_1 + env.onto_2, DropReport(llm_failed=True), True
