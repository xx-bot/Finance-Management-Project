"""Receipt JSON fine-tuning for the supported document VLM checkpoints."""

from dataclasses import dataclass
import json
from pathlib import Path
import time

import torch
from torch.nn import functional as F

from experiments.ocr_a100.receipt_data import prepared_image, score_receipts, write_json
from experiments.ocr_a100.receipt_schema import RECEIPT_PROMPT, SCHEMA_VERSION, supervised_answer


@dataclass(frozen=True)
class ModelSpec:
    repo: str
    revision: str
    implementation: str
    subfolder: str = ""


MODELS = {
    "lighton": ModelSpec("lightonai/LightOnOCR-2-1B-base", "c1bc8eb6625be7b34178ff53481b242f7b8ffcb8", "lighton"),
    "lighton_flagship": ModelSpec("lightonai/LightOnOCR-2-1B", "be7c41313c30e940fe5571de59e5fabc779e00c8", "lighton"),
    "hunyuan_1_0": ModelSpec("tencent/HunyuanOCR", "47644ecc4fc854efa4f505155158831f36773ee4", "hunyuan", "v1.0"),
    "hunyuan_1_5": ModelSpec("tencent/HunyuanOCR", "47644ecc4fc854efa4f505155158831f36773ee4", "hunyuan"),
    "ocria_1": ModelSpec("llamaindex/OCRia-1", "489f5fa8f63858545368b9aff44256bbea6e46bc", "qwen"),
}


def snapshot(spec, weights=True):
    from huggingface_hub import snapshot_download

    prefix = f"{spec.subfolder}/" if spec.subfolder else ""
    config_files = ["config.json", "generation_config.json", "chat_template.jinja", "processor_config.json",
                    "preprocessor_config.json", "video_preprocessor_config.json", "tokenizer.json",
                    "tokenizer_config.json", "added_tokens.json", "special_tokens_map.json",
                    "merges.txt", "vocab.json"]
    if weights:
        config_files += ["model.safetensors", "model.safetensors.index.json", "model-*-of-*.safetensors"]
    root = snapshot_download(spec.repo, revision=spec.revision, allow_patterns=[prefix + name for name in config_files])
    return Path(root) / spec.subfolder


def load_model(model_name, edge, seed=42):
    from peft import LoraConfig, get_peft_model
    from transformers import (AutoProcessor, HunYuanVLForConditionalGeneration,
                              LightOnOcrForConditionalGeneration, LightOnOcrProcessor,
                              Qwen3_5ForConditionalGeneration)

    spec = MODELS[model_name]
    local = snapshot(spec)
    model_class = {"lighton": LightOnOcrForConditionalGeneration, "hunyuan": HunYuanVLForConditionalGeneration,
                   "qwen": Qwen3_5ForConditionalGeneration}[spec.implementation]
    processor_class = LightOnOcrProcessor if spec.implementation == "lighton" else AutoProcessor
    processor_options = {"fix_mistral_regex": True} if spec.implementation == "lighton" else {}
    processor = processor_class.from_pretrained(local, **processor_options)
    base, loading = model_class.from_pretrained(local, dtype=torch.bfloat16, attn_implementation="sdpa",
                                                output_loading_info=True)
    missing = set(loading.get("missing_keys", ()))
    if base.get_output_embeddings().weight is base.get_input_embeddings().weight:
        missing.discard("lm_head.weight")
    unexpected = set(loading.get("unexpected_keys", ()))
    if missing or unexpected or loading.get("mismatched_keys") or loading.get("error_msgs"):
        raise RuntimeError(f"Incomplete checkpoint load for {model_name}: {loading}")
    base.to("cuda")
    base.config.use_cache = False
    base.gradient_checkpointing_enable(gradient_checkpointing_kwargs={"use_reentrant": False})
    projections = {"q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj",
                   "gate_and_up_proj", "gate_up_proj"}
    targets = [name for name, module in base.named_modules() if isinstance(module, torch.nn.Linear)
               and ".language_model." in name and name.rsplit(".", 1)[-1] in projections]
    if not targets:
        raise RuntimeError(f"No language-decoder projection layers matched {model_class.__name__}.")
    torch.manual_seed(seed)
    model = get_peft_model(base, LoraConfig(r=16, lora_alpha=32, lora_dropout=0.05,
                                            target_modules=targets, bias="none"))
    model.print_trainable_parameters()
    return model, VLMReceipt(processor, model_name, edge)


