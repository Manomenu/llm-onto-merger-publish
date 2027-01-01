import itertools
import re
import string
from collections import deque

from rdflib import OWL, RDF, RDFS, XSD, BNode, Graph, Literal, URIRef

from ..alignment.alignment import Alignment
from ..ontology import entity_to_string, graph_to_string, namespace_of, render_kg2code_preamble

_CODEC_CHARS = string.ascii_lowercase

_WELL_KNOWN_NS: tuple[str, ...] = (
    str(RDF),
    str(XSD),
    str(RDFS),
    str(OWL),
    "http://www.w3.org/2003/11/swrl#",
    "http://www.w3.org/2003/11/swrlb#",
    "http://www.owl-ontologies.com/2005/08/07/xsp.owl#",
    "http://protege.stanford.edu/plugins/owl/protege#",
)

# Reserved code for entities introduced by the LLM (not from either source ontology).
MERGED_NS = "http://merged#"
MERGED_CODE = "zz"


def build_namespace_codec(
    onto_1: Graph,
    onto_2: Graph,
) -> tuple[dict[str, str], dict[str, str], dict[str, str], frozenset[str]]:
    """Assign short alphabetic codes to each unique namespace prefix.

    Namespaces are collected from every URIRef position in both ontologies
    (subjects, predicates, objects).  Well-known namespaces are added only
    for the ones not already present in the data.  Code zz is permanently
    reserved for MERGED_NS (entities introduced by the LLM).

    Returns:
        uri_to_code    — full subject URI → namespace code  (for graph_to_string)
        code_to_ns     — code → namespace prefix  (for URI reconstruction)
        ns_to_code     — namespace prefix → code  (for is_well_known by code)
        well_known_codes — frozenset of codes assigned to well-known namespaces
    """
    data_namespaces = {
        ns
        for g in (onto_1, onto_2)
        for s, p, o in g
        for node in (s, p, o)
        if isinstance(node, URIRef)
        for ns in [namespace_of(str(node))]
        if ns
    }
    # Well-known NS added only if absent from data; zz is reserved, skip it.
    all_namespaces = sorted(data_namespaces | set(_WELL_KNOWN_NS))

    codes = (
        c
        for length in itertools.count(2)
        for c in ("".join(combo) for combo in itertools.product(_CODEC_CHARS, repeat=length))
        if c != MERGED_CODE
    )
    ns_to_code: dict[str, str] = {}
    code_to_ns: dict[str, str] = {}
    for ns, code in zip(all_namespaces, codes):
        ns_to_code[ns] = code
        code_to_ns[code] = ns

    # Reserve zz for merged namespace (LLM-created entities).
    ns_to_code[MERGED_NS] = MERGED_CODE
    code_to_ns[MERGED_CODE] = MERGED_NS

    uri_to_code: dict[str, str] = {
        str(s): ns_to_code[ns]
        for g in (onto_1, onto_2)
        for s, _, _ in g
        if isinstance(s, URIRef)
        for ns in [namespace_of(str(s))]
        if ns and ns in ns_to_code
    }
    well_known_codes = frozenset(
        ns_to_code[ns] for ns in _WELL_KNOWN_NS if ns in ns_to_code
    )
    return uri_to_code, code_to_ns, ns_to_code, well_known_codes


class MergeEnvironmentConfig:
    def __init__(self, max_chars: int = 10_000) -> None:
        self.max_chars = max_chars


class Side:
    """What an environment holds of one ontology."""

    def __init__(self, full: Graph) -> None:
        self.full = full
        # Entities this environment describes, and their triples.  No other
        # environment describes them.
        self.described: set[URIRef] = set()
        self.interior = Graph()
        # Their neighbours: descriptions copied for context, and the queue of those
        # that may still become described here.
        self.context = Graph()
        self.seen: set[URIRef] = set()
        self.queue: deque[URIRef] = deque()


