#!/usr/bin/env python3
"""What a merge added to the knowledge in its inputs, and what it lost.

A relation is counted as new only if it holds between two concepts and does not
already follow from the input ontologies together with the merges.  Repeated input,
text, declarations and links to owl:Thing are not knowledge and are not counted.
Being new says nothing about being correct: --export writes the new relations out so
that they can be judged (see judge_new_relations.py and check_with_uberon.py).

The same code measures every tool.  It works on full URIs; the map from source
entities to merged ones comes from the tool's own record (entity_map.json or
code_provenance) and from equivalences stated in the output.

    uv run python tests/new_knowledge.py --onto1 a.owl --onto2 b.owl \\
        --alignment aml.rdf --merged out/merged_ontology.owl [--export new.csv] \\
        [--reference reference.rdf]
"""

import argparse
import csv
import json
import random
import re
from collections import defaultdict
from pathlib import Path

from pydantic import BaseModel
from rdflib import OWL, RDF, RDFS, SKOS, BNode, Graph, Literal, URIRef

from llm_onto_merger.alignment.alignment import parse_oaei_alignment
from llm_onto_merger.ontology import local_name

_ALIAS = URIRef("http://merged#alias")
_VOCABULARIES = tuple(map(str, (RDF, RDFS, OWL, SKOS)))
_EQUIVALENCE = (OWL.equivalentClass, OWL.equivalentProperty, OWL.sameAs, SKOS.exactMatch)
# Holders of synonym and definition texts in OBO files.
_ANNOTATION_NODE = re.compile(r"#(genid\d+|N[0-9a-f]{32})$")
_DESCRIBING = {
    RDFS.label, RDFS.comment, RDFS.seeAlso, RDFS.isDefinedBy, OWL.versionInfo, _ALIAS,
    *(SKOS[name] for name in ("prefLabel", "altLabel", "definition", "note", "example")),
}
_DESCRIBING_NAMES = re.compile(r"synonym|definition|comment|xref|meaning", re.I)


class Relation(BaseModel):
    """A relation to judge. Labels and definitions come from the inputs, never from the
    merged ontology: a judge must not rely on what the model wrote."""

    origin: str  # new | stated in the inputs | reversed | between siblings | random
    subject: str
    subject_sources: str  # source URIs it stands for, separated by spaces
    subject_label: str
    subject_definition: str
    predicate: str
    predicate_label: str
    object: str
    object_sources: str
    object_label: str
    object_definition: str
    kind: str  # is-a | relation
    scope: str  # cross | intra | with a new concept


class PairDecisions(BaseModel):
    """Which entities of the two inputs became one, compared with a reference alignment.

    Every joined pair counts, also one the tool was not given.  Recall is over the whole
    reference, so it also misses what the matcher did not find."""

    merged: int
    correct: int
    reference: int
    precision: float
    recall: float
    f_measure: float


class KnowledgeMeasures(BaseModel):
    pairs_given: int
    pairs_merged: int
    new_relations: int
    new_is_a: int
    new_other_relations: int
    new_cross_ontology: int
    new_concepts: int
    input_is_a: int
    # Input subsumptions that no longer hold, not even indirectly.
    lost_is_a: int
    statements_added: int
    statements_removed: int
    descriptions_added: int
    descriptions_removed: int
    disjointness_input: int
    disjointness_output: int
    # Distinct readable names per class: rdfs:label if present, else the local name.
    name_uniqueness: float
    pair_decisions: PairDecisions | None = None  # with a reference alignment


class _Groups:
    def __init__(self) -> None:
        self._parent: dict = {}

    def find(self, x):
        while x in self._parent:
            x = self._parent[x]
        return x

    def join(self, x, y) -> None:
        x, y = self.find(x), self.find(y)
        if x != y:
            self._parent[max(x, y)] = min(x, y)


def _named(graph: Graph):
    return (t for t in graph if isinstance(t[0], URIRef) and isinstance(t[2], URIRef))


