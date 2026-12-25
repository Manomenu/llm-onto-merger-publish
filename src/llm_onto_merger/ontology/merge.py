from rdflib import OWL, Graph, URIRef

from ..alignment.alignment import Alignment
from .uri import local_name

_MERGED_NS = "http://merged#"


def apply_alignments(onto_1: Graph, onto_2: Graph, alignments: list[Alignment]) -> Graph:
    """Naive alignment-based merge: union of both ontologies with owl:equivalentClass
    links for each aligned pair.  Both namespaces are preserved so cross-ontology
    metrics can be computed correctly.
    """
    result = Graph()
    for t in onto_1:
        result.add(t)
    for t in onto_2:
        result.add(t)
    for al in alignments:
        e1 = URIRef(al.entity1)
        e2 = URIRef(al.entity2)
        if e1 != e2:
            result.add((e1, OWL.equivalentClass, e2))
    return result


def collapse_alignments_to_merged_ns(
    onto_1: Graph,
    onto_2: Graph,
    alignments: list[Alignment],
) -> tuple[Graph, dict[str, dict[str, str]]]:
    """Union of both ontologies with aligned entities collapsed into one merged# URI.

    Entities linked by several alignments all become the same entity.  Entities without
    an alignment keep their URI.

    Returns (graph, provenance) where provenance is {merged_uri: {"1": local name of the
    first entity from onto_1, "1_uri": its URI, "2": ..., "2_uri": ..., and "1_2_uri",
    "1_3_uri", ... for further ones}}, readable as _build_alias_maps Format 2.
    """
    groups: dict[str, tuple[list[str], list[str]]] = {}  # entity → its group, by ontology
    for al in alignments:
        if al.entity1 == al.entity2:
            continue
        group = groups.setdefault(al.entity1, ([al.entity1], []))
        other = groups.setdefault(al.entity2, ([], [al.entity2]))
        if group is not other:
            for members, more in zip(group, other):
                members += more
            for uri in (*other[0], *other[1]):
                groups[uri] = group

    new_uris: dict[URIRef, URIRef] = {}
    provenance: dict[str, dict[str, str]] = {}
    for uri, group in groups.items():
        if URIRef(uri) in new_uris:
            continue
        name = base = f"{_MERGED_NS}{local_name(group[0][0])}"
        number = 2
        while name in provenance:
            name = f"{base}_{number}"
            number += 1
        origin = provenance[name] = {}
        for side, members in zip("12", group):
            origin[side], origin[f"{side}_uri"] = local_name(members[0]), members[0]
            origin.update({f"{side}_{i}_uri": uri for i, uri in enumerate(members[1:], 2)})
        new_uris |= {URIRef(member): URIRef(name) for members in group for member in members}

    result = Graph()
    for triple in (*onto_1, *onto_2):
        result.add(tuple(new_uris.get(x, x) for x in triple))
    return result, provenance
