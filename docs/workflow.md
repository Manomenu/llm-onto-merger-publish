# Detailed workflow and architecture

> Full description of the internal pipeline. Overview and quick start: [README](../README.md). What goes where: [outputs.md](outputs.md).

Below is the complete data flow from input (two `.owl` files) to output
(`merged_ontology.owl`).

### 1. Argument loading (`load_arguments.py`)

CLI arguments are parsed and input-file paths validated. The result is a
`LoadedArguments` Pydantic model holding all session parameters.

---

### 2. Ontology loading (`ontology/graph.py` → `create_ontology`)

Each ontology is read by `rdflib` from an OWL/RDF file into a `Graph`. Preprocessing follows:

- **Entity relabeling** — if an entity has an `rdfs:label`, its local URI fragment
  (the part after `#` or `/`) is replaced by the label value (spaces → `_`), and
  the `rdfs:label` triple is removed. Goal: instead of generic identifiers like
  `Class_42`, the LLM sees semantic names like `MedicalProcedure`. Entities whose
  target URI is already taken are skipped.

After this step both graphs (`onto_1`, `onto_2`) contain only semantically named
entities without redundant labels. The final result uses the published URIs and labels again.

---

### 3. Alignment (`alignment/aml_alignment.py`)

The **AgreementMakerLight (AML)** tool is invoked as a Java process. AML analyzes
both ontologies and produces an EDOAL (XML) file listing entity pairs it considers related.

Each alignment has the form:
```
Alignment(entity1=URI, entity2=URI, measure=0.0–1.0, relation="="|"<"|">"|...)
```

- `entity1` — entity from onto_1
- `entity2` — corresponding entity from onto_2
- `measure` — match strength (0 = no similarity, 1 = identical)
- `relation` — relation type (`=` means conceptual identity, `<`/`>` subclass)

The result is a `list[Alignment]`, later sorted by descending `measure`.

---

### 4. Naive merge (baseline) (`ontology/merge.py` → `apply_alignments`)

A simple union of both graphs is created where, for each alignment, `entity2` is
"collapsed" into `entity1` — all `entity2` triples are rewritten onto `entity1`.
The result is saved as `applied_alignments.owl` in the output directory.

**Why:** this is not the final merge. It is a reference point — a baseline that
can be compared against the LLM result to assess merge quality.

---

### 5. Building the namespace codec (`merge_environment.py` → `build_namespace_codec`)

Namespaces are collected from **all positions** in both ontologies' triples
(subject, predicate, object). Then well-known NSs (`owl`, `rdf`, `rdfs`, `xsd`,
`swrl`, `protege`, ...) are added — only those not already present in the data.
Each unique namespace is assigned a short lexicographic code (`aa, ab, ac, ..., az, ba, bb, ...`):

```
http://cmt#                              →  aa
http://ekaw#                             →  ab
http://www.w3.org/1999/02/22-rdf-syntax-ns#  →  ae
http://www.w3.org/2002/07/owl#           →  ah
...
zz  →  http://merged#   ← reserved for entities created by the LLM
```

The `zz` code is always reserved and skipped in the sequence — it serves as the
namespace for entirely new entities the LLM may introduce during merging.

