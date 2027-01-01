"""Decide which triples the LLM added are kept.

More relations are not better: a triple that says nothing new or nothing about the
domain is dropped here, with the reason recorded.  Triples of the source ontologies
are never dropped.
"""

import re
from collections import Counter, defaultdict

from pydantic import BaseModel
from rdflib import OWL, RDF, RDFS, SKOS, XSD, BNode, Graph, Literal, URIRef

from .ontology import local_name

_PROPERTY_TYPES = (OWL.ObjectProperty, OWL.DatatypeProperty, OWL.AnnotationProperty, RDF.Property)
# Predicates whose object must be an entity, never text.
_AXIOMS = frozenset({
    RDF.type, RDFS.subClassOf, RDFS.subPropertyOf, RDFS.domain, RDFS.range, OWL.disjointWith,
    OWL.equivalentClass, OWL.equivalentProperty, OWL.inverseOf, OWL.sameAs,
})
# The inside of an OWL class expression.  It belongs to an anonymous node, not to an entity.
_EXPRESSION_PARTS = frozenset({
    OWL.onProperty, OWL.onClass, OWL.someValuesFrom, OWL.allValuesFrom, OWL.hasValue, OWL.hasSelf,
    OWL.cardinality, OWL.minCardinality, OWL.maxCardinality,
    OWL.qualifiedCardinality, OWL.minQualifiedCardinality, OWL.maxQualifiedCardinality,
})
_TAUTOLOGIES_ON_SELF = _AXIOMS - {RDF.type, OWL.inverseOf}
# One LLM-written text of these per entity is enough.
_ONE_TEXT = (RDFS.comment, RDFS.label)
# Section headers of our own prompt that a model may take for entities.
_PROMPT_SECTION = re.compile(
    r"(.*_)?border(_?[12]|_?(entity|entities|node|triple|triples))?|ontology_[12]"
    r"|merged_ontology|alignments?", re.I,
)
Triple = tuple


class DroppedTriple(BaseModel):
    reason: str
    triple: tuple[str, str, str]


class CleaningReport(BaseModel):
    dropped: list[DroppedTriple] = []
    # Classes that the sources and accepted merges alone put under two disjoint classes.
    contradictions_left: list[str] = []

    def drop(self, reason: str, triple: Triple) -> None:
        self.dropped.append(DroppedTriple(reason=reason, triple=tuple(map(str, triple))))

    def counts(self) -> dict[str, int]:
        return dict(sorted(Counter(d.reason for d in self.dropped).items()))


def squash(name: str) -> str:
    """Local name of a URI without case, spaces, "_" and "-" (C, C++ and .c stay apart)."""
    return re.sub(r"[\s_-]+", "", local_name(str(name)).lower())


def is_vocabulary(uri: URIRef) -> bool:
    """True for a term that RDF, RDFS, OWL, SKOS or XSD really defines."""
    return any(uri in namespace for namespace in (RDF, RDFS, OWL, SKOS, XSD))


def _is_fake_thing(uri: URIRef) -> bool:
    """An invented parent of everything, which only repeats what owl:Thing means."""
    return uri != OWL.Thing and squash(uri) in ("thing", "owlthing", "top", "root", "entity")


class _Hierarchy:
    """Named-class subsumptions that can grow, with reachability."""

    def __init__(self, edges) -> None:
        self.up: dict[URIRef, set[URIRef]] = defaultdict(set)
        self.down: dict[URIRef, set[URIRef]] = defaultdict(set)
        for sub, sup in edges:
            self.add(sub, sup)

    def add(self, sub, sup) -> None:
        self.up[sub].add(sup)
        self.down[sup].add(sub)

    def remove(self, sub, sup) -> None:
        self.up[sub].discard(sup)
        self.down[sup].discard(sub)

    @staticmethod
    def _closure(start, step) -> set[URIRef]:
        seen, stack = {start}, [start]
        while stack:
            for node in step.get(stack.pop(), ()):
                if node not in seen:
                    seen.add(node)
                    stack.append(node)
        return seen

    def above(self, node) -> set[URIRef]:
        """*node* and everything it is a subclass of."""
        return self._closure(node, self.up)

    def below(self, node) -> set[URIRef]:
        """*node* and all its subclasses."""
        return self._closure(node, self.down)


