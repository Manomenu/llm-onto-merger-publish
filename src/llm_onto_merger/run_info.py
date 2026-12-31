"""Record what a result was made from, so its measures can be recomputed later."""

import hashlib
import subprocess
from pathlib import Path

from pydantic import BaseModel

from .load_arguments import LoadedArguments
from .settings import settings


class RunInfo(BaseModel):
    code_version: str  # commit, with "-dirty" when the code had uncommitted changes
    arguments: LoadedArguments
    backend_model: str
    openrouter_provider: str
    input_sha256: dict[str, str]


def collect_run_info(args: LoadedArguments) -> RunInfo:
    version = subprocess.run(
        ["git", "describe", "--always", "--dirty", "--abbrev=40", "--exclude=*"],
        cwd=Path(__file__).parent, capture_output=True, text=True,
    )
    inputs = [p for p in (args.base_path, args.candidate_path, args.alignment_file) if p]
    return RunInfo(
        code_version=version.stdout.strip() or "unknown",
        arguments=args,
        backend_model=args.model
        or (settings.vllm_model if settings.use_vllm else settings.ollama_model),
        openrouter_provider=settings.openrouter_provider,
        input_sha256={p: hashlib.sha256(Path(p).read_bytes()).hexdigest() for p in inputs},
    )
