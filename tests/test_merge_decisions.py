"""What the program does with the LLM's answers, tested with answers written by hand.

Run: uv run pytest tests/test_merge_decisions.py
"""

import os
import subprocess
import sys

import pytest
from rdflib import OWL, RDF, RDFS, Graph, Literal, URIRef
from test_anonymous_expressions import PREFIXES, _answer, _write

from llm_onto_merger.alignment.alignment import Alignment
from llm_onto_merger.extract_environments import (
    ExtractEnvironmentsModule,
    MergeEnvironmentConfig,
    build_namespace_codec,
)
from llm_onto_merger.integrate_environments import integrate_environments
from llm_onto_merger.ontology import create_ontology, entities_to_graph

A, B, M = "http://first.org/a#", "http://second.org/b#", "http://merged#"
PREFIXES += "@prefix m: <http://merged#> .\n@prefix aa: <http://first.org/a#> .\n"
FIRST = """
a:C1 a owl:Class ; rdfs:label "Lung" ; rdfs:subClassOf a:Organ ; rdfs:comment "Breathing organ" .
a:Organ a owl:Class . a:Plant a owl:Class ; owl:disjointWith a:Organ .
a:Lobe a owl:Class ;
  rdfs:subClassOf [ a owl:Restriction ; owl:onProperty a:part_of ; owl:someValuesFrom a:C1 ] .
a:part_of a owl:ObjectProperty .
"""
SECOND = """
b:Lung a owl:Class ; rdfs:subClassOf b:Body_Part . b:Body_Part a owl:Class .
b:Left_Lung a owl:Class ; rdfs:subClassOf b:Lung .
"""


def _extract(tmp_path, first=FIRST, second=SECOND, pairs=(("Lung", "Lung"),), max_chars=15_000):
    paths = _write(tmp_path, PREFIXES + first, PREFIXES + second)
    (onto_1, renames_1), (onto_2, renames_2) = (create_ontology(p) for p in paths)
    _, code_to_ns, ns_to_code, well_known = build_namespace_codec(onto_1, onto_2)
    extractor = ExtractEnvironmentsModule(MergeEnvironmentConfig(max_chars=max_chars))
    alignments = [
        Alignment(entity1=A + a, entity2=B + b, measure=1.0, relation="=") for a, b in pairs
    ]
    envs, *left = extractor.extract(
        onto_1, onto_2, alignments, code_to_ns, ns_to_code, well_known
    )
    extractor.expand_extracted(envs, *left, ns_to_code, well_known)
    raw = Graph().parse(paths[0]) + Graph().parse(paths[1])
    return envs, left, code_to_ns, raw, {**renames_1, **renames_2}


def _integrate(tmp_path, accepted, change="", remove=(), **kwargs):
    """Integrate an answer that repeats the input, minus every triple whose subject or
    object is in *remove*, plus the *change* triples (Turtle)."""
    envs, left, code_to_ns, raw, renames = _extract(tmp_path, **kwargs)
    answers = []
    for env in envs:
        answer, _ = entities_to_graph(
            _answer(env.to_string()[0]), code_to_ns, env.expressions(), env.literals()
        )
        for triple in list(answer):
            if {triple[0], triple[2]} & {URIRef(r) for r in remove}:
                answer.remove(triple)
        answers.append(answer + Graph().parse(data=PREFIXES + change))
    result = integrate_environments(
        envs, answers, [accepted] * len(envs), *left, code_to_ns, raw, renames
    )
    return raw, result


def _named(graph):
    return {t for t in graph if all(isinstance(x, (URIRef, Literal)) for x in t)}


# ── Environments ──────────────────────────────────────────────────────────────


def _hub(children=400):
    return "a:Hub a owl:Class . " + " ".join(
        f"a:Child{i} a owl:Class ; rdfs:subClassOf a:Hub ." for i in range(children)
    )


