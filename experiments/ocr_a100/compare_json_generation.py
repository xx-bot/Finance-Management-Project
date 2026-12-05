"""Compare JSON decoding and prompt changes on a saved adapter's validation receipts."""

import argparse
from pathlib import Path

from experiments.ocr_a100.receipt_data import fingerprint, prepare_vlm_rows, read_json, rgb_image, write_json
from experiments.ocr_a100.receipt_schema import REVISED_RECEIPT_PROMPT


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


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("adapter", type=Path, help="Path to the saved best/ adapter directory.")
    parser.add_argument("--limit", type=int, default=5, help="Receipts per dataset. Use 0 for the saved validation sample.")
    parser.add_argument("--dataset", choices=("sroie", "cord", "both"), default="both")
    parser.add_argument("--output", type=Path, help="New directory for comparison reports.")
    parser.add_argument("--device", choices=("cuda", "cpu"), default="cuda")
    args = parser.parse_args(argv)
    if args.limit < 0:
        parser.error("--limit must be nonnegative")

    run = args.adapter.parent
    output = args.output or run / "json_comparison"
    if output.exists():
        parser.error(f"Choose a new --output directory. Already exists: {output}")
    root = Path(__file__).resolve().parents[2]
    datasets = ("sroie", "cord") if args.dataset == "both" else (args.dataset,)
    selected = validation_examples(run, root, datasets, args.limit)
    if not selected:
        raise ValueError("The saved validation report has no receipts for the selected dataset.")

    import torch
    from experiments.ocr_a100.vlm import load_saved_adapter

    print(f"Loading {args.adapter} for {len(selected)} validation receipts on {args.device}", flush=True)
    model, pipeline = load_saved_adapter(args.adapter, args.device)
    output.mkdir(parents=True, exist_ok=False)
    metrics = {}
    with torch.autocast(args.device, dtype=torch.bfloat16):
        metrics["baseline"] = pipeline.evaluate(model, selected, output, "baseline", constrained=False)
        metrics["grammar_only"] = pipeline.evaluate(model, selected, output, "grammar_only")
        metrics["grammar_and_prompt"] = pipeline.evaluate(
            model, selected, output, "grammar_and_prompt", question=REVISED_RECEIPT_PROMPT,
        )
    write_json(output / "comparison.json", {
        "adapter": str(args.adapter.resolve()), "metrics": metrics,
        "receipts": [{"dataset": row["dataset"], "id": row["id"]} for row in selected],
    })
    print(f"Reports saved to {output}", flush=True)


if __name__ == "__main__":
    main()
