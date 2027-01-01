import re

from pydantic import BaseModel
from rdflib import OWL, RDF, RDFS, BNode, Graph, Literal, URIRef

from ..logger import get_logger
from .graph import predicate_serializable
from .uri import namespace_of

log = get_logger(__name__)

ALIAS_PREDICATE_CODED = "zz::alias"
ALIAS_PREDICATE = "http://merged#alias"

# Label of an anonymous OWL expression in the prompt, e.g. '_:e12'.
_LABEL_RE = re.compile(r"_:e\d+")

# Well-known local names → canonical predicate URIRef. Used as a fallback when
# the LLM emits a hallucinated code prefix (e.g. 'ha::alias' instead of
# 'zz::alias', or 'am::type' instead of the actual rdf code). The local name
# is unambiguous for these predicates so we recover the triple instead of
# discarding it.
_PREDICATE_FALLBACKS: dict[str, URIRef] = {
    "alias": URIRef(ALIAS_PREDICATE),
    "type": RDF.type,
    "subClassOf": RDFS.subClassOf,
    "subPropertyOf": RDFS.subPropertyOf,
    "domain": RDFS.domain,
    "range": RDFS.range,
    "label": RDFS.label,
    "comment": RDFS.comment,
    "disjointWith": OWL.disjointWith,
    "equivalentClass": OWL.equivalentClass,
    "equivalentProperty": OWL.equivalentProperty,
    "sameAs": OWL.sameAs,
    "inverseOf": OWL.inverseOf,
}


def _try_predicate_fallback(p_coded: str) -> URIRef | None:
    """Recover a predicate URIRef by local name when its code prefix is unknown.

    Handles three formats the LLM sometimes emits instead of canonical 'code::Local':
      'code::label'   — wrong code (e.g. 'ha::alias')
      'rdfs:label'    — Turtle-style single colon (NOT what the prompt asks for)
      'label'         — bare local name
    """
    # Canonical or wrong-code: 'xx::Local'
    idx = p_coded.find("::")
    if idx > 0:
        return _PREDICATE_FALLBACKS.get(p_coded[idx + 2:])
    # Turtle-style: 'rdfs:label' (single colon, but not a full http: URI)
    idx = p_coded.find(":")
    if idx > 0 and not p_coded.startswith("http"):
        return _PREDICATE_FALLBACKS.get(p_coded[idx + 1:])
    # Bare local name
    return _PREDICATE_FALLBACKS.get(p_coded)

_KG2CODE_PREAMBLE_TEMPLATE = """
Each ontology entity is represented as:
  Entity(uri, tuples)
where:
  uri    — 'code::LocalName'  uniquely identifies the entity, e.g. 'aa::Person'
  tuples — outgoing triples: list of (subject_uri, predicate_uri, object_uri_or_literal)
           every URI element uses the same 'code::LocalName' encoding
           literal values (strings, numbers) are written as-is without a code prefix
           an anonymous OWL expression (restriction, union, ...) is written as
           '_:eN [its content]', where _:eN is its label

Example:
  Entity('aa::Person', tuples=[
      ('aa::Person', '{rdfs}::subClassOf', 'ab::Animal'),
      ('aa::Person', '{rdf}::type', '{owl}::Class'),
      ('aa::Person', '{rdfs}::subClassOf', '_:e1 [{owl}::onProperty aa::hasParent; {owl}::someValuesFrom aa::Person; {rdf}::type {owl}::Restriction]'),
  ])

When generating a Merged_Ontology you MUST use the same code prefixes for existing entities.
For entirely new concepts you may use 'zz::NewName'.
To keep an anonymous expression, give its label alone as the object, e.g.
('aa::Person', '{rdfs}::subClassOf', '_:e1'). Its content is restored from the input
and follows merged entities, so do not repeat or edit it, and do not invent new labels.
"""


