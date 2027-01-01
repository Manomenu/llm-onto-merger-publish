#!/usr/bin/env python3
"""Check is-a relations between anatomy terms against Uberon, without an LLM.

Uberon is a cross-species anatomy ontology whose terms carry curated references to the
mouse (MA) and human (NCIT) terms of the OAEI Anatomy track.  Uberon not stating a
relation does not make it wrong, so the shares are only meaningful next to the
controls: relations the inputs state (what a correct one scores) and random pairs.

    curl -L -o uberon.obo http://purl.obolibrary.org/obo/uberon/releases/2026-11-05/uberon.obo
    uv run python tests/new_knowledge.py ... --export relations.csv --controls 500
    uv run python tests/check_with_uberon.py --relations relations.csv --uberon uberon.obo
"""

import argparse
import re
from collections import Counter, defaultdict
from pathlib import Path

from new_knowledge import Relation, read_relations

VERDICTS = (
    "confirmed",  # Uberon states it, directly or through other terms
    "same concept",  # both map to one Uberon term
    "part written as a kind",  # Uberon has part_of where the relation says is-a
    "reversed",  # Uberon states the opposite direction
    "not in Uberon",  # both terms known, no relation between them
)


class Uberon:
    def __init__(self, path: Path) -> None:
        self._terms: dict[str, set[str]] = defaultdict(set)  # MA:/NCIT: id → Uberon ids
        self._up: dict[str, set[str]] = defaultdict(set)
        self._up_or_part: dict[str, set[str]] = defaultdict(set)
        for stanza in path.read_text(encoding="utf-8").split("\n\n"):
            if not stanza.startswith("[Term]") or "\nis_obsolete: true" in stanza:
                continue
            term = re.search(r"^id: (\S+)", stanza, re.M).group(1)
            for xref in re.findall(r"^xref: ((?:MA|NCIT):\S+)", stanza, re.M):
                self._terms[xref].add(term)
            kinds = set(re.findall(r"^is_a: (\S+)", stanza, re.M))
            self._up[term] |= kinds
            self._up_or_part[term] |= kinds
            self._up_or_part[term] |= set(
                re.findall(r"^relationship: part_of (\S+)", stanza, re.M)
            )

    def terms(self, uris: str) -> set[str]:
        found = set()
        for uri in uris.split():
            if match := re.search(r"[#/](MA|NCI)_(\w+)$", uri):
                prefix = {"MA": "MA", "NCI": "NCIT"}[match.group(1)]
                found |= self._terms.get(f"{prefix}:{match.group(2)}", set())
        return found

    @staticmethod
    def _above(starts: set[str], step: dict[str, set[str]]) -> set[str]:
        seen, stack = set(), list(starts)
        while stack:
            for parent in step.get(stack.pop(), ()):
                if parent not in seen:
                    seen.add(parent)
                    stack.append(parent)
        return seen

    def check(self, relation: Relation) -> str | None:
        """One of VERDICTS, or None if a term has no counterpart in Uberon."""
        sub, sup = self.terms(relation.subject_sources), self.terms(relation.object_sources)
        if not sub or not sup:
            return None
        if self._above(sub, self._up) & sup:
            return "confirmed"
        if sub & sup:
            return "same concept"
        if self._above(sup, self._up) & sub:
            return "reversed"
        if self._above(sub, self._up_or_part) & sup:
            return "part written as a kind"
        return "not in Uberon"


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--relations", required=True, type=Path)
    parser.add_argument("--uberon", required=True, type=Path, help="uberon.obo")
    args = parser.parse_args()

    uberon = Uberon(args.uberon)
    counts: dict[str, Counter] = defaultdict(Counter)
    for relation in read_relations(args.relations):
        if relation.kind == "is-a":
            counts[relation.origin][uberon.check(relation)] += 1
    print("origin", "relations", "in Uberon's terms", *VERDICTS, sep=",")
    for origin, verdicts in counts.items():
        known = verdicts.total() - verdicts[None]
        shares = [f"{verdicts[v] / known:.1%}" if known else "" for v in VERDICTS]
        print(origin, verdicts.total(), known, *shares, sep=",")


if __name__ == "__main__":
    main()
