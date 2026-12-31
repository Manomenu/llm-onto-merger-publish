#!/usr/bin/env python3
"""Does an ontology contradict itself?

Runs the ELK reasoner (through ROBOT, https://robot.obolibrary.org, a separate
download that needs Java) and lists the classes that can have no instance.  Run it on
the inputs too: only contradictions that they do not have come from the merge.
ELK covers the OWL EL part of an ontology, so 0 means that it found none.

    uv run python tests/check_consistency.py --robot robot.jar a.owl b.owl out/merged_ontology.owl
"""

import argparse
import re
import subprocess
import tempfile
from pathlib import Path

from pydantic import BaseModel


class Consistency(BaseModel):
    ontology: str
    consistent: bool  # False: it has no model at all, and no class list is given
    unsatisfiable_classes: list[str]


def check(ontology: Path, robot: Path) -> Consistency:
    with tempfile.TemporaryDirectory() as directory:
        run = subprocess.run(
            ["java", "-jar", str(robot), "reason", "--reasoner", "ELK",
             "--input", str(ontology), "--output", str(Path(directory) / "reasoned.owl")],
            capture_output=True, text=True,
        )
    printed = run.stdout + run.stderr
    result = Consistency(
        ontology=str(ontology),
        consistent="ontology is inconsistent" not in printed,
        unsatisfiable_classes=sorted(re.findall(r"unsatisfiable: (\S+)", printed)),
    )
    if run.returncode and result.consistent and not result.unsatisfiable_classes:
        raise RuntimeError(f"ROBOT failed on {ontology}:\n{printed}")
    return result


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("ontologies", nargs="+", type=Path)
    parser.add_argument("--robot", required=True, type=Path, help="path to robot.jar")
    args = parser.parse_args()
    for ontology in args.ontologies:
        print(check(ontology, args.robot).model_dump_json(indent=2))


if __name__ == "__main__":
    main()
