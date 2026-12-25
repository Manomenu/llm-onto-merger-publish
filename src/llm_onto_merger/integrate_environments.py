"""Combine the merged environments and the untouched rest into one ontology."""

import re
from collections import defaultdict

from pydantic import BaseModel, ConfigDict
from rdflib import OWL, RDF, RDFS, BNode, Graph, Literal, URIRef

from .clean_merge import CleaningReport, clean_new_triples, is_vocabulary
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

    def __init__(self) -> None:
        self._parent: dict[_Name, _Name] = {}
        self._preferred: list[_Name] = []

    def find(self, name: _Name) -> _Name:
        while name in self._parent:
            name = self._parent[name]
        return name

    def join(self, new: _Name, old: _Name, prefer: _Name) -> None:
        a, b = self.find(new), self.find(old)
        if a != b:
            self._parent[b] = a
        self._preferred.append(prefer)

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


def _squash(uri: URIRef) -> str:
    return re.sub(r"[^a-z0-9]", "", local_name(str(uri)).lower())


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
    """Replace an invented entity by the source entity of the same name, if there is
    exactly one (first in this environment, then anywhere).  LLMs often write an existing
    entity with the namespace code of new ones."""
    named = {s for s, _, _ in answer.triples((None, _ALIAS, None))}
    existing: dict = {}
    for node in {x for s, _, o in answer for x in (s, o) if isinstance(x, URIRef)} - named - known:
        same = by_name.get(_squash(node), set())
        near = same & env.described or same
        if len(near) == 1 and not is_vocabulary(node):
            existing[node] = next(iter(near))
    result = Graph()
    for s, p, o in answer:
        result.add((existing.get(s, s), p, existing.get(o, o)))
    return result


def _read_answer(
    env: MergeEnvironment, answer: Graph, accepted: bool, code_to_ns: dict[str, str]
) -> tuple[Graph, dict[URIRef, set[URIRef]], set[URIRef]]:
    """Split an answer into statements, {name: source entities it replaces}, and the
    described entities whose source description must be used because the answer has none.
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
            entities_by_name[_squash(node)].add(node)

    names = _Names()

    def key(env_idx: int, uri: URIRef) -> _Name:
        return (None, uri) if uri in known else (env_idx, uri)

    read = []
    restored: list[str] = []
    for i, (env, answer) in enumerate(zip(environments, answers)):
        answer = _use_existing_names(env, answer, entities_by_name, known)
        statements, replaces, missing = _read_answer(env, answer, accepted[i], code_to_ns)
        for node in missing:
            for side in (env.side_1, env.side_2):
                side.interior.cbd(node, target_graph=statements)
        restored += sorted(str(n) for n in missing)
        for node in env.described:  # the LLM may add texts, never lose the published ones
            for _, p, o in (*env.onto_1.triples((node, None, None)), *env.onto_2.triples((node, None, None))):
                if isinstance(o, Literal):
                    statements.add((node, p, o))
        read.append(statements)

        seeds = {URIRef(uri) for al in env.alignments for uri in (al.entity1, al.entity2)}
        for name in sorted(replaces):
            olds = sorted(replaces[name] & known)
            own = [old for old in olds if old in env.described or old in seeds]
            for old in own:
                names.join(key(i, name), (None, old), prefer=key(i, name))
            if not own and len(olds) == 1 and name not in known:
                # Only a new name for an entity described elsewhere: that one keeps its name.
                names.join((None, olds[0]), (i, name), prefer=(None, olds[0]))
                continue
            # A merge with an entity described elsewhere is not this environment's to make,
            # so relations moved from that entity to *name* are kept on both.
            for old in set(olds) - set(own):
                for s, p, _ in source.triples((None, None, old)):
                    if s in env.described and (s, p, name) in statements:
                        statements.add((s, p, old))
        if accepted[i]:
            for al in env.alignments:
                first = (None, URIRef(al.entity1))
                names.join(first, (None, URIRef(al.entity2)), prefer=first)

    final = names.final(known)
    properties = {p for p in known if (None, p, None) in source or any(
        (p, RDF.type, t) in source for t in (OWL.ObjectProperty, OWL.DatatypeProperty)
    )}
    by_name: dict[str, set[URIRef]] = defaultdict(set)
    for p in properties:
        by_name[_squash(p)].add(final.get((None, p), p))

    def rename(env_idx: int | None, node, is_predicate: bool = False):
        if not isinstance(node, URIRef):
            return node
        if (None, node) in final:
            return final[None, node]
        if node in known or is_vocabulary(node):
            return node
        if (env_idx, node) in final:
            return final[env_idx, node]
        same = by_name.get(_squash(node), set()) if is_predicate else set()
        return next(iter(same)) if len(same) == 1 else _merged_uri(node)

    def renamed(env_idx: int | None, triple):
        s, p, o = triple
        return rename(env_idx, s), rename(env_idx, p, True), rename(env_idx, o)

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
            if triple in source_renamed or isinstance(triple[0], BNode):
                result.add(triple)
            else:
                new[triple] = None

    kept, report = clean_new_triples(source_renamed, list(new))
    for triple in kept:
        result.add(triple)
    for p in {t[1] for t in kept if t[1] not in known and not is_vocabulary(t[1])}:
        if not any(result.objects(p, RDF.type)):
            text = all(isinstance(o, Literal) for o in result.objects(None, p))
            result.add((p, RDF.type, OWL.AnnotationProperty if text else OWL.ObjectProperty))
    for s, p, o in list(result):
        if s == o and p in (RDFS.subClassOf, OWL.disjointWith, OWL.equivalentClass):
            report.drop("says a thing about itself", (s, p, o))
            result.remove((s, p, o))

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