def test_prompt_stays_within_the_limit_around_a_class_with_many_subclasses(tmp_path):
    (env,), *_ = _extract(tmp_path, first=_hub(), pairs=[("Hub", "Lung")], max_chars=6_000)

    prompt = env.to_string()[0]
    data = prompt[prompt.index("[Ontology_1]"):]
    assert "Child1'" in data
    assert len(data) < 6_000 + 500  # section headers


def test_every_entity_is_described_in_one_environment(tmp_path):
    envs, *_ = _extract(
        tmp_path, pairs=[("Lung", "Lung"), ("Lung", "Left_Lung"), ("Organ", "Body_Part")]
    )

    described = [node for env in envs for node in env.described]
    assert len(described) == len(set(described))
    shared = next(env for env in envs if env.alignments[0].entity2 == B + "Lung")
    assert "Breathing organ" in shared.to_string()[0]  # as context: the other pair describes it


def test_prompts_do_not_depend_on_the_hash_seed(tmp_path):
    script = (
        "import sys, pathlib, logging; logging.disable(50); sys.path.insert(0, 'tests')\n"
        "import test_merge_decisions as t\n"
        "envs, *_ = t._extract(pathlib.Path(sys.argv[1]), first=t._hub(40) + t.FIRST,"
        " pairs=[('Lung', 'Lung'), ('Hub', 'Left_Lung')], max_chars=3000)\n"
        "print('PROMPTS', *(env.to_string()[0] for env in envs))"
    )
    outputs = {
        subprocess.run(
            [sys.executable, "-c", script, str(tmp_path)], capture_output=True, text=True,
            check=True, env={**os.environ, "PYTHONHASHSEED": seed},
        ).stdout.partition("PROMPTS")[2]
        for seed in ("1", "2", "3")
    }
    assert len(outputs) == 1 and outputs != {""}


# ── Decisions about pairs ─────────────────────────────────────────────────────


def test_unchanged_rejected_input_comes_back_under_its_published_names(tmp_path):
    raw, result = _integrate(tmp_path, accepted=False)

    assert _named(result.ontology) == _named(raw)
    assert not result.pairs[0].merged


def test_texts_keep_their_language_and_datatype(tmp_path):
    raw, result = _integrate(tmp_path, accepted=False, first=FIRST + """
        a:Organ rdfs:comment "Organ"@en ; a:size 3 ; a:source "http://example.org/Organ" .""")

    assert _named(result.ontology) == _named(raw)


def test_accepted_pair_is_merged_even_if_the_answer_kept_both(tmp_path):
    _, result = _integrate(tmp_path, accepted=True)

    assert result.pairs[0].merged
    assert (URIRef(A + "C1"), RDFS.subClassOf, URIRef(B + "Body_Part")) in result.ontology
    assert (URIRef(B + "Left_Lung"), RDFS.subClassOf, URIRef(A + "C1")) in result.ontology
    assert URIRef(B + "Lung") not in result.ontology.all_nodes()
    assert set(result.ontology.objects(URIRef(A + "C1"), URIRef(M + "alias"))) == {
        Literal("aa;;C1"), Literal("ac;;Lung")
    }


def test_rejected_pair_stays_apart_even_if_the_answer_merged_it(tmp_path):
    raw, result = _integrate(
        tmp_path, accepted=False, remove=[A + "Lung", B + "Lung"],
        change="""m:Lung a owl:Class ; rdfs:subClassOf a:Organ, b:Body_Part ;
                  m:alias "aa;;Lung", "ac;;Lung" .""",
    )

    assert not result.pairs[0].merged
    assert _named(raw) <= _named(result.ontology)
    assert URIRef(M + "Lung") not in result.ontology.all_nodes()


