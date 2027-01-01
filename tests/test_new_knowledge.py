"""Measures of added knowledge, on small hand-made merges."""

import json
import sys
from pathlib import Path

from rdflib import OWL, RDF, RDFS, Graph, URIRef

ROOT = Path(__file__).parent.parent
sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "thirdparty/boomer")]

from check_with_uberon import Uberon  # noqa: E402
from generate_inputs import _build_prefix_map, _in_namespaces, boomer_namespaces  # noqa: E402
from new_knowledge import Comparison  # noqa: E402
from repeatability import failed_calls, summarise  # noqa: E402

from llm_onto_merger.alignment.alignment import Alignment  # noqa: E402
from llm_onto_merger.ontology import collapse_alignments_to_merged_ns  # noqa: E402
from apply_boomer import _with_original_namespaces  # noqa: E402

A, B, M = "http://first.org/a#", "http://second.org/b#", "http://merged#"
PREFIXES = f"""
@prefix a: <{A}> . @prefix b: <{B}> . @prefix m: <{M}> .
@prefix owl: <{OWL}> . @prefix rdfs: <{RDFS}> .
"""
FIRST = """
a:Lung a owl:Class ; rdfs:subClassOf a:Organ . a:Organ a owl:Class ; rdfs:subClassOf a:Part .
a:Part a owl:Class . a:Heart a owl:Class ; rdfs:subClassOf a:Organ ; owl:disjointWith a:Lung .
"""
SECOND = """
b:Lung a owl:Class ; rdfs:subClassOf b:Tissue . b:Tissue a owl:Class .
b:LeftLung a owl:Class ; rdfs:subClassOf b:Lung .
"""
MERGED = """
m:Lung a owl:Class ; rdfs:subClassOf a:Organ, b:Tissue . a:Organ a owl:Class ; rdfs:subClassOf a:Part .
a:Part a owl:Class . a:Heart a owl:Class ; rdfs:subClassOf a:Organ ; owl:disjointWith m:Lung .
b:Tissue a owl:Class . b:LeftLung a owl:Class ; rdfs:subClassOf m:Lung .
"""
ENTITY_MAP = {A + "Lung": M + "Lung", B + "Lung": M + "Lung"}


def _graph(text):
    return Graph().parse(data=PREFIXES + text)


def _compare(more="", drop="", entity_map=ENTITY_MAP):
    merged = _graph(MERGED.replace(drop, "") + more) if drop else _graph(MERGED + more)
    return Comparison(
        _graph(FIRST), _graph(SECOND), merged, [(A + "Lung", B + "Lung")], entity_map
    )


def test_a_plain_merge_adds_and_loses_nothing():
    measures = _compare().measures()

    assert measures.pairs_merged == 1
    assert (measures.new_relations, measures.lost_is_a) == (0, 0)
    assert (measures.statements_added, measures.statements_removed) == (0, 0)
    assert measures.disjointness_output == measures.disjointness_input == 1


def test_only_relations_that_do_not_follow_are_new():
    comparison = _compare("""
        b:LeftLung rdfs:subClassOf a:Organ, a:Part, owl:Thing ; rdfs:comment "Text" .
        b:Tissue rdfs:subClassOf a:Part, b:Tissue .
        a:Heart a:supplies b:Tissue . a:supplies a owl:ObjectProperty .
    """)

    new = {(r.subject, r.predicate_label, r.object, r.scope) for r in comparison.new_relations()}
    assert new == {
        (B + "Tissue", "is a", A + "Part", "cross"),
        (A + "Heart", "supplies", B + "Tissue", "cross"),
    }


def test_subsumption_that_still_follows_is_not_lost():
    moved = _compare("m:Lung rdfs:subClassOf m:X . m:X rdfs:subClassOf a:Organ .", drop="a:Organ, ")
    gone = _compare(drop="a:Organ, ")

    assert moved.measures().lost_is_a == 0
    assert gone.measures().lost_is_a == 1


def test_labels_for_the_judge_come_from_the_inputs():
    comparison = _compare("m:Lung rdfs:label \"Written by the model\" . b:Tissue rdfs:subClassOf a:Part .")

    (relation,) = comparison.new_relations()
    assert relation.subject_label == "Tissue"
    assert "model" not in "".join(r.subject_label for r in comparison.controls(5))


def test_controls_have_the_answer_they_claim():
    for relation in _compare().controls(10):
        sub, sup = (URIRef(ENTITY_MAP.get(x, x)) for x in (relation.subject, relation.object))
        stated = (sub, RDFS.subClassOf, sup) in _graph(MERGED)
        assert stated == (relation.origin == "stated in the inputs")


def test_check_with_uberon(tmp_path):
    (tmp_path / "u.obo").write_text(
        "header\n\n[Term]\nid: U:1\nxref: MA:1\nis_a: U:2 ! x\n\n[Term]\nid: U:2\nis_a: U:3\n"
        "relationship: part_of U:4 ! y\n\n[Term]\nid: U:3\nxref: NCIT:C3\n\n"
        "[Term]\nid: U:4\nxref: NCIT:C4\n\n[Term]\nid: U:5\nxref: MA:5\nxref: NCIT:C5\n"
    )
    uberon = Uberon(tmp_path / "u.obo")

    def check(sub, sup):
        relation = _compare("b:Tissue rdfs:subClassOf a:Part .").new_relations()[0]
        return uberon.check(relation.model_copy(update={"subject_sources": sub, "object_sources": sup}))

    ma, nci = "http://mouse.owl#MA_", "http://human.owl#NCI_C"
    assert check(ma + "1", nci + "3") == "confirmed"
    assert check(nci + "3", ma + "1") == "reversed"
    assert check(ma + "1", nci + "4") == "part written as a kind"
    assert check(ma + "5", nci + "5") == "same concept"
    assert check(ma + "1", ma + "5") == "not in Uberon"
    assert check(ma + "1", nci + "99") is None