def _is_vocabulary(uri: URIRef) -> bool:
    return str(uri).startswith(_VOCABULARIES)  # URIRef.startswith does not take a tuple


def _concepts(graph: Graph) -> set[URIRef]:
    found = set(graph.subjects(RDF.type, OWL.Class))
    for s, o in graph.subject_objects(RDFS.subClassOf):
        found |= {s, o}
    return {
        c for c in found
        if isinstance(c, URIRef) and not _is_vocabulary(c) and not _ANNOTATION_NODE.search(c)
        and local_name(c).lower() != "thing"
    }


def _describes(graph: Graph, predicate: URIRef) -> bool:
    return (
        predicate in _DESCRIBING
        or (predicate, RDF.type, OWL.AnnotationProperty) in graph
        or bool(_DESCRIBING_NAMES.search(local_name(predicate)))
    )


def _above(up: dict, node) -> set:
    seen, stack = set(), [node]
    while stack:
        for parent in up.get(stack.pop(), ()):
            if parent not in seen:
                seen.add(parent)
                stack.append(parent)
    return seen


def _parents(triples) -> dict:
    up = defaultdict(set)
    for s, p, o in triples:
        if p == RDFS.subClassOf and s != o:
            up[s].add(o)
    return up


def _name(graph: Graph, node: URIRef) -> str:
    label = min(graph.objects(node, RDFS.label), default=None)
    return str(label) if label is not None else local_name(node).replace("_", " ")