def test_rejected_pair_stays_apart_even_if_joined_through_a_third_name(tmp_path):
    raw, result = _integrate(
        tmp_path, accepted=False, remove=[A + "Lung", B + "Lung"],
        change="""a:Lung a owl:Class ; m:alias "ac;;Lung" .
                  m:Lung a owl:Class ; m:alias "aa;;Lung" .""",
    )

    assert not result.pairs[0].merged
    assert _named(raw) <= _named(result.ontology)
    m_lung = _integrate(
        tmp_path, accepted=False, remove=[A + "Lung", B + "Lung"],
        change="""m:Lung a owl:Class ; m:alias "aa;;Lung" .
                  m:Other a owl:Class ; m:alias "aa;;Lung", "ac;;Lung" .""",
    )[1]
    assert not m_lung.pairs[0].merged


def test_merge_never_takes_in_a_second_entity_of_one_ontology(tmp_path):
    first = FIRST + """ a:Old_Lung a owl:Class ; rdfs:subClassOf a:Obsolete ;
                          rdfs:comment "retired" ; rdfs:seeAlso a:C1 .
                        a:Obsolete a owl:Class . a:Smoker_Lung a owl:Class ; rdfs:subClassOf a:Old_Lung ."""
    raw, result = _integrate(
        tmp_path, accepted=True, first=first, remove=[A + "Old_Lung"],
        change="""a:Lung m:alias "ac;;Lung", "aa;;Old_Lung" ; rdfs:subClassOf a:Obsolete ;
                  rdfs:comment "retired" . a:Smoker_Lung rdfs:subClassOf a:Lung .""",
    )

    assert result.pairs[0].merged
    old, obsolete = URIRef(A + "Old_Lung"), URIRef(A + "Obsolete")
    assert set(result.entity_map) == {A + "C1", B + "Lung"}
    assert _named(raw.cbd(old)) <= _named(result.ontology)
    assert (URIRef(A + "C1"), RDFS.subClassOf, obsolete) not in result.ontology
    assert (URIRef(A + "C1"), RDFS.comment, Literal("retired")) not in result.ontology
    assert set(result.ontology.objects(URIRef(A + "Smoker_Lung"), RDFS.subClassOf)) == {old}


def test_merge_the_matcher_missed_is_followed(tmp_path):
    _, result = _integrate(
        tmp_path, accepted=True, remove=[A + "Organ", B + "Body_Part"],
        change="""m:Organ a owl:Class ; m:alias "aa;;Organ", "ac;;Body_Part" .""",
    )

    assert result.entity_map[A + "Organ"] == result.entity_map[B + "Body_Part"]


def test_entity_missing_from_the_answer_keeps_its_description(tmp_path):
    raw, result = _integrate(tmp_path, accepted=False, remove=[B + "Left_Lung"])

    assert result.restored == [B + "Left_Lung"]
    assert _named(raw) == _named(result.ontology)


def test_renamed_entity_keeps_its_published_uri(tmp_path):
    raw, result = _integrate(
        tmp_path, accepted=False, remove=[B + "Body_Part"],
        change="""m:Region a owl:Class ; m:alias "ac;;Body_Part" .
                  b:Lung rdfs:subClassOf m:Region .""",
    )

    assert _named(result.ontology) == _named(raw)


def test_two_environments_may_use_one_new_name_for_different_things(tmp_path):
    kwargs = {"pairs": [("Lung", "Lung"), ("Organ", "Body_Part")]}
    envs, left, code_to_ns, raw, renames = _extract(tmp_path, **kwargs)
    answers = [
        Graph().parse(data=PREFIXES + f"""
        m:Thing_X a owl:Class ; m:alias "aa;;{first}", "ac;;{second}" .""")
        for first, second in (
            (a.entity1.split("#")[1], a.entity2.split("#")[1])
            for env in envs for a in env.alignments
        )
    ]
    result = integrate_environments(
        envs, answers, [True, True], *left, code_to_ns, raw, renames
    )

    merged = {s for s in result.ontology.subjects() if str(s).startswith(M)}
    assert merged == {URIRef(M + "Thing_X"), URIRef(M + "Thing_X_2")}