Returned structures:
- `uri_to_code` — full subject URI → code (for `graph_to_string`)
- `code_to_ns` — code → NS prefix (to decode the LLM's response)
- `ns_to_code` — NS prefix → code (to check well-known by code instead of string prefix)
- `well_known_codes` — frozenset of well-known NS codes

The codec is built **once**, jointly for both ontologies, before extraction and
passed down through the whole pipeline.

---

### 6. Merge-environment extraction (`extract_environments/module.py`)

An environment is what the LLM sees in one request. Each has, for both ontologies:

- **described entities** (the interior) — their whole description, i.e. all triples in
  which they are the subject, together with the anonymous expressions these use. The LLM
  may rewrite these.
- **context** (the border) — descriptions of neighbouring entities, read-only.

**Every entity is described by exactly one environment.** All others see it only as
context, so two requests can never give conflicting descriptions of one entity.
Everything is processed in sorted order, so the same input always gives the same split.

**Phase 1 — `extract`.** One environment per alignment, highest `measure` first. It
describes the two aligned entities (the seeds). An entity that occurs in several
alignments is described by the first of them and is context for the others.

**Phase 2 — `expand_extracted`.** In turns, every environment takes one more neighbour
per ontology into its interior, nearest first, as long as the interior stays within two
thirds of `--max-env-chars`. A neighbour too large to fit stays context.

The remaining room is filled with context when the prompt is written, nearest
neighbours first; those that do not fit are listed by name only. The whole prompt body
therefore keeps to `--max-env-chars` (only a seed description that is longer than the
limit by itself can exceed it).

Entities no environment describes are the *leftovers*; they go to the result unchanged.

---

### 7. Serialization to KG2Code (`merge_environment.py` → `to_string`)

Each `MergeEnvironment` is serialized to the KG2Code format. **Every URIRef in
every triple position** — subject, predicate, object — is encoded as
`code:LocalName`:

```python
Entity('aa:Person', tuples=[
    ('aa:Person', 'ah:subClassOf', 'ab:Animal'),
    ('aa:Person', 'ae:type', 'ah:Class'),
])
```

This makes every triple element fully decodable: `code_to_ns["ah"] + "subClassOf"`
→ `http://www.w3.org/2002/07/owl#subClassOf`. Literals (strings, numbers) are
written without encoding. An anonymous OWL expression (`owl:Restriction`,
`owl:unionOf`, ...) is written as a label with its full content,
`_:e1 [ah:onProperty aa:writtenBy; ah:someValuesFrom aa:Person; ...]`; the LLM keeps
it by returning the label, and the code restores the original expression. In the same
way a text returned unchanged gets its original datatype and language tag back. Border
nodes are encoded too. Alignments are appended as
a separate section:

```
[Ontology_1]:
Entity('aa:Researcher', tuples=[('aa:Researcher', 'ah:subClassOf', 'aa:Person'), ...])
...
[Border_1]:
aa:Animal, ab:Organization

[Ontology_2]:
Entity('ab:Author', tuples=[...])
...
[Border_2]:
aa:Person

[Alignment]:
Researcher ↔ Researcher (relation: =)
```

`to_string()` returns `(prompt: str, code_to_ns: dict)`. The dictionary is needed
to decode the LLM's response.

---

### 8. Merging by the LLM (`merge_environments/module.py` + `agent.py`)

Environments are sent to the LLM **in parallel** via `asyncio.gather`, bounded by
a semaphore (`parallel_llm_request_count`).

The agent receives the KG2Code prompt and is asked to:
- decide whether the aligned pair is one concept (`Was_Alignment_Applied`) and merge it if so
- return every described entity; context entities may only be referred to
- add relations between the ontologies only when they are correct, never to raise a count
- not write a part as a kind (`part_of` is not `subClassOf`)
- remove redundant entities and fix wrong is-a relations

The LLM responds in JSON (`MergedOntology.model_json_schema()`):
```json
{
  "Merged_Ontology": [
    {"uri": "aa:Researcher", "tuples": [["aa:Researcher", "ah:subClassOf", "aa:Person"], ...]}
  ]
}
```

An entity has only `uri` (in `code:LocalName` form) and `tuples` — there is no
separate `name` field, because the name is embedded in the `uri`. The LLM may use
`zz:NewName` for entirely new concepts.

`entities_to_graph(entities, code_to_ns, expressions)` decodes each element via `_decode(coded, code_to_ns)`:
- `"aa:Researcher"` → `URIRef("http://cmt#Researcher")`
- `"ah:subClassOf"` → `URIRef("http://www.w3.org/2002/07/owl#subClassOf")`
- `"zz:NewConcept"` → `URIRef("http://merged#NewConcept")`
- `"some string"` (no code) → `Literal("some string")`
- `"_:e1"` → the original anonymous expression with that label, with its whole body

Triples whose predicate is not a URIRef are skipped.

> **Robustness:** an answer that does not parse makes its environment fall back to a
> deterministic merge (`_fallback_merge`) and logs a `WARNING`. A call that fails (a
> timeout, a refusal by the provider) is repeated after the time the provider asks for,
> or after growing waits of about 10 minutes in all. If it still fails, or if the key is
> refused or spent, the run stops: merging the pair without the LLM would look like the LLM's
> decision. The answers received so far stay in `answers.jsonl`; the same command with
> `--resume` asks only for the missing ones. See [backends.md](backends.md) for the
> request timeout.

---

### 9. Debug output (`debug/`)

When `DEBUG=true`, after merging, HTML visualizations (`pyvis`) are generated:

| File | Contents |
|------|----------|
| `debug_pre_merge.html` | All environments before merging + leftovers (onto_1 and onto_2) — colors: blue (onto_1), orange (onto_2), green (border), red (alignment seed) |
| `debug_merge_env_N.html` | A single environment N before merging; pink edges = triples that will disappear after merge |
| `debug_post_merge.html` | All merged environments + leftovers in one view |
| `debug_merged_env_N.html` | Merged environment N; pink edges = triples added by the LLM |
| `onto_1_leftover.html` | Graph visualization of onto_1 leftover |
| `onto_2_leftover.html` | Graph visualization of onto_2 leftover |
| `env_diff_N.txt` | Text diff for environment N: which triples the LLM removed, which it added |

---

### 10. Integration (`integrate_environments.py`, `clean_merge.py`)

The answers and the leftovers are combined, and the program makes sure that the result
says what was decided:

1. **Pairs.** An accepted pair becomes one entity in the whole ontology, also where the
   answer or another environment used the old name. A rejected pair stays two entities
   with their source descriptions, even if the answer merged it.
2. **Nothing disappears silently.** A described entity missing from the answer is put
   back with its source description.
3. **Only one environment describes an entity.** Others may only add relations about it.
4. **New triples are cleaned.** Input triples are never touched. A new triple is dropped
   when it says a thing about itself, points to `owl:Thing`, uses a text or a prompt
   section name as an entity, points to something nothing describes, repeats an
   annotation, writes a part as a kind, closes a cycle, contradicts stated disjointness,
   or already follows from other relations.
5. **Names.** Entities get their published URIs and labels back; merged ones record
   what they came from in `merged#alias`.

What was restored and dropped, with reasons, is in `integration_report.json`.

---

### 11. Saving the result (`ontology/graph.py` → `save_ontology`)

The final graph is serialized to RDF/XML and saved as `merged_ontology.owl` in the
output directory.

---

## Output files

```
<output>/
  merged_ontology.owl       — the resulting ontology
  applied_alignments.owl    — baseline: naive union with alignments (for comparison)
  integration_report.json   — outcome of every pair, restored entities, dropped triples
  entity_map.json           — merged source entity → its URI in the result
  answers.jsonl             — LLM answers, for repeating the run with --replay
  run_info.json             — code version, options and input hashes
  debug_pre_merge.html      — (DEBUG=true) pre-merge visualization
  debug_post_merge.html     — (DEBUG=true) post-merge visualization
  debug_merge_env_N.html    — (DEBUG=true) environment N pre-merge
  debug_merged_env_N.html   — (DEBUG=true) environment N post-merge
  onto_1_leftover.html      — (DEBUG=true) unaligned entities from onto_1
  onto_2_leftover.html      — (DEBUG=true) unaligned entities from onto_2
  env_diff_N.txt            — (DEBUG=true) triple diff for environment N
```

See [outputs.md](outputs.md) for the full artifact map including the report step.

---

## Architecture

```
main.py
└── LLMOntologyMerger.merge()
    ├── create_ontology(onto_1)           # load + relabel
    ├── create_ontology(onto_2)
    ├── AlignmentModule.create_alignment() # AML → list[Alignment]
    ├── apply_alignments()                # baseline merge → applied_alignments.owl
    ├── build_namespace_codec()           # shared URI → code codec aa/ab/...
    ├── ExtractEnvironmentsModule.extract()          # phase 1
    │   └── _describe() seeds                        # 1 env / alignment
    ├── ExtractEnvironmentsModule.expand_extracted() # phase 2
    │   └── _expand_one() × round-robin              # border → interior, BFS
    ├── MergeEnvironmentsModule.merge() × N  [parallel]
    │   ├── env.to_string()               # → KG2Code prompt
    │   ├── merge_agent.run()             # → LLM
    │   └── entities_to_graph()           # → rdflib.Graph
    ├── save_pre_merge_debug()            # (DEBUG) HTML visualizations
    ├── save_post_merge_debug()
    ├── save_diff_debug()
    ├── integrate_environments()          # carry out decisions, clean new triples
    └── save_ontology()                   # → merged_ontology.owl
```