class Comparison:
    """The inputs and one merged ontology, with merged entities treated as one."""

    def __init__(
        self,
        onto_1: Graph,
        onto_2: Graph,
        merged: Graph,
        pairs: list[tuple[str, str]],
        entity_map: dict[str, str],
    ) -> None:
        """*pairs*: alignments the tool was given.  *entity_map*: source URI → URI in
        *merged*, for entities the tool merged."""
        self.source, self.merged = onto_1 + onto_2, merged
        self._all = self.source + merged
        self.pairs = {(URIRef(a), URIRef(b)) for a, b in pairs}

        merges = _Groups()
        for old, new in entity_map.items():
            merges.join(URIRef(old), URIRef(new))
        for predicate in _EQUIVALENCE:
            for s, o in merged.subject_objects(predicate):
                if {type(s), type(o)} == {URIRef} and (s, predicate, o) not in self.source:
                    merges.join(s, o)
        self.one = merges.find

        self._members = defaultdict(set)
        for node in set(self._all.subjects()):
            if isinstance(node, URIRef):
                self._members[self.one(node)].add(node)
        self._entities = [
            {s for s in onto.subjects(RDF.type) if isinstance(s, URIRef)} for onto in (onto_1, onto_2)
        ]
        self._sides = defaultdict(set)
        for side, onto in ((1, onto_1), (2, onto_2)):
            for concept in _concepts(onto):
                self._sides[self.one(concept)].add(side)
        self.concepts = {self.one(c) for c in _concepts(merged)}
        self.before, self.after = self._canonical(self.source), self._canonical(merged)
        self._up_before = _parents(self.before)

    def _canonical(self, graph: Graph) -> set:
        return {(self.one(s), self.one(p), self.one(o)) for s, p, o in _named(graph)}

    def _is_relation(self, s, p, o) -> bool:
        if s == o or s not in self.concepts or o not in self.concepts:
            return False
        return p == RDFS.subClassOf or not (_is_vocabulary(p) or _describes(self._all, p))

    def _in_source(self, node: URIRef) -> list[URIRef]:
        return [m for m in sorted(self._members[node]) if (m, None, None) in self.source]

    def _name(self, node: URIRef) -> str:
        known = self._in_source(node)
        if not known:
            return _name(self.merged, node)
        return " / ".join(dict.fromkeys(_name(self.source, m) for m in known))

    def _definition(self, node: URIRef) -> str:
        texts = []
        for p, o in sorted(x for m in self._in_source(node) for x in self.source.predicate_objects(m)):
            if p == RDFS.comment or "definition" in local_name(p).lower():
                labels = [o] if isinstance(o, Literal) else self.source.objects(o, RDFS.label)
                texts += map(str, labels)
        return " | ".join(dict.fromkeys(texts))

    def _describe(self, triple, origin: str) -> Relation:
        s, p, o = triple
        if not self._sides[s] or not self._sides[o]:
            scope = "with a new concept"
        else:
            scope = "cross" if self._sides[s] != self._sides[o] else "intra"
        is_a = p == RDFS.subClassOf
        return Relation(
            origin=origin, kind="is-a" if is_a else "relation", scope=scope,
            subject=s, subject_sources=" ".join(self._in_source(s)),
            subject_label=self._name(s), subject_definition=self._definition(s),
            predicate=p, predicate_label="is a" if is_a else self._name(p),
            object=o, object_sources=" ".join(self._in_source(o)),
            object_label=self._name(o), object_definition=self._definition(o),
        )

    def new_relations(self) -> list[Relation]:
        return [
            self._describe((s, p, o), "new") for s, p, o in sorted(self.after - self.before)
            if self._is_relation(s, p, o)
            and not (p == RDFS.subClassOf and o in _above(self._up_before, s))
        ]

    def controls(self, count: int) -> list[Relation]:
        """*count* is-a relations of each kind with a known answer: stated in the inputs
        (true), the same ones reversed, between two children of one class (both almost
        always false) and random pairs.  They show how far a judge can be trusted."""
        rng = random.Random(0)
        stated = [t for t in sorted(self.before)
                  if t[1] == RDFS.subClassOf and self._is_relation(*t)]
        children = defaultdict(list)
        for s, _, o in stated:
            children[o].append(s)
        groups = {o: c for o, c in children.items() if len(c) > 1}
        concepts = sorted({x for s, _, o in stated for x in (s, o)})

        def pick(rows: list) -> list:
            return rng.sample(rows, min(count, len(rows)))

        siblings = sorted({
            (a, RDFS.subClassOf, b) for _ in range(count) if groups
            for a, b in [rng.sample(groups[rng.choice(sorted(groups))], 2)]
        })
        random_pairs = [(a, RDFS.subClassOf, b) for a, b in
                        (rng.sample(concepts, 2) for _ in range(count))]
        kinds = {
            "stated in the inputs": pick(stated),
            "reversed": [(o, p, s) for s, p, o in pick(stated)],
            "between siblings": siblings,
            "random": random_pairs,
        }
        return [
            self._describe(t, origin) for origin, triples in kinds.items() for t in triples
            if origin == "stated in the inputs" or t[2] not in _above(self._up_before, t[0])
        ]

    def pair_decisions(self, reference: list[tuple[str, str]]) -> PairDecisions:
        first, second = self._entities
        merged = {
            frozenset((a, b)) for members in self._members.values()
            for a in members & first for b in members & second if a != b
        }
        wanted = {frozenset(map(URIRef, pair)) for pair in reference}
        correct = len(merged & wanted)
        return PairDecisions(
            merged=len(merged), correct=correct, reference=len(wanted),
            precision=round(correct / max(len(merged), 1), 4),
            recall=round(correct / max(len(wanted), 1), 4),
            f_measure=round(2 * correct / max(len(merged) + len(wanted), 1), 4),
        )

    def _split(self, graph: Graph) -> tuple[set, set]:
        """(statements, descriptions) without anonymous expressions."""
        statements, descriptions = set(), set()
        for s, p, o in graph:
            if not isinstance(s, BNode) and not isinstance(o, BNode):
                row = (self.one(s), self.one(p), self.one(o) if isinstance(o, URIRef) else o)
                (descriptions if _describes(self._all, p) else statements).add(row)
        return statements, descriptions

    def _disjoint(self, graph: Graph) -> int:
        return len({frozenset(map(self.one, pair)) for pair in graph.subject_objects(OWL.disjointWith)})

    def measures(self, reference: list[tuple[str, str]] | None = None) -> KnowledgeMeasures:
        relations = self.new_relations()
        up_after = _parents(self.after)
        is_a = {(s, o) for s, p, o in self.before
                if p == RDFS.subClassOf and s != o and o != OWL.Thing}
        (facts_in, texts_in) = self._split(self.source)
        (facts_out, texts_out) = self._split(self.merged)
        names = [_name(self.merged, c).lower() for c in _concepts(self.merged)]
        return KnowledgeMeasures(
            pairs_given=len(self.pairs),
            pairs_merged=sum(self.one(a) == self.one(b) for a, b in self.pairs),
            new_relations=len(relations),
            new_is_a=sum(r.kind == "is-a" for r in relations),
            new_other_relations=sum(r.kind == "relation" for r in relations),
            new_cross_ontology=sum(r.scope == "cross" for r in relations),
            new_concepts=sum(not self._sides[c] for c in self.concepts),
            input_is_a=len(is_a),
            lost_is_a=sum(o not in _above(up_after, s) for s, o in is_a),
            statements_added=len(facts_out - facts_in),
            statements_removed=len(facts_in - facts_out),
            descriptions_added=len(texts_out - texts_in),
            descriptions_removed=len(texts_in - texts_out),
            disjointness_input=self._disjoint(self.source),
            disjointness_output=self._disjoint(self.merged),
            name_uniqueness=round(len(set(names)) / len(names), 4) if names else 1.0,
            pair_decisions=self.pair_decisions(reference) if reference else None,
        )