def render_kg2code_preamble(ns_to_code: dict[str, str]) -> str:
    """Render the KG2Code preamble with this run's actual rdf/rdfs/owl codes.

    The example predicates must use the codec's real codes: a fictional code
    like 'af' may collide with a code actually assigned to a data namespace,
    and an LLM mimicking the example would then emit predicates that decode
    silently into the wrong namespace (e.g. http://cmt#subClassOf).
    """
    return _KG2CODE_PREAMBLE_TEMPLATE.format(
        rdf=ns_to_code.get(str(RDF), "rdf"),
        rdfs=ns_to_code.get(str(RDFS), "rdfs"),
        owl=ns_to_code.get(str(OWL), "owl"),
    )


class Entity(BaseModel):
    uri: str
    tuples: list[tuple[str, str, str]]


class DropReport(BaseModel):
    invalid_entities: list[str] = []
    bad_subject_entities: list[str] = []
    bad_predicate_triples: list[tuple[str, str]] = []
    # True iff the LLM response could not be parsed at all (invalid JSON,
    # schema validation failure, ...) and the merger fell back to a naive
    # apply_alignments-style merge for the env.  Doesn't include suspected_
    # /per-triple drops — those are mid-flight parsing issues handled by
    # _try_predicate_fallback / decode_alias etc.
    llm_failed: bool = False

    @property
    def total(self) -> int:
        return len(self.invalid_entities) + len(self.bad_subject_entities) + len(self.bad_predicate_triples)


def encode(uri: str, ns_to_code: dict[str, str]) -> str:
    """Encode a full URI as 'code::LocalName'. Falls back to the bare URI on miss."""
    ns = namespace_of(uri)
    code = ns_to_code.get(ns)
    local = uri[len(ns):]
    return f"{code}::{local}" if code and local else uri


def _decode(coded: str, code_to_ns: dict[str, str]) -> URIRef | Literal:
    """Decode 'code::LocalName' → URIRef. Falls back to Literal for unknowns.

    Emits a warning when the value looks URI-shaped (contains '::') but the
    namespace code is unknown or the local name is empty.  No warning is
    emitted for values without '::' that fall back to Literal — those are
    legitimately literal object values (e.g. rdfs:comment text).
    """
    idx = coded.find("::")
    if idx > 0:
        code, local = coded[:idx], coded[idx + 2:]
        ns = code_to_ns.get(code)
        if ns and local:
            return URIRef(ns + local)
        if not ns:
            log.warning(
                "Decoder: unknown namespace code '%s' in '%s' — falling back to Literal",
                code, coded,
            )
        elif not local:
            log.warning(
                "Decoder: empty local name after '::' in '%s' — falling back to Literal",
                coded,
            )
    if coded.startswith("http"):
        return URIRef(coded)
    return Literal(coded)


def _expression_to_string(node: BNode, graph: Graph, ns_to_code: dict[str, str]) -> str:
    """Render an anonymous OWL expression with all its content, Turtle-style:
    '[p o; p o]' for a node, '(a b)' for an RDF list."""

    def render(o) -> str:
        if isinstance(o, BNode):
            return _expression_to_string(o, graph, ns_to_code)
        return str(o) if isinstance(o, Literal) else encode(str(o), ns_to_code)

    if (node, RDF.first, None) in graph:
        return f"({' '.join(render(item) for item in graph.items(node))})"
    parts = (f"{render(p)} {render(o)}" for p, o in graph.predicate_objects(node))
    return f"[{'; '.join(sorted(parts))}]"


def entity_tuples(
    subj: URIRef, graph: Graph, ns_to_code: dict[str, str], labels: dict[BNode, str]
) -> list[tuple[str, str, str]]:
    """Encode the outgoing triples of *subj* as KG2Code (s, p, o) tuples.

    An anonymous object is written as '_:eN [content]'.  The label is what
    entities_to_graph uses to put the original expression back; *labels* collects
    the ones handed out, so a node keeps one label within an environment.
    """
    subj_enc = encode(str(subj), ns_to_code)

    def content(o) -> str:
        if isinstance(o, BNode):
            return _expression_to_string(o, graph, ns_to_code)
        return str(o) if isinstance(o, Literal) else encode(str(o), ns_to_code)

    # Ordered by content, not by blank-node id, so every run sends the same prompt.
    rows = sorted(
        ((encode(str(p), ns_to_code), content(o), o) for p, o in graph.predicate_objects(subj)),
        key=lambda row: row[:2],
    )
    tuples = []
    for p_enc, o_enc, o in rows:
        if isinstance(o, BNode):
            o_enc = f"{labels.setdefault(o, f'_:e{len(labels) + 1}')} {o_enc}"
        tuples.append((subj_enc, p_enc, o_enc))
    return tuples