# ── New triples ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("triple, reason", [
    ("a:Lung rdfs:subClassOf a:Lung", "says a thing about itself"),
    ("a:Lung owl:disjointWith a:Lung", "says a thing about itself"),
    ("a:Organ rdfs:subClassOf owl:Thing", "relation to owl:Thing"),
    ("a:Organ rdfs:subClassOf m:Thing . m:Thing a owl:Class", "relation to owl:Thing"),
    ("a:Organ rdfs:subClassOf m:Root . m:Root a owl:Class", "relation to owl:Thing"),
    ("a:Lung rdfs:subClassOf 'aj:Organ'", "text in place of an entity"),
    ("a:Lung m:in m:BorderEntity . m:BorderEntity a owl:Class", "prompt section taken for an entity"),
    ("a:Lung a:hasDefinition <http://first.org/a#An_organ_used_for_breathing>",
     "entity that nothing describes"),
    ("a:Lung a:Organ b:Body_Part", "class used as a relation"),
    ("a:Lobe rdfs:subClassOf a:Lung", "part written as a kind"),
    ("a:Organ rdfs:subClassOf a:Lung", "closes a cycle"),
    ("b:Left_Lung rdfs:subClassOf b:Body_Part", "follows from other relations"),
    ("a:Lung rdfs:subClassOf a:Plant", "contradicts disjoint classes"),
    ("a:Lung owl:disjointWith a:Plant", "follows from other relations"),
    ("a:Lung owl:disjointWith a:Organ", "contradicts disjoint classes"),
    ("a:Lung rdfs:comment 'Another comment'", "entity already has this annotation"),
])
def test_worthless_new_triple_is_dropped(tmp_path, triple, reason):
    raw, result = _integrate(tmp_path, accepted=False, change=triple + " .")

    assert reason in result.cleaning.counts()
    left = {t for t in _named(result.ontology) - _named(raw) if t[2] != OWL.Class}
    assert left == set()


@pytest.mark.parametrize("triple", [
    "a:Lung rdfs:subClassOf b:Body_Part",
    "a:Organ owl:disjointWith b:Left_Lung",
    "a:Lung a:part_of b:Body_Part",
    "b:Lung rdfs:comment 'Organ for breathing'",
    "a:Organ rdfs:subClassOf m:Structure . m:Structure a owl:Class",
])
def test_new_knowledge_is_kept(tmp_path, triple):
    raw, result = _integrate(tmp_path, accepted=False, change=triple + " .")

    added = {t for t in _named(result.ontology) - _named(raw) if t[2] != OWL.Class}
    assert len(added) == 1
    assert result.cleaning.dropped == []


def test_only_the_direct_one_of_new_relations_stays(tmp_path):
    """Left_Lung is-a Lung is in the input, so with Lung is-a Organ the long one says nothing."""
    _, result = _integrate(
        tmp_path, accepted=False,
        change="b:Left_Lung rdfs:subClassOf a:Organ . b:Lung rdfs:subClassOf a:Organ .",
    )

    assert set(result.ontology.subjects(RDFS.subClassOf, URIRef(A + "Organ"))) == {
        URIRef(A + "C1"), URIRef(B + "Lung")
    }


def test_new_property_goes_to_the_existing_one_of_that_name(tmp_path):
    _, result = _integrate(
        tmp_path, accepted=False, change="b:Left_Lung rdfs:partOf b:Body_Part ."
    )

    assert (URIRef(B + "Left_Lung"), URIRef(A + "part_of"), URIRef(B + "Body_Part")) in result.ontology


def test_invented_entity_is_not_put_in_a_source_namespace(tmp_path):
    _, result = _integrate(
        tmp_path, accepted=False, change="a:Airway a owl:Class . a:Lung rdfs:subClassOf a:Airway ."
    )

    assert (URIRef(A + "C1"), RDFS.subClassOf, URIRef(M + "Airway")) in result.ontology


