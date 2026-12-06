"""Prepare labeled receipt splits for the A100 OCR experiments."""

import hashlib
import json
import random
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path
from tempfile import NamedTemporaryFile

from PIL import Image, ImageEnhance, ImageOps
from experiments.ocr_a100.receipt_schema import HEADER_FIELDS, ITEM_FIELDS, labeled_projection, normalized_receipt, valid_receipt

SPLITS = ("train", "validation", "test")
SROIE_FIELDS = ("company", "date", "address", "total")


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def write_json(path, value):
    path = Path(path)
    temp = path.with_suffix(".json.tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    temp.replace(path)


def rgb_image(path):
    with Image.open(path) as image:
        return ImageOps.exif_transpose(image).convert("RGB")


def fingerprint(image):
    digest = hashlib.sha256()
    digest.update(str(image.size).encode())
    digest.update(image.tobytes())
    return digest.hexdigest()


def sroie_rows(root, seed=42):
    """Split train receipts before taking crops and remove exact test leakage."""
    root = Path(root)
    groups = {}
    audit = {}
    train_hashes = set()
    for split in ("train", "test"):
        labels = sorted((root / split / "entities").glob("*.txt"))
        if not labels:
            raise FileNotFoundError(f"No SROIE labels at {root / split / 'entities'}")
        indexed = defaultdict(list)
        for label in labels:
            target = read_json(label)
            image = root / split / "img" / (label.stem + ".jpg")
            signature = fingerprint(rgb_image(image))
            if split == "train":
                train_hashes.add(signature)
            if not (isinstance(target, dict) and target.keys() == set(SROIE_FIELDS)
                    and all(isinstance(value, str) for value in target.values())):
                if split == "test":
                    raise ValueError(f"Invalid SROIE test annotation: {label}")
                audit.setdefault("train_invalid_labels", []).append(label.name)
                continue
            indexed[signature].append({
                "dataset": "sroie", "id": label.stem, "image": str(image.resolve()), "hash": signature,
                "boxes": str((root / split / "box" / label.name).resolve()), "target": target,
            })
        groups[split] = indexed
        audit[f"{split}_original"] = len(labels)
    overlap = train_hashes & groups["test"].keys()
    audit["test_training_overlap"] = sum(len(groups["test"][key]) for key in overlap)
    clean = defaultdict(list)
    for split, indexed in groups.items():
        for signature, aliases in indexed.items():
            if split == "test" and signature in overlap:
                continue
            if any(row["target"] != aliases[0]["target"] for row in aliases):
                audit[f"{split}_conflicting_labels"] = audit.get(f"{split}_conflicting_labels", 0) + len(aliases)
                continue
            clean[split].append(aliases[0])
            audit[f"{split}_redundant_copies"] = audit.get(f"{split}_redundant_copies", 0) + len(aliases) - 1
    train = clean["train"]
    if len(train) < 2 or not clean["test"]:
        raise ValueError("Need at least two unique training receipts and one eligible SROIE test receipt.")
    random.Random(seed).shuffle(train)
    val_count = max(1, round(len(train) * 0.1))
    rows = {"train": train[val_count:], "validation": train[:val_count], "test": clean["test"]}
    return rows, audit


def cord_rows(manifest_path, cache, include_test=False):
    """Use the exact CORD image hashes and labels recorded by the SmolVLM run."""
    from datasets import Image as DatasetImage, load_dataset

    cache = Path(cache)
    cache.mkdir(parents=True, exist_ok=True)
    manifest = read_json(manifest_path)
    rows = {split: [] for split in SPLITS}
    records = manifest["records"]
    signatures = [row["image_sha256"] for row in records]
    if len(signatures) != len(set(signatures)):
        raise ValueError("CORD manifest repeats image hashes across its records.")
    datasets = {}
    for record in records:
        split = record["split"]
        revision = manifest["datasets"][record["dataset_id"]]
        signature = record["image_sha256"]
        path = cache / f"{signature}.png"
        if split != "test" or include_test:
            if path.is_file():
                image = rgb_image(path)
            else:
                source = record["dataset_id"], revision, record["source_split"]
                if source not in datasets:
                    repo, rev, original_split = source
                    print(f"Loading {repo} {original_split} at {rev[:10]}", flush=True)
                    table = load_dataset(repo, revision=rev, split=original_split,
                                         data_files={original_split: f"data/{original_split}-*.parquet"})
                    datasets[source] = table.cast_column("image", DatasetImage())
                image = ImageOps.exif_transpose(datasets[source][record["index"]]["image"]).convert("RGB")
            if fingerprint(image) != signature:
                raise ValueError(f"CORD image differs from training manifest: {signature}")
            if not path.is_file():
                # Parallel notebooks may prepare the same image. Publish only complete PNG files.
                with NamedTemporaryFile(dir=cache, suffix=".png.tmp", delete=False) as staging:
                    temporary = Path(staging.name)
                try:
                    image.save(temporary, format="PNG")
                    temporary.replace(path)
                finally:
                    temporary.unlink(missing_ok=True)
        rows[split].append({"dataset": "cord", "id": signature, "hash": signature,
                            "image": str(path.resolve()), "target": record["target"], "revision": revision})
    return rows


def prepare_vlm_rows(sroie_root, cord_manifest, cache, seed, include_test=False):
    sroie, audit = sroie_rows(sroie_root, seed)
    cord = cord_rows(cord_manifest, cache, include_test)
    sroie_hashes = {row["hash"] for split in SPLITS for row in sroie[split]}
    cord_hashes = {row["hash"] for split in SPLITS for row in cord[split]}
    if sroie_hashes & cord_hashes:
        raise ValueError("SROIE and CORD share exact images. Resolve cross-dataset duplicates before mixing them.")
    rows = {split: [] for split in SPLITS}
    for split in SPLITS:
        for row in sroie[split] + cord[split]:
            target = normalized_receipt(row["target"])
            if row["dataset"] == "cord" and (not valid_receipt(target) or target["items"] is None):
                raise ValueError(f"Invalid CORD item annotation for {row['id']}")
            rows[split].append({**row, "target": target})
    return rows, audit


def sample_rows(rows, limit, seed):
    """Use a reproducible limit per dataset."""
    if limit < 0:
        raise ValueError("The sample limit must be nonnegative.")
    groups = defaultdict(list)
    for row in rows:
        groups[row["dataset"]].append(row)
    rng = random.Random(seed)
    return [row for group in groups.values()
            for row in (rng.sample(group, limit) if 0 < limit < len(group) else group)]


def prepared_image(row, edge, rng=None):
    image = rgb_image(row["image"])
    if rng is not None and rng.random() < 0.3:
        image = ImageEnhance.Brightness(image).enhance(rng.uniform(0.85, 1.15))
        image = ImageEnhance.Contrast(image).enhance(rng.uniform(0.88, 1.12))
    if edge:
        image.thumbnail((edge, edge), Image.Resampling.LANCZOS)
    return image


def text_lines(row):
    boxes = Path(row["boxes"])
    lines = []
    try:
        content = boxes.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:
        content = boxes.read_text(encoding="gb18030")
    for text in content.splitlines():
        if not text.strip():
            continue
        fields = text.split(",", 8)
        if len(fields) != 9:
            raise ValueError(f"Bad polygon row in {boxes}: {text!r}")
        points = [int(value.strip()) for value in fields[:8]]
        label = fields[8].strip()
        if label and label != "###":
            lines.append((points, label))
    return lines


def normalize(text):
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def item_signatures(result):
    items = result.get("items", []) if isinstance(result, dict) else []
    if not isinstance(items, list):
        return Counter()
    counts = Counter()
    for item in items:
        if not isinstance(item, dict):
            counts[("invalid_item",)] += 1
            continue
        values = [item.get(key) for key in ITEM_FIELDS[:-1]]
        counts[tuple(normalize(value) if isinstance(value, str) else
                     None if value is None else ("invalid_value", repr(value)) for value in values)] += 1
    return counts


def score_receipts(records):
    groups = defaultdict(list)
    for record in records:
        groups[record["dataset"]].append(record)
    report = {}
    for dataset, group in groups.items():
        size = len(group)
        matched = Counter()
        item_gold = item_predicted = item_matched = total_labels = 0
        for record in group:
            prediction = record["prediction"]
            reference = record["target"]
            schema_valid = valid_receipt(prediction)
            matched["valid_schema"] += schema_valid
            known_reference = labeled_projection(reference, dataset)
            known_prediction = labeled_projection(prediction, dataset) if schema_valid else None
            matched["exact_receipt"] += known_prediction == known_reference
            fields = prediction if isinstance(prediction, dict) else {}
            target_total, total = reference["total"], fields.get("total")
            if isinstance(target_total, str):
                total_labels += 1
                matched["total"] += isinstance(total, str) and total.strip() == target_total.strip()
            if dataset == "sroie":
                for key in HEADER_FIELDS:
                    value = fields.get(key)
                    matched[key] += isinstance(value, str) and normalize(value) == normalize(reference[key])
            else:
                expected, found = item_signatures(reference), item_signatures(prediction)
                item_gold += expected.total()
                item_predicted += found.total()
                item_matched += (expected & found).total()
        row = {
            "receipts": size, "schema_valid_rate": matched["valid_schema"] / size,
            "annotated_fields_exact_match": matched["exact_receipt"] / size,
            "total_labeled": total_labels,
            "total_accuracy": matched["total"] / total_labels if total_labels else None,
        }
        if dataset == "sroie":
            row["header_accuracy"] = {key: matched[key] / size for key in HEADER_FIELDS}
        elif item_gold + item_predicted:
            row["item_f1"] = 2 * item_matched / (item_gold + item_predicted)
        report[dataset] = row
    return report


def text_metrics(records):
    from rapidfuzz.distance.Levenshtein import distance

    errors = characters = exact = 0
    for record in records:
        target = normalize(record["target"])
        prediction = normalize(record["prediction"])
        exact += prediction == target
        errors += distance(target, prediction)
        characters += len(target)
    return {"examples": len(records), "reference_characters": characters,
            "character_error_rate": errors / characters if characters else None,
            "exact_match_rate": exact / len(records) if records else None}