def read_pairs(path: Path) -> list[tuple[str, str]]:
    return [(a.entity1, a.entity2) for a in parse_oaei_alignment(path)]


def read_entity_map(path: Path) -> dict[str, str]:
    """Source URI → merged URI from our entity_map.json or a baseline's *_stats.json."""
    content = json.loads(path.read_text(encoding="utf-8"))
    if "code_provenance" not in content:
        return content
    return {
        source: merged
        for merged, origin in content["code_provenance"].items()
        for key, source in origin.items() if key.endswith("_uri") and source
    }


def read_relations(path: Path) -> list[Relation]:
    with path.open(newline="", encoding="utf-8") as f:
        return [Relation(**row) for row in csv.DictReader(f)]


def write_relations(relations: list[Relation], path: Path) -> None:
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(Relation.model_fields))
        writer.writeheader()
        writer.writerows(r.model_dump() for r in relations)


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--onto1", required=True, type=Path)
    parser.add_argument("--onto2", required=True, type=Path)
    parser.add_argument("--alignment", required=True, type=Path, help="pairs given to the tool")
    parser.add_argument("--merged", required=True, type=Path)
    parser.add_argument(
        "--entity-map", type=Path,
        help="default: entity_map.json next to --merged, if it exists",
    )
    parser.add_argument(
        "--reference", type=Path,
        help="correct pairs, in the format of --alignment: adds precision, recall and F",
    )
    parser.add_argument("--export", type=Path, help="write the new relations to this CSV file")
    parser.add_argument(
        "--controls", type=int, default=0, metavar="N",
        help="also export N relations of each kind whose correctness is known",
    )
    args = parser.parse_args()

    entity_map = args.entity_map or args.merged.with_name("entity_map.json")
    comparison = Comparison(
        Graph().parse(args.onto1), Graph().parse(args.onto2), Graph().parse(args.merged),
        read_pairs(args.alignment),
        read_entity_map(entity_map) if args.entity_map or entity_map.exists() else {},
    )
    reference = read_pairs(args.reference) if args.reference else None
    print(comparison.measures(reference).model_dump_json(indent=2))
    if args.export:
        write_relations(comparison.new_relations() + comparison.controls(args.controls), args.export)


if __name__ == "__main__":
    main()
