"""Run the OCR experiment notebooks sequentially in their Conda environments."""

import argparse
import ast
import json
from pathlib import Path
import re
import subprocess

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
JOBS = {
    "lighton": ("lightonocr_training.ipynb", "vlm"),
    "hunyuan_1_5": ("hunyuanocr_training.ipynb", "vlm"),
    "hunyuan_1_0": ("hunyuanocr_training.ipynb", "vlm"),
    "ocria_1": ("ocria_1_training.ipynb", "vlm"),
    "unirec": ("unirec_training.ipynb", "unirec"),
    "nano": ("ocria_nano_evaluation.ipynb", "nano"),
}
REMAINING = ("hunyuan_1_5", "hunyuan_1_0", "ocria_1", "unirec", "nano")
EXECUTE_CELLS = """
import json
import sys

scope = {"__name__": "__main__"}
for name, source in json.load(sys.stdin):
    print(name, flush=True)
    exec(compile(source, name, "exec"), scope)
"""
GPU_CHECK = (
    "import torch, torchvision; "
    "assert torch.cuda.is_available(), 'No CUDA GPU is visible'; "
    "assert torch.cuda.is_bf16_supported(), 'BF16 is unavailable'; "
    "print(torch.cuda.get_device_name(0), flush=True)"
)
ENV_CHECKS = {
    "vlm": GPU_CHECK + "; import transformers, peft, datasets, xgrammar",
    "unirec": GPU_CHECK + "; import transformers, cv2, imgaug, rapidfuzz; "
              "assert transformers.__version__ == '4.49.0', 'UniRec requires Transformers 4.49.0'",
    "nano": "from liteparse import LiteParse, models; import rapidfuzz",
}


def notebook_cells(path, overrides):
    """Use the notebook's own cells, replacing only settings named by the queue."""
    notebook = json.loads(path.read_text(encoding="utf-8"))
    found = set()
    result = []
    for number, cell in enumerate(notebook["cells"], start=1):
        if cell["cell_type"] != "code":
            continue
        filename = f"{path.name}:cell {number}"
        source = "".join(cell["source"])
        tree = ast.parse(source, filename)
        edits = []
        for node in tree.body:
            if not (isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)):
                continue
            name = node.targets[0].id
            if name in overrides:
                if name in found:
                    raise ValueError(f"{path.name} assigns {name} more than once.")
                found.add(name)
                edits.append((node.lineno - 1, node.end_lineno, f"{name} = {overrides[name]!r}\n"))
        lines = source.splitlines(keepends=True)
        for start, stop, replacement in reversed(edits):
            lines[start:stop] = [replacement]
        result.append((filename, "".join(lines)))
    if missing := overrides.keys() - found:
        raise ValueError(f"{path.name} is missing settings: {', '.join(sorted(missing))}")
    return result


def settings(job, kind, args):
    if kind == "nano":
        return {"LIMIT": 5 if args.smoke else args.nano_limit}
    values = {"SMOKE_TEST": args.smoke, "EVALUATE_TEST": not (args.smoke or args.skip_test)}
    if kind == "vlm":
        values["MODEL"] = job
        if args.vlm_prompt:
            values["PROMPT_VARIANT"] = args.vlm_prompt
    if args.run_name:
        values["RUN_NAME"] = args.run_name
    return values


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", nargs="+", choices=tuple(JOBS), default=REMAINING)
    parser.add_argument("--vlm-env", default="receipt-vlm")
    parser.add_argument("--vlm-prompt", choices=("original", "revised"),
                        help="Override the receipt training prompt for VLM jobs.")
    parser.add_argument("--unirec-env", default="receipt-unirec")
    parser.add_argument("--nano-env", default="receipt-nano")
    parser.add_argument("--smoke", action="store_true", help="Run five training updates per model and five nano receipts.")
    parser.add_argument("--skip-test", action="store_true", help="Skip the held-out generation test for trained models.")
    parser.add_argument("--nano-limit", type=int, default=0, help="Nano test receipts. Zero runs all eligible receipts.")
    parser.add_argument("--run-name", help="Override RUN_NAME for training jobs, for example when retrying a failed job.")
    parser.add_argument("--dry-run", action="store_true", help="Validate and print the queue without launching a model.")
    args = parser.parse_args(argv)
    if args.nano_limit < 0:
        parser.error("--nano-limit must be nonnegative.")
    if args.run_name and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", args.run_name):
        parser.error("--run-name must use letters, numbers, hyphens or underscores.")
    if len(set(args.jobs)) != len(args.jobs):
        parser.error("Each job can occur once per queue.")

    queue = []
    for job in args.jobs:
        filename, kind = JOBS[job]
        environment = getattr(args, f"{kind}_env")
        overrides = settings(job, kind, args)
        cells = notebook_cells(HERE / "notebooks" / filename, overrides)
        queue.append((job, kind, environment, cells))
        print(f"{job} [{environment}] {overrides}", flush=True)
    if args.dry_run:
        return 0

    # Check every selected environment before spending GPU time. Keep jobs in a
    # healthy environment eligible if a different environment needs setup.
    environment_status = {}
    for _, kind, environment, _ in queue:
        key = kind, environment
        if key not in environment_status:
            print(f"Checking {environment} for {kind} jobs", flush=True)
            environment_status[key] = subprocess.run(
                ["conda", "run", "--no-capture-output", "-n", environment, "python", "-c", ENV_CHECKS[kind]],
                cwd=ROOT,
            ).returncode

    results = {}
    for job, kind, environment, cells in queue:
        if environment_status[kind, environment] != 0:
            results[job] = "skipped (environment check failed)"
            continue
        print(f"Starting {job}", flush=True)
        completed = subprocess.run(
            ["conda", "run", "--no-capture-output", "-n", environment, "python", "-u", "-c", EXECUTE_CELLS],
            input=json.dumps(cells),
            text=True,
            cwd=ROOT,
        )
        results[job] = "completed" if completed.returncode == 0 else f"failed (exit {completed.returncode})"
        print(f"{job} {results[job]}", flush=True)

    print("Queue results", flush=True)
    for job, status in results.items():
        print(f"  {job}: {status}", flush=True)
    return 0 if all(status == "completed" for status in results.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