def _part_whole(source: Graph) -> _Hierarchy:
    """part → whole pairs that the sources state, as triples or as restrictions."""
    def is_part_of(prop) -> bool:
        return re.sub(r"[^a-z]", "", local_name(str(prop)).lower()) in ("partof", "ispartof")

    pairs = [(s, o) for s, p, o in source if isinstance(o, URIRef) and is_part_of(p)]
    for sub, node in source.subject_objects(RDFS.subClassOf):
        if isinstance(node, BNode) and is_part_of(source.value(node, OWL.onProperty)):
            pairs += [(sub, whole) for whole in source.objects(node, OWL.someValuesFrom)]
    return _Hierarchy((a, b) for a, b in pairs if isinstance(a, URIRef) and isinstance(b, URIRef))


def _named_edges(graph: Graph) -> list[tuple[URIRef, URIRef]]:
    return [
        (s, o) for s, o in graph.subject_objects(RDFS.subClassOf)
        if isinstance(s, URIRef) and isinstance(o, URIRef) and s != o and o != OWL.Thing
    ]


def _meaningless(triple: Triple, source: Graph, known: set, declared: set, classes: set) -> str | None:
    """Why a new triple is not a statement about the domain, or None if it is one."""
    s, p, o = triple
    if s == o and p in _TAUTOLOGIES_ON_SELF:
        return "says a thing about itself"
    if p in _EXPRESSION_PARTS or (p == RDF.type and o == OWL.Restriction):
        return "part of an expression put on an entity"
    if p in _AXIOMS and isinstance(o, Literal):
        return "text in place of an entity"
    if any(isinstance(x, URIRef) and _PROMPT_SECTION.fullmatch(local_name(str(x))) and x not in known
           for x in triple):
        return "prompt section taken for an entity"
    if p == RDFS.subClassOf and squash(s) == squash(o):
        return "kind of a thing with the same name"
    # rdf:type owl:Class and the like: the object is vocabulary, the statement a declaration.
    if any(x == OWL.Thing or (isinstance(x, URIRef) and _is_fake_thing(x) and x not in known)
           for x in (s, o)):
        return "relation to owl:Thing"
    if p in classes or (is_vocabulary(p) and local_name(str(p))[:1].isupper()):  # owl:Class
        return "class used as a relation"
    if any(isinstance(x, URIRef) and x not in known and x not in declared and not is_vocabulary(x)
           for x in (s, o)):
        return "entity that nothing describes"
    return None


def drop_unused_restrictions(graph: Graph) -> None:
    """Remove anonymous restrictions that no entity refers to: on their own they say nothing."""
    unused = [n for n in graph.subjects(RDF.type, OWL.Restriction) if isinstance(n, BNode)]
    while unused:
        node = unused.pop()
        if (None, None, node) in graph or not set(graph.predicates(node)) <= _EXPRESSION_PARTS | {RDF.type}:
            continue
        inside = [o for o in graph.objects(node) if isinstance(o, BNode)]
        graph.remove((node, None, None))
        unused += inside


