"""Combine the merged environments and the untouched rest into one ontology."""

import re
from collections import defaultdict
from collections.abc import Callable

from pydantic import BaseModel, ConfigDict
from rdflib import OWL, RDF, RDFS, BNode, Graph, Literal, URIRef

from .clean_merge import CleaningReport, clean_new_triples, drop_unused_restrictions, is_vocabulary, squash
from .extract_environments.merge_environment import MERGED_NS, MergeEnvironment
from .logger import get_logger
from .ontology import ALIAS_PREDICATE, decode_alias, encode, local_name

log = get_logger(__name__)

_ALIAS = URIRef(ALIAS_PREDICATE)
# A name the LLM made up belongs to its environment: two environments may use one
# name for different things.  Source entities have no environment (None).
_Name = tuple[int | None, URIRef]


class PairOutcome(BaseModel):
    entity1: str
    entity2: str
    accepted_by_llm: bool
    merged: bool


class Integration(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    ontology: Graph
    # Published URI of every source entity that was merged → its URI in the result.
    entity_map: dict[str, str]
    pairs: list[PairOutcome]
    # Described entities the LLM left out of its answer, kept with their source description.
    restored: list[str]
    cleaning: CleaningReport


class _Names:
    """Groups of names for one thing, and the name each group gets."""

    def __init__(self, sides: dict[URIRef, set[int]]) -> None:
        """*sides*: source entity → the input ontologies (1, 2) that describe it."""
        self._sides = {(None, uri): set(of) for uri, of in sides.items()}
        self._parent: dict[_Name, _Name] = {}
        self._preferred: list[_Name] = []

    def find(self, name: _Name) -> _Name:
        while name in self._parent:
            name = self._parent[name]
        return name

    def join(self, new: _Name, old: _Name, is_given_pair: bool = False) -> bool:
        """Make two names one.  Refused (False) when that would put two entities of one
        input ontology together, unless a given pair says so: its authors keep them apart."""
        a, b = self.find(new), self.find(old)
        if a == b:
            return True
        sides_a, sides_b = self._sides.get(a, set()), self._sides.get(b, set())
        if sides_a & sides_b and not is_given_pair:
            return False
        self._parent[b] = a
        self._sides[a] = sides_a | sides_b
        return True

    def prefer(self, name: _Name) -> None:
        self._preferred.append(name)

    def final(self, taken: set[URIRef]) -> dict[_Name, URIRef]:
        """Name → its group's URI: the first preferred one, unless another group has it.
        A source entity that was only renamed keeps its URI."""
        names = {*self._parent, *self._parent.values()}
        members: dict[_Name, list[URIRef]] = defaultdict(list)
        for name in names:
            if name[0] is None:
                members[self.find(name)].append(name[1])
        chosen = {root: uris[0] for root, uris in members.items() if len(uris) == 1}
        used = set(taken)
        for name in self._preferred:
            root = self.find(name)
            if root in chosen:
                continue
            env, uri = name
            if env is not None:
                uri = base = _merged_uri(uri)
                number = 2
                while uri in used:
                    uri = URIRef(f"{base}_{number}")
                    number += 1
            used.add(uri)
            chosen[root] = uri
        return {name: chosen[self.find(name)] for name in names}


def _merged_uri(uri: URIRef) -> URIRef:
    """*uri* moved to the merged# namespace, with characters a URI cannot hold replaced."""
    return URIRef(MERGED_NS + re.sub(r'[\s<>"{}|\\^`]+', "_", local_name(str(uri))))


def _joined_names(replaces: dict[URIRef, set[URIRef]], seeds: set[URIRef]) -> set[URIRef]:
    """Names the answer makes one thing with both *seeds*, also through a third name."""
    group = {min(seeds)}
    while True:
        more = {x for n, olds in replaces.items() if group & (names := olds | {n}) for x in names}
        if more <= group:
            return group if seeds <= group else set()
        group |= more


def _use_existing_names(
    env: MergeEnvironment, answer: Graph, by_name: dict[str, set[URIRef]], known: set[URIRef]
) -> Graph:
    """Replace an invented entity by the source entity of the same name, preferably one
    this environment describes.  LLMs often write an existing entity with the namespace
    code of new ones; keeping both would add a duplicate."""
    named = {s for s, _, _ in answer.triples((None, _ALIAS, None))}
    existing: dict = {}
    for node in {x for s, _, o in answer for x in (s, o) if isinstance(x, URIRef)} - named - known:
        same = by_name.get(squash(node), set())
        if same and not is_vocabulary(node):
            existing[node] = min(same & env.described or same)
    result = Graph()
    for s, p, o in answer:
        result.add((existing.get(s, s), p, existing.get(o, o)))
    return result


def _undo_merge(
    statements: Graph, source: Graph, name: URIRef, old: URIRef, others: set[URIRef]
) -> None:
    """Give the source triples of *old* back to it, where an answer moved them to *name*.
    *others*: entities that *name* does stand for."""
    for s, p, o in list(statements):
        if s == name and (old, p, o) in source and not any((x, p, o) in source for x in others):
            statements.remove((s, p, o))
        elif o == name and (s, p, old) in source and not any((s, p, x) in source for x in others):
            statements.remove((s, p, o))
            statements.add((s, p, old))
    source.cbd(old, target_graph=statements)


def _read_answer(
    env: MergeEnvironment,
    answer: Graph,
    accepted: bool,
    code_to_ns: dict[str, str],
    source: Graph,
    join: Callable[[URIRef, URIRef], bool],
) -> tuple[Graph, dict[URIRef, set[URIRef]], set[URIRef]]:
    """Split an answer into statements, {name: source entities it replaces}, and the
    described entities whose source description must be used because the answer has none.
    Merges that *join* refuses are undone.
    """
    statements = Graph()
    replaces: dict[URIRef, set[URIRef]] = defaultdict(set)
    for s, p, o in answer:
        if p != _ALIAS:
            statements.add((s, p, o))
        elif (old := o if isinstance(o, URIRef) else decode_alias(str(o), code_to_ns)) and old != s:
            replaces[s].add(old)

    seeds = {URIRef(uri) for al in env.alignments for uri in (al.entity1, al.entity2)}
    # If the pair was rejected, an answer that still merges it is not followed there.
    joined = set() if accepted else _joined_names(replaces, seeds)
    for name in joined:
        replaces.pop(name, None)
    for triple in [t for t in statements if joined & {t[0], t[2]}]:
        statements.remove(triple)
    for name in sorted(replaces):
        own = replaces[name] & (env.described | seeds)
        for old in sorted(own, key=lambda uri: (uri not in seeds, uri)):
            if (old, None, None) in source and not join(name, old):
                replaces[name].remove(old)
                others = replaces[name] | {name}
                if accepted and seeds & replaces[name]:
                    others |= seeds
                _undo_merge(statements, source, name, old, others)
    gone = set().union(*replaces.values()) if replaces else set()
    missing = {n for n in env.described if n not in gone and (n, None, None) not in statements}
    if joined:
        for triple in (*env.onto_1, *env.onto_2):
            if triple[2] in seeds:
                statements.add(triple)
    return statements, replaces, missing


def integrate_environments(
    environments: list[MergeEnvironment],
    answers: list[Graph],
    accepted: list[bool],
    leftover_1: Graph,
    leftover_2: Graph,
    code_to_ns: dict[str, str],
    raw: Graph,
    renames: dict[str, str],
) -> Integration:
    """Build the merged ontology from the LLM answers and the parts no environment had.

    Each environment decides about the entities it describes: their names, merges and
    descriptions.  About other entities it may only add relations.  *raw* is the union
    of the inputs as published and *renames* maps its URIs to the label-based names the
    LLM saw; the result uses the published URIs and labels again.
    """
    source = Graph()
    for side in (environments[0].side_1, environments[0].side_2) if environments else ():
        source += side.full
    source += leftover_1
    source += leftover_2
    known = {x for triple in source for x in triple if isinstance(x, URIRef)}
    described_by = {node: i for i, env in enumerate(environments) for node in env.described}

    entities_by_name: dict[str, set[URIRef]] = defaultdict(set)
    for node in known - set(source.predicates()):
        if not is_vocabulary(node):
            entities_by_name[squash(node)].add(node)

    annotations = {
        p for p in source.subjects(RDF.type, OWL.AnnotationProperty)
        if isinstance(p, URIRef) and not is_vocabulary(p)
    }

    sides: dict[URIRef, set[int]] = defaultdict(set)
    if environments:  # they all hold the same two ontologies
        for number, side in enumerate((environments[0].side_1, environments[0].side_2), 1):
            for s in side.full.subjects():
                sides[s].add(number)
    names = _Names(sides)

    def key(env_idx: int, uri: URIRef) -> _Name:
        return (None, uri) if uri in known else (env_idx, uri)

    for env, is_accepted in zip(environments, accepted):
        for al in env.alignments if is_accepted else ():
            names.join((None, URIRef(al.entity1)), (None, URIRef(al.entity2)), is_given_pair=True)

    read = []
    restored: list[str] = []
    for i, (env, answer) in enumerate(zip(environments, answers)):
        answer = _use_existing_names(env, answer, entities_by_name, known)
        statements, replaces, missing = _read_answer(
            env, answer, accepted[i], code_to_ns, source,
            join=lambda name, old, i=i: names.join(key(i, name), (None, old)),
        )
        for node in missing:
            for side in (env.side_1, env.side_2):
                side.interior.cbd(node, target_graph=statements)
        restored += sorted(str(n) for n in missing)
        for triple in (*env.onto_1, *env.onto_2):
            # The LLM may add annotations, never lose the published ones.
            if triple[0] in env.described and (isinstance(triple[2], Literal) or triple[1] in annotations):
                statements.add(triple)
        read.append(statements)

        seeds = {URIRef(uri) for al in env.alignments for uri in (al.entity1, al.entity2)}
        for name in sorted(replaces):
            olds = sorted(replaces[name] & known)
            own = [old for old in olds if old in env.described or old in seeds]
            if own:
                names.prefer(key(i, name))
            if olds and not own and name not in known:
                # Only a new name for an entity described elsewhere: that one keeps its name.
                names.join((None, olds[0]), (i, name))
                names.prefer((None, olds[0]))
            # A merge with an entity described elsewhere is not this environment's to make,
            # so relations moved from that entity to *name* are kept on both.
            for old in set(olds) - set(own):
                for s, p, _ in source.triples((None, None, old)):
                    if s in env.described and (s, p, name) in statements:
                        statements.add((s, p, old))
        if accepted[i]:
            for al in env.alignments:
                names.prefer((None, URIRef(al.entity1)))

    final = names.final(known)
    properties = {p for p in known if (None, p, None) in source or any(
        (p, RDF.type, t) in source for t in (OWL.ObjectProperty, OWL.DatatypeProperty)
    )}
    by_name: dict[str, set[URIRef]] = defaultdict(set)
    for p in properties:
        by_name[squash(p)].add(final.get((None, p), p))

    def rename(env_idx: int | None, node, is_predicate: bool = False):
        if not isinstance(node, URIRef):
            return node
        if (None, node) in final:
            return final[None, node]
        if node in known or is_vocabulary(node):
            return node
        if (env_idx, node) in final:
            return final[env_idx, node]
        same = by_name.get(squash(node), set()) if is_predicate else set()
        return next(iter(same)) if len(same) == 1 else _merged_uri(node)

    def renamed(env_idx: int | None, triple):
        s, p, o = triple
        return rename(env_idx, s), rename(env_idx, p, True), rename(env_idx, o, p == OWL.onProperty)

    source_renamed = Graph()
    for triple in source:
        source_renamed.add(renamed(None, triple))

    for s, label in raw.subject_objects(RDFS.label):  # not shown to the LLM
        if (s_name := URIRef(renames.get(str(s), str(s)))) in known:
            source_renamed.add((rename(None, s_name), RDFS.label, label))

    result = Graph()
    for triple in (*leftover_1, *leftover_2):
        result.add(renamed(None, triple))
    new: dict = {}  # ordered set
    for i, statements in enumerate(read):
        env = environments[i]
        for triple in sorted(statements, key=lambda t: (isinstance(t[2], BNode), *map(str, t))):
            s, p, o = triple
            others = described_by.get(s, i) != i
            about_other = s in known and s not in env.described
            if about_other and triple in source:
                continue  # a copy of the context; whoever describes s decides about it
            if others and (p in (RDFS.comment, RDFS.label, RDF.type) or isinstance(o, Literal)):
                continue
            triple = renamed(i, triple)
            if triple in source_renamed:
                result.add(triple)
            else:
                new[triple] = None

    # Of two new relations that contradict each other the first one stays.  The answer about
    # a rejected pair is about that pair, so what it says between the two goes first.
    apart = {
        frozenset(rename(None, URIRef(uri)) for uri in (al.entity1, al.entity2))
        for env, is_accepted in zip(environments, accepted) if not is_accepted
        for al in env.alignments
    }
    ordered = sorted(new, key=lambda t: frozenset((t[0], t[2])) not in apart)
    kept, report = clean_new_triples(source_renamed, ordered)
    for triple in kept:
        result.add(triple)
    used = {t[1] for t in kept} | {o for _, p, o in kept if p == OWL.onProperty}
    for p in {p for p in used - known if not is_vocabulary(p)}:
        if not any(result.objects(p, RDF.type)):
            text = all(isinstance(o, Literal) for o in result.objects(None, p))
            result.add((p, RDF.type, OWL.AnnotationProperty if text else OWL.ObjectProperty))
    for s, p, o in list(result):
        if s == o and p in (RDFS.subClassOf, OWL.disjointWith, OWL.equivalentClass):
            report.drop("says a thing about itself", (s, p, o))
            result.remove((s, p, o))

    drop_unused_restrictions(result)

    pairs = [
        PairOutcome(
            entity1=al.entity1, entity2=al.entity2, accepted_by_llm=accepted[i],
            merged=rename(None, URIRef(al.entity1)) == rename(None, URIRef(al.entity2)),
        )
        for i, env in enumerate(environments) for al in env.alignments
    ]
    log.info("New triples: %d kept, dropped: %s", len(kept), report.counts())
    ontology, entity_map = _with_published_names(result, final, raw, renames, environments)
    return Integration(ontology=ontology, entity_map=entity_map, pairs=pairs, restored=restored, cleaning=report)


def _with_published_names(
    result: Graph,
    final: dict[_Name, URIRef],
    raw: Graph,
    renames: dict[str, str],
    environments: list[MergeEnvironment],
) -> tuple[Graph, dict[str, str]]:
    """Undo the label-based renaming of source entities and restore their labels, and
    record every merged source entity as an alias of its new name."""
    published = {URIRef(new): URIRef(old) for old, new in renames.items()}

    def name(node):
        return published.get(node, node) if isinstance(node, URIRef) else node

    ontology = Graph()
    for s, p, o in result:
        ontology.add((name(s), name(p), name(o)))
    groups: dict[URIRef, list[URIRef]] = defaultdict(list)
    for (env_idx, node), uri in final.items():
        if env_idx is None:
            groups[name(uri)].append(name(node))
    new_name = {member: uri for uri, members in groups.items() for member in members}
    for s, label in raw.subject_objects(RDFS.label):
        if isinstance(s, URIRef):
            ontology.add((new_name.get(s, s), RDFS.label, label))
    for uri, members in groups.items():
        if members != [uri]:
            for member in members:
                coded = encode(str(member), environments[0].ns_to_code).replace("::", ";;", 1)
                ontology.add((uri, _ALIAS, Literal(coded)))
    merged = {str(m): str(uri) for m, uri in sorted(new_name.items()) if groups[uri] != [uri]}
    return ontology, merged