def entity_to_string(
    subj: URIRef, graph: Graph, ns_to_code: dict[str, str], labels: dict[BNode, str]
) -> str:
    """Render one entity as a KG2Code Entity(...) declaration."""
    tuples = ", ".join(
        f"('{s}', '{p}', '{o}')" for s, p, o in entity_tuples(subj, graph, ns_to_code, labels)
    )
    return f"Entity('{encode(str(subj), ns_to_code)}', tuples=[{tuples}])"


def graph_to_string(
    graph: Graph, ns_to_code: dict[str, str], labels: dict[BNode, str]
) -> str:
    """Render all entities in *graph* as KG2Code Entity(...) declarations.

    Every URI — subject, predicate, object — is encoded as 'code:LocalName'
    using ns_to_code so the full URI can be reconstructed from the response.
    Does NOT include KG2CODE_PREAMBLE.
    """
    subjects = sorted({s for s in graph.subjects() if isinstance(s, URIRef)}, key=str)
    return "\n".join(entity_to_string(s, graph, ns_to_code, labels) for s in subjects)


def _new_restriction(parts: list[tuple[str, str]], code_to_ns: dict[str, str]) -> Graph | None:
    """Body of a 'some' restriction (onProperty P, someValuesFrom C) that the LLM wrote,
    or None when *parts* (predicate, object) say anything else."""
    decoded = {(_decode(p.strip(), code_to_ns), _decode(o.strip(), code_to_ns)) for p, o in parts}
    decoded.discard((RDF.type, OWL.Restriction))
    values = dict(decoded)
    if (
        len(decoded) != 2
        or set(values) != {OWL.onProperty, OWL.someValuesFrom}
        or not all(isinstance(o, URIRef) for o in values.values())
    ):
        return None
    node, body = BNode(), Graph()
    body.add((node, RDF.type, OWL.Restriction))
    for p, o in values.items():
        body.add((node, p, o))
    return body


def _is_valid_entity(e: Entity, code_to_ns: dict[str, str]) -> bool:
    uri = e.uri.strip()
    if not uri:
        return False
    idx = uri.find("::")
    if idx > 0:
        return uri[:idx] in code_to_ns and bool(uri[idx + 2:])
    return uri.startswith("http")


def decode_alias(s: str, code_to_ns: dict[str, str]) -> URIRef | None:
    """Decode an alias literal → URIRef with progressive fallbacks.

    Tries in order:
      1. Correct format:  'code;;LocalName'
      2. Wrong separator: 'code::LocalName'
      3. Regex scan:      find first 'code::LocalName' pattern in prose
    Logs a warning for every fallback used; returns None only if all fail.
    """
    def _try(code: str, local: str, source: str) -> URIRef | None:
        ns = code_to_ns.get(code)
        if ns and local:
            return URIRef(ns + local)
        return None

    # 1. canonical ;;
    idx = s.find(";;")
    if idx >= 0:
        result = _try(s[:idx], s[idx + 2:], s)
        if result:
            return result

    # 2. wrong separator ::
    idx = s.find("::")
    if idx >= 0:
        result = _try(s[:idx], s[idx + 2:], s)
        if result:
            log.warning(
                "Alias decoder: used '::' fallback (expected ';;') in '%s'", s
            )
            return result

    # 3. scan prose for any 'code::LocalName' token
    for m in re.finditer(r'\b([a-z]{2,})::([\w]+)', s):
        result = _try(m.group(1), m.group(2), s)
        if result:
            log.warning(
                "Alias decoder: extracted '%s::%s' from prose literal '%s'",
                m.group(1), m.group(2), s,
            )
            return result

    log.warning(
        "Alias decoder: could not decode alias literal '%s' — discarded", s
    )
    return None


