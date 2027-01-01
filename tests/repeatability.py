#!/usr/bin/env python3
"""How often the same new relation comes back when a merge is repeated.

A new relation counts as present in a run if it holds there, also indirectly, between
the same source entities.  For the given pairs it shows in how many runs each was
merged.  With --verdicts it also shows whether relations that come back are correct more
often than those found once.

    uv run python tests/repeatability.py --onto1 a.owl --onto2 b.owl --alignment aml.rdf \\
        --runs turn1 turn2 turn3 turn4 turn5 [--export distinct.csv]
    uv run python tests/judge_new_relations.py --relations distinct.csv ... --output judged.csv
    uv run python tests/repeatability.py ... --verdicts judged.csv

Each run is a directory with merged_ontology.owl and entity_map.json.  A run with
environments that have no usable LLM answer (in its answers.jsonl) is refused.  Relations
of invented concepts are only counted: their names differ from run to run.
"""

import argparse
import csv
import json
from collections import Counter, defaultdict
from itertools import product
from pathlib import Path

from new_knowledge import (
    Comparison, Relation, _above, _Groups, _parents, read_entity_map, read_pairs,
    write_relations,
)
from pydantic import BaseModel
from rdflib import RDFS, Graph, URIRef



class Repeatability(BaseModel):
    runs: int
    distinct_relations: int
    # Number of runs → relations present in exactly that many.
    present_in: dict[int, int]
    share_in_most_runs: float  # in more than half of the runs
    # Relations of invented concepts in each run, not matched between runs.
    with_invented_concepts: list[int]
    # Number of runs → given pairs merged in exactly that many.
    pairs_merged_in: dict[int, int]
    # Number of runs → verdict → relations.  Empty without --verdicts.
    verdicts: dict[int, dict[str, int]]


class _Run:
    def __init__(self, comparison: Comparison) -> None:
        found = comparison.new_relations()
        self.relations = [r for r in found if r.subject_sources and r.object_sources]
        self.with_invented_concepts = len(found) - len(self.relations)
        self._one, self._after = comparison.one, comparison.after
        self._up = _parents(comparison.after)

    def holds(self, relation: Relation) -> bool:
        """Is it true here for one of the source entities at each end?"""
        ends = [
            {self._one(URIRef(uri)) for uri in sources.split()}
            for sources in (relation.subject_sources, relation.object_sources)
        ]
        predicate = self._one(URIRef(relation.predicate))
        return any(
            o in _above(self._up, s) if predicate == RDFS.subClassOf else (s, predicate, o) in self._after
            for s in ends[0] for o in ends[1] if s != o
        )


def _source_triples(relation: Relation) -> set[tuple[str, str, str]]:
    return set(product(
        relation.subject_sources.split(), [str(relation.predicate)],
        relation.object_sources.split(),
    ))


def _distinct(relations: list[Relation]) -> list[list[Relation]]:
    """Relations about the same source entities, found in any run, put together.

    Grouped over all runs at once: a pair merged in only some of them joins the
    relations of its two entities, whatever the order of the runs."""
    groups, first = _Groups(), {}
    for i, relation in enumerate(relations):
        for triple in _source_triples(relation):
            groups.join(first.setdefault(triple, i), i)
    members = defaultdict(list)
    for i, relation in enumerate(relations):
        members[groups.find(i)].append(relation)
    return list(members.values())


def _widest(group: list[Relation]) -> Relation:
    return min(group, key=lambda r: (-len(_source_triples(r)), r.model_dump_json()))


def failed_calls(run: Path) -> int:
    """Environments of a run without a usable answer from the LLM."""
    answers = run / "answers.jsonl"
    if not answers.exists():
        return 0
    # not splitlines(): an answer may contain characters that it takes for a new line
    lines = answers.read_text(encoding="utf-8").split("\n")
    return sum(not json.loads(line)["answer"] for line in lines if line)


def summarise(
    comparisons: list[Comparison], judged: list[dict]
) -> tuple[Repeatability, list[Relation]]:
    """The summary and every distinct new relation."""
    runs = [_Run(c) for c in comparisons]
    groups = _distinct([r for run in runs for r in run.relations])
    counted = [(group, sum(any(map(run.holds, group)) for run in runs)) for group in groups]
    verdicts: dict[int, Counter] = {}
    known = {t: row["verdict"] for row in judged for t in _source_triples(Relation(**row))}
    for group, count in counted if judged else ():
        triples = sorted(t for r in group for t in _source_triples(r))
        verdict = next((known[t] for t in triples if t in known), "no answer")
        verdicts.setdefault(count, Counter())[verdict] += 1
    present = Counter(count for _, count in counted)
    merged = Counter(
        sum(c.one(a) == c.one(b) for c in comparisons) for a, b in comparisons[0].pairs
    )
    summary = Repeatability(
        runs=len(runs),
        distinct_relations=len(counted),
        present_in={n: present[n] for n in range(1, len(runs) + 1)},
        share_in_most_runs=round(
            sum(c for n, c in present.items() if 2 * n > len(runs)) / max(len(counted), 1), 3
        ),
        with_invented_concepts=[run.with_invented_concepts for run in runs],
        pairs_merged_in={n: merged[n] for n in range(len(runs) + 1)},
        verdicts=dict(sorted(verdicts.items())),
    )
    return summary, sorted(map(_widest, groups), key=lambda r: (r.subject, r.predicate, r.object))


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--onto1", required=True, type=Path)
    parser.add_argument("--onto2", required=True, type=Path)
    parser.add_argument("--alignment", required=True, type=Path, help="pairs given to the tool")
    parser.add_argument("--runs", required=True, type=Path, nargs="+")
    parser.add_argument("--export", type=Path, help="write every distinct relation to this CSV file")
    parser.add_argument("--verdicts", type=Path, help="those relations judged by judge_new_relations.py")
    parser.add_argument("--allow-failed-calls", action="store_true",
                        help="count runs in which some LLM calls got no answer")
    args = parser.parse_args()
    failed = {str(run): n for run in args.runs if (n := failed_calls(run))}
    if failed and not args.allow_failed_calls:
        parser.error(f"calls without an answer look like relations that did not come back: {failed}")

    onto_1, onto_2 = Graph().parse(args.onto1), Graph().parse(args.onto2)
    pairs = read_pairs(args.alignment)
    judged = []
    if args.verdicts:
        with args.verdicts.open(newline="", encoding="utf-8") as f:
            judged = list(csv.DictReader(f))
    summary, relations = summarise([
        Comparison(
            onto_1, onto_2, Graph().parse(run / "merged_ontology.owl"), pairs,
            read_entity_map(run / "entity_map.json"),
        )
        for run in args.runs
    ], judged)
    print(summary.model_dump_json(indent=2))
    if args.export:
        write_relations(relations, args.export)


if __name__ == "__main__":
    main()