class MergeEnvironment:
    def __init__(
        self,
        side_1: Side,
        side_2: Side,
        alignments: list[Alignment],
        ns_to_code: dict[str, str],
        code_to_ns: dict[str, str],
        max_chars: int,
    ) -> None:
        self.side_1 = side_1
        self.side_2 = side_2
        self.alignments = alignments
        self._ns_to_code = ns_to_code
        self._code_to_ns = code_to_ns
        self._max_chars = max_chars
        self._labels: dict[BNode, str] = {}

    @property
    def onto_1(self) -> Graph:
        return self.side_1.interior

    @property
    def onto_2(self) -> Graph:
        return self.side_2.interior

    @property
    def border1_graph(self) -> Graph:
        return self.side_1.context

    @property
    def border2_graph(self) -> Graph:
        return self.side_2.context

    @property
    def described(self) -> set[URIRef]:
        return self.side_1.described | self.side_2.described

    @property
    def ns_to_code(self) -> dict[str, str]:
        return self._ns_to_code

    def _interior_chars(self) -> int:
        return sum(
            len(graph_to_string(graph, self._ns_to_code, {})) for graph in (self.onto_1, self.onto_2)
        )

    def room(self) -> int:
        """Characters left for describing more entities.  A third of the limit is
        kept for the neighbours' context."""
        return self._max_chars * 2 // 3 - self._interior_chars()

    def expressions(self) -> dict[str, tuple[BNode, Graph]]:
        """Label → (node, body) of every anonymous expression in the prompt.  Labels of the
        neighbours' expressions that did not fit are left out: the LLM has not seen them."""
        # The preamble's example has a label too, so only the data after it counts.
        data = self.to_string()[0].partition("[Ontology_1]:")[2]
        shown = set(re.findall(r"_:e\d+", data))
        result = {}
        for node, label in self._labels.items():
            if label not in shown:
                continue
            body = Graph()
            for graph in (self.onto_1, self.onto_2, self.border1_graph, self.border2_graph):
                graph.cbd(node, target_graph=body)
            result[label] = (node, body)
        return result

    def literals(self) -> dict[tuple[URIRef, str], Literal]:
        """(predicate, text) → original literal, for every text in the prompt."""
        return {
            (p, str(o)): o
            for graph in (self.onto_1, self.onto_2, self.border1_graph, self.border2_graph)
            for _, p, o in sorted(graph.triples((None, None, None)), key=lambda t: t[2].n3())
            if isinstance(o, Literal)
        }

    def _render_context(self, side: Side, room: int) -> str:
        """Render the neighbours of the described entities as Entity declarations.

        First only their relations to the described entities, then whole descriptions,
        each as long as it fits in *room* characters.
        """
        def line(subj: URIRef, graph: Graph) -> str:
            return entity_to_string(subj, graph, self._ns_to_code, self._labels) + "\n"

        lines: dict[URIRef, str] = {}
        linked = Graph()
        for triple in side.context:
            if triple[2] in side.described:
                linked.add(triple)
        neighbours = sorted({s for s in side.context.subjects() if isinstance(s, URIRef)})
        for graph in (linked, side.context):
            for subj in neighbours:
                if (subj, None, None) not in graph:
                    continue
                rendered = line(subj, graph)
                extra = len(rendered) - len(lines.get(subj, ""))
                if extra <= room:
                    room -= extra
                    lines[subj] = rendered
        return "".join(lines[subj] for subj in sorted(lines))

    def to_string(self) -> tuple[str, dict[str, str]]:
        """Serialise the environment as a KG2Code prompt string.

        Every URI is encoded as 'code::LocalName' so the LLM can reconstruct
        full URIs from the response.  Returns (prompt_string, code_to_ns).
        """
        onto1_str, onto2_str = (
            graph_to_string(graph, self._ns_to_code, self._labels)
            for graph in (self.onto_1, self.onto_2)
        )
        alignments_str = "\n".join(al.to_string() for al in self.alignments)
        # Each side gets half of the free space for its neighbours.
        room = (self._max_chars - self._interior_chars() - len(alignments_str)) // 2
        border1_str = self._render_context(self.side_1, room)
        border2_str = self._render_context(self.side_2, room)
        text = f"""
            {render_kg2code_preamble(self._ns_to_code)}


            [Ontology_1]:
            {onto1_str}
            [Border_1]:
            {border1_str}

            [Ontology_2]:
            {onto2_str}
            [Border_2]:
            {border2_str}

            [Alignment]:
            {alignments_str}
        """
        return text, self._code_to_ns
