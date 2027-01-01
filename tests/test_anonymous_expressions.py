"""Anonymous OWL expressions must survive the pipeline, and metrics must see them.

The LLM is replaced by one that returns what the prompt shows it, so any loss
is the code's.  Run: uv run pytest tests/test_anonymous_expressions.py
"""

import ast
import re

import pytest
from metrics_def import _compute_self_metrics, _expression_key, _local
from rdflib import OWL, RDF, RDFS, BNode, Graph, URIRef

from llm_onto_merger.alignment.alignment import Alignment
from llm_onto_merger.extract_environments import (
    ExtractEnvironmentsModule,
    MergeEnvironmentConfig,
    build_namespace_codec,
)
from llm_onto_merger.integrate_environments import integrate_environments
from llm_onto_merger.ontology import Entity, create_ontology, entities_to_graph

PREFIXES = """
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix a: <http://first.org/a#> .
@prefix b: <http://second.org/b#> .
"""
FIRST = PREFIXES + """
a:Paper a owl:Class ;
  rdfs:subClassOf [ a owl:Restriction ; owl:onProperty a:writtenBy ; owl:someValuesFrom a:Author ] ,
    [ a owl:Restriction ; owl:onProperty a:has_topic ;
      owl:allValuesFrom [ a owl:Class ; owl:unionOf ( a:Topic a:Area ) ] ] .
a:Author a owl:Class . a:Topic a owl:Class . a:Area a owl:Class .
a:Unrelated a owl:Class ;
  rdfs:subClassOf [ a owl:Restriction ; owl:onProperty a:writtenBy ; owl:minCardinality 1 ] .
a:writtenBy a owl:ObjectProperty ; rdfs:range [ a owl:Class ; owl:unionOf ( a:Author a:Paper ) ] .
a:has_topic a owl:ObjectProperty .
"""
SECOND = PREFIXES + """
b:Article a owl:Class ;
  rdfs:subClassOf b:Document ,
    [ a owl:Restriction ; owl:onProperty b:reviewedBy ; owl:someValuesFrom b:Writer ] .
b:Writer a owl:Class . b:Document a owl:Class .
b:reviewedBy a owl:ObjectProperty .
"""
A, B = "http://first.org/a#", "http://second.org/b#"
PAIRS = [("Paper", "Article"), ("Author", "Writer")]


def _write(tmp_path, first, second):
    paths = tmp_path / "first.ttl", tmp_path / "second.ttl"
    for path, text in zip(paths, (first, second)):
        path.write_text(text)
    return paths


def _environments(onto_1, onto_2, max_chars=15_000):
    _, code_to_ns, ns_to_code, well_known = build_namespace_codec(onto_1, onto_2)
    extractor = ExtractEnvironmentsModule(MergeEnvironmentConfig(max_chars=max_chars))
    alignments = [
        Alignment(entity1=A + x, entity2=B + y, measure=1.0, relation="=") for x, y in PAIRS
    ]
    envs, left_1, left_2 = extractor.extract(
        onto_1, onto_2, alignments, code_to_ns, ns_to_code, well_known
    )
    extractor.expand_extracted(envs, left_1, left_2, ns_to_code, well_known)
    return envs, left_1, left_2, code_to_ns, ns_to_code


def _answer(prompt: str) -> list[Entity]:
    """What a perfect LLM returns: the interior entities, expressions by label."""
    entities = []
    interior = "".join(re.findall(r"\[Ontology_\d\]:(.*?)\[Border_\d\]:", prompt, re.S))
    for uri, tuples in re.findall(r"Entity\('(.+?)', tuples=(\[.*\])\)$", interior, re.M):
        triples = [
            (s, p, re.sub(r"^(_:e\d+) .*", r"\1", o)) for s, p, o in ast.literal_eval(tuples)
        ]
        entities.append(Entity(uri=uri, tuples=triples))
    return entities


def _merge(tmp_path, edit=lambda entities, ns_to_code: entities, max_chars=15_000, accept=False):
    onto_1, onto_2 = (create_ontology(p)[0] for p in _write(tmp_path, FIRST, SECOND))
    envs, left_1, left_2, code_to_ns, ns_to_code = _environments(onto_1, onto_2, max_chars)
    graphs = [
        entities_to_graph(
            edit(_answer(env.to_string()[0]), ns_to_code), code_to_ns, env.expressions(),
            env.literals(),
        )[0]
        for env in envs
    ]
    result = integrate_environments(
        envs, graphs, [accept] * len(envs), left_1, left_2, code_to_ns, onto_1 + onto_2, {}
    )
    return onto_1 + onto_2, result.ontology