def test_published_texts_stay_when_the_answer_rewrites_them(tmp_path):
    first = FIRST + """ a:Organ rdfs:comment "from UMLS" ."""
    _, result = _integrate(
        tmp_path, accepted=False, first=first, remove=[A + "Organ"],
        change="""a:Organ a owl:Class ; rdfs:comment "A part of a body." .""",
    )

    comments = set(result.ontology.objects(URIRef(A + "Organ"), RDFS.comment))
    assert comments == {Literal("from UMLS")}


def test_entity_written_with_the_code_of_new_ones_is_the_existing_entity(tmp_path):
    raw, result = _integrate(
        tmp_path, accepted=False, remove=[B + "Left_Lung"],
        change="m:Left_Lung a owl:Class ; rdfs:subClassOf b:Lung .",
    )

    assert not result.restored
    assert _named(raw) == _named(result.ontology)


def test_published_synonyms_stay_when_the_answer_leaves_them_out(tmp_path):
    first = FIRST + """
        a:synonym a owl:AnnotationProperty . a:Organ a:synonym a:g1 . a:g1 rdfs:label "organum" ."""
    raw, result = _integrate(
        tmp_path, accepted=False, first=first, remove=[A + "Organ"], change="a:Organ a owl:Class .",
    )

    assert (URIRef(A + "Organ"), URIRef(A + "synonym"), URIRef(A + "g1")) in result.ontology


def test_no_entity_is_a_kind_of_one_with_the_same_name(tmp_path):
    raw, result = _integrate(
        tmp_path, accepted=False, change="b:Lung rdfs:subClassOf a:Lung, m:LUNG . m:LUNG a owl:Class .",
    )

    assert _named(raw) == _named(result.ontology)
    assert set(result.cleaning.counts()) <= {
        "kind of a thing with the same name", "says a thing about itself"
    }


def test_new_name_for_context_entities_does_not_become_a_third_entity(tmp_path):
    envs, *_ = _extract(tmp_path, pairs=[("Lung", "Lung"), ("Organ", "Body_Part")], max_chars=300)
    assert any(URIRef(A + "Organ") not in env.described for env in envs)

    raw, result = _integrate(
        tmp_path, accepted=False, pairs=[("Lung", "Lung"), ("Organ", "Body_Part")], max_chars=300,
        change="""m:Organ a owl:Class ; m:alias "aa;;Organ", "ac;;Body_Part" .
                  b:Left_Lung rdfs:subClassOf m:Organ .""",
    )

    assert URIRef(M + "Organ") not in result.ontology.all_nodes()


def test_expression_parts_stay_inside_expressions(tmp_path):
    raw, result = _integrate(
        tmp_path, accepted=True,
        change="""b:Left_Lung a owl:Restriction ; owl:Class b:Left_Lung ; owl:onProperty a:part_of ; owl:someValuesFrom a:Organ .
                  [] a owl:Restriction ; owl:onProperty a:part_of ; owl:someValuesFrom a:Plant .""",
    )

    left_lung = URIRef(B + "Left_Lung")
    assert not {OWL.onProperty, OWL.someValuesFrom, OWL.Class} & set(result.ontology.predicates(left_lung))
    (restriction,) = result.ontology.subjects(RDF.type, OWL.Restriction)
    assert (URIRef(A + "Lobe"), RDFS.subClassOf, restriction) in result.ontology


def test_relation_between_a_rejected_pair_wins_over_a_contradicting_one(tmp_path):
    """Alone each new relation is fine; together they put Body_Part under disjoint classes."""
    _, result = _integrate(
        tmp_path, accepted=False, pairs=[("Organ", "Body_Part")],
        # "Aaa" sorts first, so without the rule its relation would stay.
        first="a:Organ a owl:Class . a:Aaa a owl:Class ; owl:disjointWith a:Organ .",
        change="b:Body_Part rdfs:subClassOf a:Aaa , a:Organ .",
    )

    parents = set(result.ontology.objects(URIRef(B + "Body_Part"), RDFS.subClassOf))
    assert parents == {URIRef(A + "Organ")}
