# What goes where — output artifacts

This document describes **every file** produced by the framework — from a single
merge to a full experimental run. For the pipeline that produces these files, see
[workflow.md](workflow.md).

---

## 1. A single merge (`llm-onto-merger --output <DIR>`)

Everything lands in the directory given to `--output`. Below is the complete set
of artifacts (verified on a real gpt-oss-20b run):

### Result and baseline
| File | Contents |
|------|----------|
| `merged_ontology.owl` | **The merged ontology** (RDF/XML). The main artifact. |
| `applied_alignments.owl` | Baseline: naive union with the alignments applied (for comparison against the LLM result). |

### Statistics (JSON, for programmatic analysis)
| File | Contents |
|------|----------|
| `alignment_stats.json` | Number of alignments, how many are merged in the result, `per_env` with the LLM's own decision, `rejected_alignments`. |
| `integration_report.json` | Outcome of every pair, entities put back because the answer left them out, new triples dropped and why. |
| `entity_map.json` | Source URI → URI in the result, for merged entities. |
| `cost_stats.json` | LLM cost and call count. **Note:** applies only to the OpenRouter backend; for local vLLM/Ollama `call_count`/`cost` = 0 (no billing), which does **not** mean the LLM did not run. After `--resume` it counts only the calls of the last part. |

### Repeating a run
| File | Contents |
|------|----------|
| `run_info.json` | Code version, options and hashes of the inputs. |
| `answers.jsonl` | The LLM's answer for every environment. `--replay answers.jsonl` integrates them again without calling the LLM. An answer is used only if its prompt is still the same. Written as the answers arrive, so `--resume` can continue a run that stopped. |

### Insights
| File | Contents |
|------|----------|
| `insights.csv` | Run-time metrics (per environment / aggregate), CSV. |
| `insights.html` | The same content in readable HTML form. |

### Debug / visualizations (only when `DEBUG=1` in `.env`)
| File | Contents |
|------|----------|
| `debug_pre_merge.html` | All environments **before** merging + leftovers. Colors: blue=onto_1, orange=onto_2, green=border, red=seed. |
| `debug_post_merge.html` | All merged environments + leftovers in one view. |
| `debug_merge_env_<N>.html` | A single environment N **before** merging (pink edges = triples that will disappear). |
| `debug_merged_env_<N>.html` | Environment N **after** merging (pink edges = triples added by the LLM). |
| `onto_1_leftover.html` / `onto_2_leftover.html` | Entities without an alignment (pass-through) from each ontology. |
| `env_diff_<N>.txt` | **Text diff** of environment N: `[Deleted]` / `[Added]` sections — exactly what the LLM removed and added. The fastest way to see the model's decisions. |

> **Example `env_diff` from a real gpt-oss-20b run** (merging `Researcher↔Researcher`):
> `[Deleted] (wrote, domain, Researcher)…` — the model collapsed a duplicate relation;
> `[Added] (Paper, subClassOf, Publication)` — it added an emergent cross-ontology relation.

### Report (separate step: `metrics_and_insights_raport.py`)
| File | Contents |
|------|----------|
| `report.html` | Per-scenario report: quality measures + insights + comparison against baselines. |
| `report.csv` | The same measures machine-readable (`metrics` / `insights` sections), e.g. `ARC`, `cycle_count`, `syntactic_uniqueness_ratio`, `cross_onto_subclassof_count`. |
| `charts/report_<dimension>.jpg` | **7 charts** — one per quality dimension: `structural_coherence`, `domain_coherence`, `conciseness`, `knowledge_completeness`, `hierarchy_integration_quality`, `understandability`, `accuracy`. |

The report also has a table **Knowledge added and lost** (CSV section `knowledge`),
computed the same way for every tool from its output: pairs really merged, new
relations, input subsumptions that no longer hold, statements and descriptions added
and removed, disjointness. A relation is *new* only if it holds between two concepts
and does not already follow from the inputs and the merges.

### Are the new relations correct? (separate steps)
New does not mean correct. `tests/new_knowledge.py --export relations.csv --controls N`
writes the new relations together with controls whose answer is known (stated in the
inputs, reversed, between siblings, random). They can then be checked by:

| Script | Judge |
|--------|-------|
| `tests/check_with_uberon.py` | Uberon, an independent anatomy ontology (human-mouse only, no LLM) |
| `tests/judge_new_relations.py` | an LLM from another family than the merging one, blind to the origin; its output has a column for a person's verdict |

Read the results next to the controls: they show how often the judge itself is right.

### Are the right pairs merged, and does a run repeat?
`tests/new_knowledge.py --reference reference.rdf` adds precision, recall and F of the
merged pairs, read from the merged ontology, so the same way for every tool.

`tests/repeatability.py --runs turn1 … turn5` shows in how many runs each new relation
holds and each given pair is merged. With the verdicts of a judge it also shows whether
relations that come back are correct more often.

`tests/check_consistency.py` runs the ELK reasoner and lists classes that contradict
themselves, for the inputs and for the merged ontology.

---

## 2. Experimental runs (`tests/article_scenarios/s*.sh` scripts)

The scenario scripts wrap the above with a directory structure and baselines.
Everything below is **gitignored** (data, not code).

```
tests/article_scenarios/outputs/[<label>/]s2/<dataset>/
  <dataset>_aml_15k_p24/          ← merger output + copied baselines:
      merged_ontology.owl
      applied_alignments.owl
      boomer_ontology.owl          (if Boomer completed)
      arom_ontology.owl            (if AROM)
      comerger_ontology.owl        (if CoMerger; else comerger_timeout.txt)
      *_stats.json, run.log, insights.*, debug_*.html, env_diff_*.txt
  m_i_raport_<dataset>.html/.csv/.log   ← per-scenario aggregate report

tests/article_scenarios/outputs/.baseline_cache/aml/<dataset>/
  boomer/  arom/  comerger/  applied/   ← deterministic baselines,
                                          computed ONCE and shared across turns
```

- **`--label <turn>`** nests output under `outputs/<turn>/…` (for repeated measurements).
- Baselines are deterministic → cached outside the label tree and shared.

## 3. Multi-turn analysis (`tests/article_analysis_gptoss/analyze-all.sh`)

Aggregates multiple turns (median [min; max]) and produces summary charts plus
per-dimension CSVs, reusing helpers from `tests/article_analysis_deepseek/`
(`combine_turns.py`, `plot_turns.py`, `plot_grouped.py`, `oaei_to_agg.py`).
It requires the full dataset set (3 datasets × N turns × baselines) — this is a
research run, not a smoke test. See [reproduction.md](reproduction.md).

The run also computes the **LLM error/fallback rate** per dataset × turn
(`errors/analyze.sh`, shared `error_rate_turns.py`): each run dir's `run.log` is
parsed (pure log parsing — no merging is ever invoked) and failed environments
(unparsable LLM response → deterministic fallback merge, empty merged graph,
other per-env errors) are counted into `errors/errors.csv` (one row per
scenario × dataset × turn) and `errors/errors_summary.csv` (median [min; max]
across turns). Empty responses for environments with zero input triples are
degenerate, not failures, and are reported separately.

---

## Which artifacts are "for inspection"?

- **Quick look at the result:** `merged_ontology.owl` + `env_diff_<N>.txt`.
- **Quality assessment:** `report.html` + `charts/*.jpg` + `report.csv`.
- **Understanding the process:** `debug_pre_merge.html` / `debug_post_merge.html`.
- **Data for further processing:** `*_stats.json`, `insights.csv`, `report.csv`.