def entities_to_graph(
    entities: list[Entity],
    code_to_ns: dict[str, str],
    expressions: dict[str, tuple[BNode, Graph]],
    literals: dict[tuple[URIRef, str], Literal],
) -> tuple[Graph, DropReport]:
    """Reconstruct an rdflib Graph from LLM-returned Entity list.

    An object starting with a label from *expressions* ('_:eN' → node and body, see
    MergeEnvironment.expressions) becomes that original anonymous expression.  Any other
    label is a new expression: a 'some' restriction is read from the text after the label
    or from the entity of that name, everything else is dropped.
    A text that *literals* has for the same predicate becomes that original literal,
    with its datatype and language, which the prompt does not show.
    Every URI element is decoded via code_to_ns.  Unknown codes fall back to
    Literal; triples whose subject or predicate does not decode as URIRef are
    dropped with a warning.  Returns (graph, drop_report).
    """
    described = {e.uri.strip(): e for e in entities if _LABEL_RE.fullmatch(e.uri.strip())}
    invalid = [
        e.uri for e in entities
        if e.uri.strip() not in described and not _is_valid_entity(e, code_to_ns)
    ]
    if invalid:
        log.warning(
            "Dropped %d invalid/placeholder entities from LLM response",
            len(invalid),
        )
    valid = [e for e in entities if _is_valid_entity(e, code_to_ns)]
    graph = Graph()
    bad_subjects: list[str] = []
    bad_preds: list[tuple[str, str]] = []
    for entity in valid:
        subj = _decode(entity.uri, code_to_ns)
        if not isinstance(subj, URIRef):
            log.warning(
                "Triple group dropped: subject '%s' did not decode as URI",
                entity.uri,
            )
            bad_subjects.append(entity.uri)
            continue
        for _, p_coded, o_coded in entity.tuples:
            p = _decode(p_coded, code_to_ns)
            if not isinstance(p, URIRef):
                fallback = _try_predicate_fallback(p_coded)
                if fallback is not None:
                    log.warning(
                        "Predicate fallback: '%s' → '%s' (LLM used wrong code prefix)",
                        p_coded, str(fallback),
                    )
                    p = fallback
            label = _LABEL_RE.match(o_coded)
            if label:
                if label[0] in expressions:
                    o, body = expressions[label[0]]
                else:
                    text = o_coded[label.end():].strip()
                    if text:
                        parts = [tuple(part.split(None, 1)) for part in text.strip("[]").split(";")]
                    else:
                        entity_of_label = described.get(label[0])
                        parts = [t[1:] for t in entity_of_label.tuples] if entity_of_label else []
                    body = _new_restriction([x for x in parts if len(x) == 2], code_to_ns)
                    if body is None:
                        log.warning(
                            "Triple dropped: new expression not understood in '%s' (subject was '%s')",
                            o_coded, entity.uri,
                        )
                        continue
                    o = body.value(None, RDF.type, OWL.Restriction)
            else:
                body = Graph()
                o = literals.get((p, o_coded)) or _decode(o_coded, code_to_ns)
            if isinstance(p, URIRef) and predicate_serializable(p):
                graph.add((subj, p, o))
                graph += body
            elif isinstance(p, URIRef):
                # Decoded to a URI but its local name is not a valid XML NCName
                # (e.g. 'http://merged#alias?') — unusable as an RDF/XML
                # predicate, so drop it rather than crash serialization later.
                log.warning(
                    "Triple dropped: predicate '%s' → '%s' is not RDF/XML-serializable "
                    "(invalid NCName local name; subject was '%s')",
                    p_coded, str(p), entity.uri,
                )
                bad_preds.append((entity.uri, p_coded))
            else:
                log.warning(
                    "Triple dropped: predicate '%s' did not decode as URI (subject was '%s')",
                    p_coded, entity.uri,
                )
                bad_preds.append((entity.uri, p_coded))
    if bad_subjects or bad_preds:
        log.warning(
            "entities_to_graph summary: dropped %d entities (bad subject) and %d triples (bad predicate)",
            len(bad_subjects), len(bad_preds),
        )
    return graph, DropReport(
        invalid_entities=invalid,
        bad_subject_entities=bad_subjects,
        bad_predicate_triples=bad_preds,
    )
