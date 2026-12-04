"""Fine-tune UniRec's native recognition decoder on labeled SROIE line crops."""

import random
import subprocess
import sys
from pathlib import Path
import time

import torch
from torch.nn import functional as F

from experiments.ocr_a100.receipt_data import prepared_image, text_lines, text_metrics, write_json

OPENOCR_REPO = "https://github.com/Topdu/OpenOCR.git"
OPENOCR_REV = "7536fe562993cd9c6f69cd24881b64e6f4ab9f30"
UNIREC_REPO = "topdu/unirec-0.1b"
UNIREC_REV = "a377e00d62c01b6544603e2a90f2cffe2a0388e1"


def openocr_checkout(cache):
    cache = Path(cache)
    path = cache / "OpenOCR"
    if not path.is_dir():
        cache.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "clone", "--filter=blob:none", "--no-checkout", OPENOCR_REPO, str(path)], check=True)
        subprocess.run(["git", "-C", str(path), "checkout", "--detach", OPENOCR_REV], check=True)
    revision = subprocess.check_output(["git", "-C", str(path), "rev-parse", "HEAD"], text=True).strip()
    if revision != OPENOCR_REV:
        raise ValueError(f"Expected OpenOCR {OPENOCR_REV} at {path}, found {revision}. Use a fresh cache directory.")
    sys.path.insert(0, str(path.resolve()))
    return path


def line_rows(receipts, train_limit=20, seed=42):
    """Expand only after assigning each parent receipt to exactly one split."""
    rng = random.Random(seed)
    rows = {}
    for split, group in receipts.items():
        expanded = []
        for receipt in group:
            lines = list(enumerate(text_lines(receipt)))
            if split == "train" and 0 < train_limit < len(lines):
                lines = sorted(rng.sample(lines, train_limit))
            for index, (polygon, label) in lines:
                expanded.append({**receipt, "id": f"{receipt['id']}:{index}", "parent_id": receipt["id"],
                                 "polygon": polygon, "target": label})
        rows[split] = expanded
    return rows


def load_unirec(cache, weights=True):
    from huggingface_hub import snapshot_download
    from transformers import AutoTokenizer
    from transformers import __version__ as transformers_version

    if transformers_version != "4.49.0":
        raise RuntimeError("Select the UniRec kernel with Transformers 4.49.0 from requirements-unirec.txt.")
    openocr_checkout(cache)
    from openrec.modeling.unirec_modeling.configuration_unirec import UniRecConfig
    from openrec.modeling.unirec_modeling.modeling_unirec import UniRecForConditionalGenerationNew
    from openrec.preprocess.resize import NaSizeResize

    files = ["*.json", "model.pth"] if weights else ["*.json"]
    local = Path(snapshot_download(UNIREC_REPO, revision=UNIREC_REV, allow_patterns=files))
    config = UniRecConfig.from_pretrained(local)
    config._attn_implementation = "eager"
    model = UniRecForConditionalGenerationNew(config)
    if weights:
        checkpoint = torch.load(local / "model.pth", map_location="cpu", weights_only=True)
        state = checkpoint.get("state_dict", checkpoint)
        del checkpoint
        state = {name.removeprefix("module."): value for name, value in state.items()}
        missing, extra = model.load_state_dict(state, strict=False)
        # M2M100 can serialize one copy of the same tied decoder vocabulary matrix.
        inherited_aliases = {"model.shared.weight", "model.decoder.embed_tokens.weight", "lm_head.weight"}
        if set(missing) - inherited_aliases or extra or inherited_aliases.issubset(missing):
            raise RuntimeError(f"UniRec weights do not match OpenOCR. Missing {missing}; unexpected {extra}")
    model.requires_grad_(False)
    for name, parameter in model.model.decoder.named_parameters():
        if name != "embed_tokens.weight":
            parameter.requires_grad_(True)
    tokenizer = AutoTokenizer.from_pretrained(local)
    processor = UniRecLines(tokenizer, NaSizeResize(max_side=[960, 1408], divided_factor=[64, 64]))
    return model, processor


class UniRecLines:
    def __init__(self, tokenizer, resize):
        self.tokenizer = tokenizer
        self.resize = resize

    def pixels(self, row, rng=None):
        image = prepared_image(row, 0, rng)
        points = row["polygon"]
        xs, ys = points[::2], points[1::2]
        left, top = max(0, min(xs) - 2), max(0, min(ys) - 2)
        right, bottom = min(image.width, max(xs) + 3), min(image.height, max(ys) + 3)
        if left >= right or top >= bottom:
            raise ValueError(f"Empty text polygon for {row['id']}")
        cropped = image.crop((left, top, right, bottom))
        return self.resize({"image": cropped})["image"].unsqueeze(0)

    def encode(self, row, rng=None):
        pieces = self.tokenizer(row["target"])["input_ids"]
        if not 0 < len(pieces) < 255:
            raise ValueError(f"Line target exceeds the 255-token budget: {row['id']}")
        decoder_ids = torch.tensor([[0, *pieces]])  # Upstream BOS 0, EOS 2
        labels = torch.tensor([[*pieces, 2]])
        return {"pixel_values": self.pixels(row, rng), "decoder_input_ids": decoder_ids, "targets": labels}, labels.numel()

    @staticmethod
    def loss(model, batch):
        model.get_encoder().eval()
        device = next(model.parameters()).device
        output = model(pixel_values=batch["pixel_values"].to(device),
                       decoder_input_ids=batch["decoder_input_ids"].to(device), use_cache=False)
        logits = output.logits
        return F.cross_entropy(logits.reshape(-1, logits.shape[-1]).float(),
                               batch["targets"].to(device).reshape(-1), label_smoothing=model.config.label_smoothing)

    @torch.no_grad()
    def evaluate(self, model, rows, output, name):
        from openrec.postprocess.unirec_postprocess import clean_special_tokens

        model.eval()
        device = next(model.parameters()).device
        predictions = []
        for row in rows:
            started = time.perf_counter()
            tokens = model.generate(pixel_values=self.pixels(row).to(device), max_new_tokens=160, do_sample=False)
            pieces = self.tokenizer.convert_ids_to_tokens(tokens[0].tolist())
            prediction = clean_special_tokens("".join(pieces))
            predictions.append({"id": row["id"], "target": row["target"], "prediction": prediction,
                                "latency_seconds": time.perf_counter() - started})
        metrics = text_metrics(predictions)
        write_json(output / f"{name}.json", {"metrics": metrics, "predictions": predictions})
        print(name, metrics, flush=True)

    def save_best(self, model, output):
        output.mkdir(parents=True, exist_ok=True)
        model.config.save_pretrained(output)
        self.tokenizer.save_pretrained(output)
        torch.save(model.state_dict(), output / "model.pth")
        write_json(output / "receipt_config.json", {"repo": UNIREC_REPO, "revision": UNIREC_REV,
                    "openocr_revision": OPENOCR_REV, "task": "cropped_line_transcription"})

    @staticmethod
    def restore_best(model, output):
        state = torch.load(output / "model.pth", map_location="cpu", weights_only=True)
        model.load_state_dict(state)