class VLMReceipt:
    def __init__(self, processor, model_name, edge):
        self.processor = processor
        self.model_name = model_name
        self.edge = edge
        self.max_tokens = 1536

    def render(self, messages, generation):
        template_options = {"enable_thinking": False} if MODELS[self.model_name].implementation == "qwen" else {}
        return self.processor.apply_chat_template(messages, tokenize=False, add_generation_prompt=generation,
                                                  **template_options)

    def encode_text(self, text, image):
        return self.processor(text=[text], images=[image], add_special_tokens=False, return_tensors="pt")

    @staticmethod
    def messages():
        return [{"role": "user", "content": [{"type": "image"}, {"type": "text", "text": RECEIPT_PROMPT}]}]

    def encode(self, row, rng=None):
        image = prepared_image(row, self.edge, rng)
        messages = self.messages()
        prompt_text = self.render(messages, True)
        answer, ignored = supervised_answer(row["target"], row["dataset"])
        full_text = self.render(messages + [{"role": "assistant", "content": answer}], False)
        if not full_text.startswith(prompt_text + answer):
            raise ValueError(f"Chat template changed the answer prefix for {self.model_name}: {row['id']}")
        prompt = self.encode_text(prompt_text, image)
        full = self.encode_text(full_text, image)
        ids = full["input_ids"]
        start = prompt["input_ids"].shape[1]
        if not torch.equal(ids[:, :start], prompt["input_ids"]):
            raise ValueError(f"Prompt is not a token prefix of the training conversation for {self.model_name}: {row['id']}")
        targets = ids[:, start:].clone()
        if not 0 < targets.shape[1] <= 3072 or ids.shape[1] > 8192:
            raise ValueError(f"Token budget exceeded on {row['id']}: sequence={ids.shape[1]}, answer={targets.shape[1]}")
        suffix = self.processor.tokenizer(full_text[len(prompt_text):], add_special_tokens=False,
                                          return_offsets_mapping=True)
        if targets[0].tolist() != suffix["input_ids"]:
            raise ValueError(f"Cannot align answer offsets for {self.model_name}: {row['id']}")
        for index, (left, right) in enumerate(suffix["offset_mapping"]):
            if any(left < stop and right > start for start, stop in ignored):
                targets[0, index] = -100
        count = int((targets != -100).sum())
        if not count:
            raise ValueError(f"No supervised answer tokens for {row['id']}")
        full["supervised_targets"] = targets
        return dict(full), count

    @staticmethod
    def loss(model, batch):
        targets = batch["supervised_targets"].to("cuda")
        inputs = {key: value.to("cuda") for key, value in batch.items() if key != "supervised_targets"}
        output = model(**inputs, use_cache=False, logits_to_keep=targets.shape[1] + 1)
        logits = output.logits[:, :-1, :]
        if logits.shape[1] != targets.shape[1]:
            raise RuntimeError("The model did not return the requested answer logits.")
        return F.cross_entropy(logits.reshape(-1, logits.shape[-1]).float(), targets.reshape(-1))

    @torch.no_grad()
    def evaluate(self, model, rows, output, name):
        from transformers import StoppingCriteria
        tokenizer = self.processor.tokenizer

        class CompleteObject(StoppingCriteria):
            def __init__(self, prompt_length):
                self.start = prompt_length
            def __call__(self, ids, scores, **kwargs):
                last_token = tokenizer.decode(ids[0, -1:].tolist())
                if "}" in last_token:
                    try:
                        return isinstance(json.loads(tokenizer.decode(ids[0, self.start:].tolist(), skip_special_tokens=True)), dict)
                    except json.JSONDecodeError:
                        pass
                return False

        model.eval()
        predictions = []
        for row in rows:
            image = prepared_image(row, self.edge)
            inputs = self.encode_text(self.render(self.messages(), True), image).to("cuda")
            start = inputs["input_ids"].shape[1]
            began = time.perf_counter()
            generated = model.generate(**inputs, max_new_tokens=self.max_tokens,
                                       do_sample=False, use_cache=True, stopping_criteria=[CompleteObject(start)])
            text = tokenizer.decode(generated[0, start:].tolist(), skip_special_tokens=True,
                                    clean_up_tokenization_spaces=False).strip()
            try:
                prediction = json.loads(text)
            except json.JSONDecodeError:
                prediction = None
            predictions.append({"dataset": row["dataset"], "id": row["id"], "target": row["target"],
                                "prediction": prediction, "raw_text": text, "latency_seconds": time.perf_counter() - began})
        metrics = score_receipts(predictions)
        write_json(output / f"{name}.json", {"metrics": metrics, "predictions": predictions})
        print(name, metrics, flush=True)

    def save_best(self, model, output):
        spec = MODELS[self.model_name]
        model.save_pretrained(output)
        self.processor.save_pretrained(output)
        write_json(output / "receipt_config.json", {"model": self.model_name, "repo": spec.repo,
                    "revision": spec.revision, "subfolder": spec.subfolder, "image_longest_edge": self.edge,
                    "schema_version": SCHEMA_VERSION, "question": RECEIPT_PROMPT, "max_new_tokens": self.max_tokens})

    @staticmethod
    def restore_best(model, output):
        from peft import set_peft_model_state_dict
        from safetensors.torch import load_file
        set_peft_model_state_dict(model, load_file(output / "adapter_model.safetensors"))
