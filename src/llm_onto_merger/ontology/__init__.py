from .graph import (
    create_ontology,
    move_description,
    save_ontology,
)
from .kg2code import (
    ALIAS_PREDICATE,
    DropReport,
    Entity,
    decode_alias,
    encode,
    entities_to_graph,
    entity_to_string,
    graph_to_string,
    render_kg2code_preamble,
)
from .merge import apply_alignments, collapse_alignments_to_merged_ns
from .uri import local_name, namespace_of

__all__ = [
    # uri
    "local_name",
    "namespace_of",
    # kg2code
    "render_kg2code_preamble",
    "DropReport",
    "Entity",
    "ALIAS_PREDICATE",
    "encode",
    "decode_alias",
    "entity_to_string",
    "graph_to_string",
    "entities_to_graph",
    # graph
    "create_ontology",
    "save_ontology",
    "move_description",
    # merge
    "apply_alignments",
    "collapse_alignments_to_merged_ns",
]