# ── Baselines ─────────────────────────────────────────────────────────────────


def test_entity_in_two_pairs_is_collapsed_with_both():
    pairs = [Alignment(entity1=A + x, entity2=B + "Lung", measure=1.0, relation="=")
             for x in ("Lung", "Heart")]
    graph, provenance = collapse_alignments_to_merged_ns(_graph(FIRST), _graph(SECOND), pairs)

    (origin,) = provenance.values()
    assert {v for k, v in origin.items() if k.endswith("_uri")} == {A + "Lung", A + "Heart", B + "Lung"}
    assert not {URIRef(A + "Lung"), URIRef(A + "Heart"), URIRef(B + "Lung")} & graph.all_nodes()


def test_nested_namespaces_reach_boomer_and_come_back():
    nested = Graph()
    uris = ["http://x.org/swo/A", "http://x.org/swo/license/B", "http://y.org/C#D"]
    for uri in uris:
        nested.add((URIRef(uri), RDF.type, OWL.Class))
    prefixes = _build_prefix_map({uri[: -1] for uri in uris} | {str(RDF), str(OWL)})
    replaced = boomer_namespaces(prefixes)

    used = list(replaced.values())
    assert not any(a != b and a in b for a in used for b in used)
    back = {new: old for old, new in replaced.items() if new != old}
    assert _with_original_namespaces(
        _in_namespaces(nested, replaced), json.loads(json.dumps(back))
    ).isomorphic(nested)


def test_every_joined_pair_is_compared_with_the_reference():
    own = {**ENTITY_MAP, A + "Organ": M + "Organ", B + "Tissue": M + "Organ"}
    merged = _graph(MERGED.replace("a:Organ", "m:Organ").replace("b:Tissue", "m:Organ"))
    comparison = Comparison(_graph(FIRST), _graph(SECOND), merged, [(A + "Lung", B + "Lung")], own)

    # The reference may list a pair in the other order.
    reference = [(B + "Lung", A + "Lung"), (A + "Heart", B + "LeftLung")]
    found = comparison.measures(reference).pair_decisions
    assert (found.merged, found.correct, found.reference) == (2, 1, 2)
    assert (found.precision, found.recall, found.f_measure) == (0.5, 0.5, 0.5)
    assert comparison.measures().pair_decisions is None


# ── Repeated runs ─────────────────────────────────────────────────────────────


def test_a_relation_comes_back_also_when_it_only_follows():
    direct = _compare("a:Heart rdfs:subClassOf b:Tissue .")
    indirect = _compare("a:Heart rdfs:subClassOf b:LeftLung .")
    apart = _compare("a:Heart rdfs:subClassOf m:Muscle . m:Muscle a owl:Class .", entity_map={})
    runs = [direct, indirect, apart]

    _, relations = summarise(runs, [])
    assert {(r.subject, r.object) for r in relations} >= {
        (A + "Heart", B + "Tissue"), (A + "Heart", B + "LeftLung")
    }
    tissue = next(r for r in relations if (r.subject, r.object) == (A + "Heart", B + "Tissue"))
    summary, _ = summarise(runs, [{**tissue.model_dump(), "verdict": "correct"}])
    assert summary.verdicts[2] == {"correct": 1}
    assert summary.present_in[3] == 0
    assert summary.pairs_merged_in == {0: 0, 1: 0, 2: 1, 3: 0}
    assert summary.with_invented_concepts[2] > 0


def test_the_order_of_runs_does_not_matter():
    second = SECOND + "b:Muscle a owl:Class ."
    inputs = _graph(FIRST), _graph(second)
    pairs = [(A + "Lung", B + "Lung")]
    added = "a:Lung rdfs:subClassOf b:Muscle . b:Lung rdfs:subClassOf b:Muscle ."
    apart = Comparison(*inputs, _graph(FIRST + second + added), pairs, {})
    added = "m:Lung rdfs:subClassOf b:Muscle . b:Muscle a owl:Class ."
    merged = Comparison(*inputs, _graph(MERGED + added), pairs, ENTITY_MAP)

    one, other = summarise([merged, apart], []), summarise([apart, merged], [])
    assert one == other
    assert one[0].present_in == {1: 0, 2: 1}


def test_calls_without_an_answer_are_counted(tmp_path):
    assert failed_calls(tmp_path) == 0
    lines = [{"request_sha256": "1", "answer": None}, {"request_sha256": "2", "answer": {"x": "one\u2028two"}}]
    text = "\n".join(json.dumps(line, ensure_ascii=False) for line in lines)
    (tmp_path / "answers.jsonl").write_text(text, encoding="utf-8")
    assert failed_calls(tmp_path) == 1