def clean_new_triples(source: Graph, new: list[Triple]) -> tuple[list[Triple], CleaningReport]:
    """Split *new* triples into kept ones and dropped ones (recorded in the report).

    *source* holds the triples that come from the input ontologies, already under the
    names used in the result.  The order of *new* decides which of two equally good
    triples stays, so it must be the same in every run.
    """
    report = CleaningReport()
    bodies: dict[BNode, dict] = defaultdict(dict)  # new restrictions, see entities_to_graph
    for s, p, o in new:
        if isinstance(s, BNode):
            bodies[s][p] = o
    new = [triple for triple in new if not isinstance(triple[0], BNode)]
    relations = {  # (class, property, filler) of restrictions already there
        (s, source.value(node, OWL.onProperty), filler)
        for s, node in source.subject_objects(RDFS.subClassOf) if isinstance(node, BNode)
        for filler in source.objects(node, OWL.someValuesFrom)
    }
    known = {x for triple in source for x in triple if isinstance(x, URIRef)}
    declared = {s for s, p, _ in new if p in (RDF.type, RDFS.subClassOf, RDFS.subPropertyOf)}
    properties = set(source.predicates()) | {
        s for t in _PROPERTY_TYPES for s in source.subjects(RDF.type, t)
    }
    classes = (set(source.subjects(RDF.type, OWL.Class)) | set(source.subjects(RDFS.subClassOf))) - properties

    kept: list[Triple] = []
    subclass: list[Triple] = []
    disjoint: list[Triple] = []
    annotated = {(s, p) for s, p, o in source if isinstance(o, Literal) or p in _ONE_TEXT}
    for triple in new:
        s, p, o = triple
        if o in bodies:
            relation = s, bodies[o][OWL.onProperty], bodies[o][OWL.someValuesFrom]
            if p != RDFS.subClassOf:
                reason = "new restriction not used as a superclass"
            elif relation in relations:
                reason = "follows from other relations"
            elif s == relation[2]:
                reason = "says a thing about itself"
            else:
                reason = _meaningless(relation, source, known, declared, classes)
            if reason:
                report.drop(reason, relation)
            else:
                relations.add(relation)
                kept += [triple, *((o, *row) for row in bodies[o].items())]
        elif reason := _meaningless(triple, source, known, declared, classes):
            report.drop(reason, triple)
        elif (isinstance(o, Literal) or p in _ONE_TEXT) and (s, p) in annotated:
            report.drop("entity already has this annotation", triple)
        elif p in _ONE_TEXT:
            annotated.add((s, p))
            kept.append(triple)
        elif p == RDFS.subClassOf and isinstance(o, URIRef):
            subclass.append(triple)
        elif p == OWL.disjointWith and isinstance(o, URIRef):
            disjoint.append(triple)
        else:
            kept.append(triple)

    hierarchy = _Hierarchy(_named_edges(source))
    parts = _part_whole(source)
    apart: dict[URIRef, set[URIRef]] = defaultdict(set)
    for a, b in source.subject_objects(OWL.disjointWith):
        apart[a].add(b)
        apart[b].add(a)

    def contradicts(sub: set, sup: set) -> bool:
        """Do these two sets of superclasses hold two disjoint classes?"""
        return any(apart[x] & sub for x in sup if x in apart)

    report.contradictions_left = sorted(
        str(c) for c in list(hierarchy.up) if contradicts(above := hierarchy.above(c), above)
    )

    accepted = []
    for triple in subclass:
        sub, _, sup = triple
        above_sup = hierarchy.above(sup)
        if sup in parts.above(sub) or sub in parts.above(sup):
            report.drop("part written as a kind", triple)
        elif sub in above_sup:
            report.drop("closes a cycle", triple)
        elif sup in hierarchy.above(sub):
            report.drop("follows from other relations", triple)
        elif any(contradicts(hierarchy.above(c), above_sup) for c in hierarchy.below(sub)):
            report.drop("contradicts disjoint classes", triple)
        else:
            hierarchy.add(sub, sup)
            accepted.append(triple)
    for triple in accepted:  # a later edge may have made an earlier one redundant
        sub, _, sup = triple
        hierarchy.remove(sub, sup)
        if sup in hierarchy.above(sub):
            report.drop("follows from other relations", triple)
        else:
            hierarchy.add(sub, sup)
            kept.append(triple)

    for triple in disjoint:
        a, _, b = triple
        above_b = hierarchy.above(b)
        if contradicts(hierarchy.above(a), above_b):
            report.drop("follows from other relations", triple)
        elif hierarchy.below(a) & hierarchy.below(b):
            report.drop("contradicts disjoint classes", triple)
        else:
            apart[a].add(b)
            apart[b].add(a)
            kept.append(triple)
    return kept, report