def _complex_axioms(g: Graph) -> set:
    return {
        (_local(s), _local(p), _expression_key(g, o, lambda n: _local(n)))
        for s, p, o in g
        if isinstance(s, URIRef) and isinstance(o, BNode)
    }


@pytest.mark.parametrize("max_chars", [1, 15_000])  # 1: nothing expands beyond the seeds
def test_unchanged_answer_keeps_every_expression(tmp_path, max_chars):
    union, merged = _merge(tmp_path, max_chars=max_chars)

    assert len(_complex_axioms(union)) == 5
    assert _complex_axioms(merged) == _complex_axioms(union)


def test_prompt_shows_what_the_expression_says(tmp_path):
    onto_1, onto_2 = (create_ontology(p)[0] for p in _write(tmp_path, FIRST, SECOND))
    envs, *_, ns_to_code = _environments(onto_1, onto_2)
    paper = next(
        line
        for env in envs
        for line in env.to_string()[0].splitlines()
        if f"Entity('{ns_to_code[A]}::Paper'" in line
    )

    owl = ns_to_code[str(OWL)]
    assert f"{owl}::someValuesFrom {ns_to_code[A]}::Author" in paper
    assert f"{owl}::unionOf ({ns_to_code[A]}::Topic {ns_to_code[A]}::Area)" in paper


def test_expression_follows_merged_entity(tmp_path):
    def merge_writer(entities, ns_to_code):
        a, b = ns_to_code[A], ns_to_code[B]
        for entity in entities:
            if entity.uri == f"{a}::Author":
                entity.tuples.append((entity.uri, "zz::alias", f"{b};;Writer"))
        return [e for e in entities if e.uri != f"{b}::Writer"]

    _, merged = _merge(tmp_path, merge_writer, accept=True)

    fillers = set(merged.objects(None, OWL.someValuesFrom))
    assert fillers == {URIRef(A + "Author")}


def test_dropped_expression_leaves_nothing_behind(tmp_path):
    def drop_all(entities, _):
        for entity in entities:
            entity.tuples = [t for t in entity.tuples if not t[2].startswith("_:")]
        return entities

    _, merged = _merge(tmp_path, drop_all)

    referenced = set(merged.objects())
    assert [n for n in merged.subjects() if isinstance(n, BNode) and n not in referenced] == []


def test_unknown_label_is_not_kept_as_text(tmp_path):
    def invent(entities, _):
        entities[0].tuples.append((entities[0].uri, entities[0].tuples[0][1], "_:e999"))
        return entities

    _, merged = _merge(tmp_path, invent)

    assert "_:e999" not in {str(o) for o in merged.objects()}


def _entities(g: Graph) -> set[URIRef]:
    return {s for s in g.subjects() if isinstance(s, URIRef)}


def test_preservation_ratio_counts_lost_expressions(tmp_path):
    onto_1, onto_2 = (create_ontology(p)[0] for p in _write(tmp_path, FIRST, SECOND))
    union = onto_1 + onto_2
    merged = Graph() + union
    merged.remove((URIRef(B + "Article"), RDFS.subClassOf, None))  # 1 plain, 1 complex

    ratio = _compute_self_metrics(merged, _entities(onto_1), _entities(onto_2), union)[
        "triple_preservation_ratio"
    ]

    named = [s for s in union.subjects() if isinstance(s, URIRef)]
    assert ratio == pytest.approx(1 - 2 / len(named), abs=1e-4)


def test_source_names_are_matched_the_same_way_in_every_run():
    first = Graph().parse(data=PREFIXES + """
    a:Molar a:part_of a:Mouth ; rdfs:subClassOf a:Organ .
    a:Crown a:part_of a:Molar .
    """)
    second = Graph().parse(data=PREFIXES + """
    b:Tooth b:Part_of b:Jaw .
    """)
    merged = Graph().parse(data=PREFIXES + """
    @prefix m: <http://merged#> .
    a:Molar b:Part_of a:Mouth ; rdfs:subClassOf a:Organ .
    a:Crown m:part_of a:Molar .
    b:Tooth b:Part_of b:Jaw .
    m:Molar_Tooth m:alias "zz;;Molar_Tooth" .
    b:Part_of m:alias "aa;;part_of", "bb;;Part_of" .
    m:part_of m:alias "aa;;part_of", "bb;;Part_of" .
    """)

    metrics = _compute_self_metrics(merged, _entities(first), _entities(second), first + second)

    assert metrics["triple_preservation_ratio"] == 1.0
    assert metrics["new_intra_onto_relations_count"] == 0


