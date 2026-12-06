"""Single-GPU supervised training shared by the receipt experiment notebooks."""

import math
import random
from collections import Counter
from contextlib import nullcontext

import torch

from experiments.ocr_a100.receipt_data import SPLITS, sample_rows, write_json


def require_a100():
    if not torch.cuda.is_available() or not torch.cuda.is_bf16_supported():
        raise RuntimeError("Select a CUDA notebook kernel with BF16 support, such as the A100.")
    print("GPU", torch.cuda.get_device_name(0), flush=True)


def run_training(model, rows, output, encode, loss, save_best, restore_best, evaluate, *,
                 seed=42, smoke=True, augment=False, epochs=3, accumulation=8, lr=1e-4,
                 val_limit=0, report_limit=24, evaluate_test=False, bf16=True):
    """Use one receipt per forward pass and weight each optimizer step by target tokens."""
    require_a100()
    if not rows["train"] or not rows["validation"] or min(epochs, accumulation) < 1 or lr <= 0:
        raise ValueError("Training and validation rows, positive epochs, LR and accumulation are required.")
    output.mkdir(parents=True, exist_ok=False)
    write_json(output / "split_manifest.json", {split: [
        {key: row[key] for key in ("dataset", "id", "hash", "revision") if key in row}
        for row in rows[split]
    ] for split in SPLITS})
    counts = {split: dict(Counter(row["dataset"] for row in rows[split])) for split in SPLITS}
    print("Split sizes", counts, flush=True)

    shuffle_rng = random.Random(seed)
    # Image augmentation should leave the seeded training order unchanged.
    image_rng = random.Random(seed + 1) if augment else None
    train = list(rows["train"])
    val_rows = sample_rows(rows["validation"], 3 if smoke else val_limit, seed)
    report_rows = sample_rows(rows["validation"], 2 if smoke else report_limit, seed)
    max_steps = 5 if smoke else math.ceil(len(train) / accumulation) * epochs
    warmup = min(30, max(1, int(max_steps * 0.05)))
    trainable = [parameter for parameter in model.parameters() if parameter.requires_grad]
    if not trainable:
        raise RuntimeError("No trainable weights were selected.")
    optimizer = torch.optim.AdamW(trainable, lr=lr, weight_decay=0.01)

    def schedule(step):
        if step < warmup:
            return (step + 1) / warmup
        return 0.1 + 0.9 * (1 + math.cos(math.pi * (step - warmup) / max(1, max_steps - warmup))) / 2

    scheduler = torch.optim.lr_scheduler.LambdaLR(optimizer, schedule)

    def autocast():
        return torch.autocast("cuda", dtype=torch.bfloat16) if bf16 else nullcontext()

    @torch.no_grad()
    def validate():
        model.eval()
        weighted_loss = tokens = 0
        for row in val_rows:
            batch, count = encode(row, None)
            with autocast():
                value = loss(model, batch)
            weighted_loss += float(value) * count
            tokens += count
        return weighted_loss / tokens

    if evaluate:
        with autocast():
            evaluate(model, report_rows, output, "validation_base")

    step = 0
    best = math.inf
    log = []
    for epoch in range(1, epochs + 1):
        shuffle_rng.shuffle(train)
        model.train()
        for start in range(0, len(train), accumulation):
            group = [encode(row, image_rng) for row in train[start:start + accumulation]]
            group_tokens = sum(count for _, count in group)
            optimizer.zero_grad(set_to_none=True)
            mean = 0
            for batch, count in group:
                with autocast():
                    error = loss(model, batch)
                if not torch.isfinite(error):
                    raise RuntimeError(f"Non-finite training loss at optimizer step {step + 1}")
                weighted = error * (count / group_tokens)
                weighted.backward()
                mean += float(weighted.detach())
            torch.nn.utils.clip_grad_norm_(trainable, 1.0)
            optimizer.step()
            scheduler.step()
            step += 1
            log.append({"epoch": epoch, "step": step, "train_loss": mean})
            if step == 1 or step % 10 == 0 or step == max_steps:
                print(f"Epoch {epoch}, optimizer step {step}/{max_steps}, loss {mean:.4f}", flush=True)
            if step == max_steps:
                break

        val_loss = validate()
        if not math.isfinite(val_loss):
            raise RuntimeError(f"Non-finite validation loss after step {step}")
        log.append({"epoch": epoch, "step": step, "validation_loss": val_loss})
        write_json(output / "training_log.json", log)
        print(f"Validation token loss after step {step}: {val_loss:.4f}", flush=True)
        if val_loss < best:
            best = val_loss
            save_best(model, output / "best")
            write_json(output / "training_summary.json", {
                "best_step": step, "validation_loss": best, "smoke_test": smoke, "split_counts": counts,
                "validation_loss_sample": len(val_rows), "augment": augment, "seed": seed,
            })
        if step == max_steps:
            break

    if evaluate:
        restore_best(model, output / "best")
        with autocast():
            evaluate(model, report_rows, output, "validation_best")
            if evaluate_test and not smoke:
                evaluate(model, rows["test"], output, "test_best")
