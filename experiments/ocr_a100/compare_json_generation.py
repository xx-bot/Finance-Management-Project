"""Evaluate JSON decoding and prompts on a saved receipt adapter."""

import argparse
from pathlib import Path

from experiments.ocr_a100.receipt_data import fingerprint, prepare_vlm_rows, read_json, rgb_image, write_json
from experiments.ocr_a100.receipt_schema import PROMPT_VARIANTS, REVISED_RECEIPT_PROMPT


def validation_examples(run, root, datasets, limit):
    saved = read_json(run / "validation_best.json")["predictions"]
    manifest = read_json(run / "split_manifest.json")["validation"]
    hashes = {(row["dataset"], row["id"]): row["hash"] for row in manifest}
    sroie = root / "dataset/SROIE2019"
    cord_cache = root / "outputs/ocr_a100/cord_images"
    selected = []
    for dataset in datasets:
        group = [row for row in saved if row["dataset"] == dataset]
        for record in group[:limit or None]:
            key = dataset, record["id"]
            signature = hashes.get(key)
            if signature is None:
                raise ValueError(f"Receipt missing from the saved validation split: {key}")
            image = (sroie / "train/img" / f"{record['id']}.jpg" if dataset == "sroie"
                     else cord_cache / f"{signature}.png")
            selected.append({"dataset": dataset, "id": record["id"], "target": record["target"],
                             "image": image, "hash": signature})
    if any(row["dataset"] == "cord" and not row["image"].is_file() for row in selected):
        print("Preparing missing CORD images", flush=True)
        prepare_vlm_rows(
            sroie, root / "model/smolvlm-cord-items-lora/dataset_manifest.json", cord_cache,
            read_json(run / "training_summary.json")["seed"],
        )
    for row in selected:
        if fingerprint(rgb_image(row["image"])) != row["hash"]:
            raise ValueError(f"Image differs from the saved validation split: {row['image']}")
    return selected


def test_examples(run, root, datasets, limit):
    saved = read_json(run / "split_manifest.json")["test"]
    seed = read_json(run / "training_summary.json")["seed"]
    rows, _ = prepare_vlm_rows(
        root / "dataset/SROIE2019",
        root / "model/smolvlm-cord-items-lora/dataset_manifest.json",
        root / "outputs/ocr_a100/cord_images",
        seed,
        include_test=True,
    )
    fields = ("dataset", "id", "hash", "revision")
    prepared = {tuple(row.get(field) for field in fields): row for row in rows["test"]}
    selected = []
    for dataset in datasets:
        expected = [tuple(row.get(field) for field in fields) for row in saved if row["dataset"] == dataset]
        actual = {key for key in prepared if key[0] == dataset}
        if not expected or set(expected) != actual or len(set(expected)) != len(expected):
            raise ValueError(f"The prepared {dataset} test split differs from the adapter's saved split.")
        selected.extend(prepared[key] for key in expected[:limit or None])
    return selected


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("adapter", type=Path, help="Path to the saved best/ adapter directory.")
    parser.add_argument("--split", choices=("validation", "test"), default="validation")
    parser.add_argument("--limit", type=int,
                        help="Receipts per dataset. Defaults to 5 on validation and all on test. Use 0 for all.")
    parser.add_argument("--dataset", choices=("sroie", "cord", "both"), default="both")
    parser.add_argument("--output", type=Path, help="New directory for comparison reports.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--retry-only", action="store_true", help="Run constrained decoding with one retry on invalid output.")
    mode.add_argument("--grammar-and-prompt-only", action="store_true",
                      help="Run only constrained decoding with the revised prompt, without a retry.")
    parser.add_argument("--prompt", choices=tuple(PROMPT_VARIANTS),
                        help="Primary prompt for --retry-only. Defaults to the prompt saved with the adapter.")
    parser.add_argument("--device", choices=("cuda", "cpu"), default="cuda")
    args = parser.parse_args(argv)
    limit = args.limit if args.limit is not None else (0 if args.split == "test" else 5)
    if limit < 0:
        parser.error("--limit must be nonnegative")
    if args.prompt and not args.retry_only:
        parser.error("--prompt requires --retry-only")

    run = args.adapter.parent
    output_name = "json_comparison"
    if args.retry_only:
        output_name = "json_retry"
    elif args.grammar_and_prompt_only:
        output_name = "json_grammar_and_prompt"
    if args.split == "test":
        output_name += "_test"
    output = args.output or run / output_name
    if output.exists():
        parser.error(f"Choose a new --output directory. Already exists: {output}")
    root = Path(__file__).resolve().parents[2]
    datasets = ("sroie", "cord") if args.dataset == "both" else (args.dataset,)
    print(f"Preparing {args.split} receipts from {', '.join(datasets)}", flush=True)
    select = test_examples if args.split == "test" else validation_examples
    selected = select(run, root, datasets, limit)
    if not selected:
        raise ValueError(f"No {args.split} receipts found for the selected datasets.")

    import torch
    from experiments.ocr_a100.vlm import load_saved_adapter

    print(f"Loading {args.adapter} for {len(selected)} {args.split} receipts on {args.device}", flush=True)
    model, pipeline = load_saved_adapter(args.adapter, args.device)
    output.mkdir(parents=True, exist_ok=False)
    metrics = {}
    with torch.autocast(args.device, dtype=torch.bfloat16):
        if args.retry_only:
            metrics["grammar_with_retry"] = pipeline.evaluate(
                model, selected, output, "grammar_with_retry", question=PROMPT_VARIANTS.get(args.prompt),
            )
        else:
            if not args.grammar_and_prompt_only:
                metrics["baseline"] = pipeline.evaluate(model, selected, output, "baseline", constrained=False)
                metrics["grammar_only"] = pipeline.evaluate(
                    model, selected, output, "grammar_only", retry_on_invalid=False,
                )
            metrics["grammar_and_prompt"] = pipeline.evaluate(
                model, selected, output, "grammar_and_prompt",
                question=REVISED_RECEIPT_PROMPT, retry_on_invalid=False,
            )
    write_json(output / "comparison.json", {
        "adapter": str(args.adapter.resolve()), "split": args.split, "metrics": metrics,
        "receipts": [{"dataset": row["dataset"], "id": row["id"]} for row in selected],
    })
    print(f"Reports saved to {output}", flush=True)


if __name__ == "__main__":
    main()
