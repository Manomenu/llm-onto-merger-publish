from typing import Callable

from rdflib import Graph, URIRef

from ..alignment.alignment import Alignment
from ..logger import get_logger
from ..ontology import entity_to_string, local_name, move_description, namespace_of
from .merge_environment import (
    MergeEnvironment,
    MergeEnvironmentConfig,
    Side,
)

log = get_logger(__name__)


# ---------------------------------------------------------------------------
# Alignment pool
# ---------------------------------------------------------------------------

class _AlignmentPool:
    """Sorted pool of alignment pairs. pop() always yields the highest-measure pair."""

    def __init__(self, alignments: list[Alignment]) -> None:
        self._sorted: list[Alignment] = sorted(
            alignments, key=lambda a: (a.measure, a.entity1, a.entity2)
        )

    def pop(self) -> Alignment:
        return self._sorted.pop()

    def is_empty(self) -> bool:
        return not self._sorted


# ---------------------------------------------------------------------------
# Environment builder
# ---------------------------------------------------------------------------

def _describe(
    env: MergeEnvironment, side: Side, node: URIRef, source: Graph, is_wk: Callable[[URIRef], bool]
) -> None:
    """Make *env* the one environment that describes *node*: move its description
    from *source* and queue its neighbours, with their descriptions as context."""
    move_description(node, source, side.interior)
    side.described.add(node)
    for triple in list(side.context.triples((node, None, None))):
        side.context.remove(triple)
    neighbours = {*side.full.objects(node), *side.full.subjects(None, node)}
    for neighbour in sorted(n for n in neighbours if isinstance(n, URIRef)):
        if neighbour not in side.seen and neighbour not in side.described and not is_wk(neighbour):
            side.seen.add(neighbour)
            side.queue.append(neighbour)
            side.full.cbd(neighbour, target_graph=side.context)


def _expand_one(
    env: MergeEnvironment,
    side: Side,
    source: Graph,
    taken: set[URIRef],
    is_wk: Callable[[URIRef], bool],
) -> URIRef | None:
    """Describe the next queued neighbour that has a description, is not described by
    any environment yet and fits.  Others leave the queue: taken nodes stay taken and room only shrinks.

    Returns the node, or None if the queue is exhausted.
    """
    room = env.room()
    while side.queue:
        node = side.queue.popleft()
        if node in taken or (node, None, None) not in source:
            continue
        if len(entity_to_string(node, source, env.ns_to_code, {})) > room:
            continue
        taken.add(node)
        _describe(env, side, node, source, is_wk)
        return node
    return None


# ---------------------------------------------------------------------------
# Module
# ---------------------------------------------------------------------------

class ExtractEnvironmentsModule:
    def __init__(self, config: MergeEnvironmentConfig) -> None:
        self.config = config

    def extract(
        self,
        onto_1: Graph,
        onto_2: Graph,
        alignments: list[Alignment],
        code_to_ns: dict[str, str],
        ns_to_code: dict[str, str],
        well_known_codes: frozenset[str],
    ) -> tuple[list[MergeEnvironment], Graph, Graph]:
        """Phase 1: one MergeEnvironment per alignment pair, describing its two seeds.

        A seed shared by several pairs is described by the first of them; the others
        see it as context.

        Returns:
            (environments, leftover_1, leftover_2)
        """
        def is_wk(u: URIRef) -> bool:
            return ns_to_code.get(namespace_of(str(u))) in well_known_codes

        source_1, source_2 = Graph() + onto_1, Graph() + onto_2
        pool = _AlignmentPool(alignments)
        environments: list[MergeEnvironment] = []
        taken: set[URIRef] = set()

        log.info(
            "Starting extraction: %d alignment pairs  (max environment size: %d chars)",
            len(alignments), self.config.max_chars,
        )

        while not pool.is_empty():
            al = pool.pop()
            env = MergeEnvironment(
                Side(onto_1), Side(onto_2), [al], ns_to_code, code_to_ns, self.config.max_chars
            )
            for side, source, uri in (
                (env.side_1, source_1, al.entity1), (env.side_2, source_2, al.entity2)
            ):
                seed = URIRef(uri)
                if seed in taken:
                    side.seen.add(seed)
                    side.full.cbd(seed, target_graph=side.context)
                else:
                    taken.add(seed)
                    _describe(env, side, seed, source, is_wk)
            log.info(
                "env #%d  seed: %s ↔ %s  measure=%.3f  |  onto1: %d triples  onto2: %d triples",
                len(environments), local_name(al.entity1), local_name(al.entity2), al.measure,
                len(env.onto_1), len(env.onto_2),
            )
            environments.append(env)

        log.info(
            "Extraction done: %d environments"
            "  |  onto1=%d triples  onto2=%d triples remaining (no alignment → pass-through)",
            len(environments), len(source_1), len(source_2),
        )
        return environments, source_1, source_2

    def expand_extracted(
        self,
        environments: list[MergeEnvironment],
        source_1: Graph,
        source_2: Graph,
        ns_to_code: dict[str, str],
        well_known_codes: frozenset[str],
    ) -> None:
        """Phase 2: environments take turns describing one more neighbour per side.

        An environment leaves the rotation when nothing in its queues can be added:
        every neighbour is described elsewhere or does not fit.

        Modifies *environments*, *source_1*, and *source_2* in-place.
        """
        def is_wk(u: URIRef) -> bool:
            return ns_to_code.get(namespace_of(str(u))) in well_known_codes

        taken = {
            node
            for env in environments
            for side in (env.side_1, env.side_2)
            for node in side.described
        }
        active = list(enumerate(environments))
        log.info(
            "Starting border expansion: %d environments  |  %d nodes described",
            len(active), len(taken),
        )

        round_num = 0
        while active:
            round_num += 1
            still_active = []
            for idx, env in active:
                added = [
                    _expand_one(env, side, source, taken, is_wk)
                    for side, source in ((env.side_1, source_1), (env.side_2, source_2))
                ]
                if any(added):
                    still_active.append((idx, env))
                    log.info(
                        "env #%d  round %d  |  onto_1 <- %s  |  onto_2 <- %s", idx, round_num,
                        *(local_name(str(node)) if node else "-" for node in added),
                    )
            active = still_active

        log.info("Expansion done after %d rounds", round_num)
        log.info(
            "source after expansion  |  source_1=%d triples  source_2=%d triples",
            len(source_1), len(source_2),
        )

        for idx, env in enumerate(environments):
            log.info(
                "env #%d  summary  |  onto_1: %d triples, %d described  |  onto_2: %d triples, %d described",
                idx, len(env.onto_1), len(env.side_1.described),
                len(env.onto_2), len(env.side_2.described),
            )
