import hashlib
import os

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


_CALL_ATTEMPTS = 3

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
    answer: MergedOntology | None  # None: the call failed or its answer did not parse


class MergeEnvironmentsModule:
    def __init__(
        self, agent, model: str | None = None, saved_answers: list[SavedAnswer] | None = None
    ) -> None:
        """With *saved_answers* no LLM is called: each request takes its stored answer."""
        self._agent = agent
        self._saved = (
            None if saved_answers is None else {a.request_sha256: a for a in saved_answers}
        )
        self.answers: list[SavedAnswer] = []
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
        if self._saved is not None:
            merged, failure = self._saved[sha].answer, ValueError("failed in the saved run")
        else:
            merged, failure = await self._ask(request, idx)
        self.answers.append(SavedAnswer(request_sha256=sha, answer=merged))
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

        A failed call (no connection, a cut response) says nothing about the model and
        is repeated.  An answer that breaks the schema despite structured output is the
        model's failure and is not.
        """
        for attempt in range(1, _CALL_ATTEMPTS + 1):
            try:
                response = await self._agent.run(
                    request,
                    options={"response_format": _MERGED_ONTOLOGY_SCHEMA},
                )
                break
            except Exception as exc:
                failure = exc
                log.warning("env %d: call %d/%d failed: %s", idx, attempt, _CALL_ATTEMPTS, exc)
        else:
            return None, failure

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