def test_property_keeps_its_id_when_the_label_cannot_be_a_predicate(tmp_path):
    first = PREFIXES + 'a:P1 a owl:ObjectProperty ; rdfs:label "part (of)" . a:N1 a:P1 a:N2 .'
    onto, _ = create_ontology(_write(tmp_path, first, "")[0])

    onto.serialize(format="xml")
    assert (URIRef(A + "P1"), RDF.type, OWL.ObjectProperty) in onto


def _restrictions(g: Graph) -> set:
    return {
        (_local(s), _local(g.value(o, OWL.onProperty)), _local(g.value(o, OWL.someValuesFrom)))
        for s, o in g.subject_objects(RDFS.subClassOf)
        if isinstance(o, BNode) and (o, OWL.someValuesFrom, None) in g
    }


def _add_restriction(label, entity, filler, separate=False, prop="reviewedBy"):
    """An answer that also says: *entity* is a subclass of 'prop some filler'."""
    def edit(entities, ns_to_code):
        a, b, owl = ns_to_code[A], ns_to_code[B], ns_to_code[str(OWL)]
        rdf, rdfs = ns_to_code[str(RDF)], ns_to_code[str(RDFS)]
        content = [
            (f"{rdf}::type", f"{owl}::Restriction"),
            (f"{owl}::onProperty", f"{b}::{prop}"),
            (f"{owl}::someValuesFrom", f"{b}::{filler}"),
        ]
        text = "" if separate else f" [{'; '.join(' '.join(part) for part in content)}]"
        for e in entities:
            if e.uri == f"{a}::{entity}":
                e.tuples.append((e.uri, f"{rdfs}::subClassOf", label + text))
        if separate:
            entities.append(Entity(uri=label, tuples=[(label, *part) for part in content]))
        return entities

    return edit


@pytest.mark.parametrize("separate", [False, True])
def test_new_restriction_from_the_llm_is_added(tmp_path, separate):
    union, merged = _merge(tmp_path, _add_restriction("_:e99", "Author", "Document", separate))

    assert _restrictions(merged) - _restrictions(union) == {("Author", "reviewedBy", "Document")}


@pytest.mark.parametrize("entity, filler, prop", [
    ("Author", "Invented", "reviewedBy"),  # nothing describes the filler
    ("Author", "Document", "Paper"),  # a class of the other ontology is no property
])
def test_meaningless_new_restriction_is_dropped(tmp_path, entity, filler, prop):
    def edit(entities, ns_to_code):
        code = {"Paper": A}.get(prop, B)
        entities = _add_restriction("_:e99", entity, filler, prop=prop)(entities, ns_to_code)
        return [
            e.model_copy(update={"tuples": [
                (s, p, o.replace(f"{ns_to_code[B]}::{prop}", f"{ns_to_code[code]}::{prop}"))
                for s, p, o in e.tuples
            ]}) for e in entities
        ]

    union, merged = _merge(tmp_path, edit)

    assert _restrictions(merged) == _restrictions(union)


def test_label_the_llm_did_not_see_is_a_new_restriction(tmp_path):
    """Neighbours that do not fit in the prompt also have labelled expressions."""
    neighbour = """a:Novelist a owl:Class ; rdfs:subClassOf a:Author ,
      [ a owl:Restriction ; owl:onProperty a:writtenBy ; owl:someValuesFrom a:Topic ] ."""
    onto_1, onto_2 = (
        create_ontology(p)[0] for p in _write(tmp_path, FIRST + neighbour, SECOND)
    )
    envs, _, _, code_to_ns, ns_to_code = _environments(onto_1, onto_2, max_chars=1)
    env = next(env for env in envs if URIRef(A + "Author") in env.described)
    prompt = env.to_string()[0]
    assert "_:e" not in prompt.partition("[Ontology_1]:")[2]

    answer = _add_restriction("_:e1", "Author", "Document")(_answer(prompt), ns_to_code)
    graph, _ = entities_to_graph(answer, code_to_ns, env.expressions(), env.literals())

    assert _restrictions(graph) == {("Author", "reviewedBy", "Document")}
