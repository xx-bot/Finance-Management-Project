"""Receipt JSON fine-tuning for the supported document VLM checkpoints."""

from dataclasses import dataclass
import json
from pathlib import Path
import time

import torch
from torch.nn import functional as F

from experiments.ocr_a100.receipt_data import prepared_image, score_receipts, write_json
from experiments.ocr_a100.receipt_schema import (
    RECEIPT_PROMPT, REVISED_RECEIPT_PROMPT, SCHEMA_VERSION, generation_schema, parse_generated_receipt,
    supervised_answer, valid_receipt,
)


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


def load_base(model_name, device, processor_path=None):
    from transformers import (AutoProcessor, HunYuanVLForConditionalGeneration,
                              LightOnOcrForConditionalGeneration, LightOnOcrProcessor,
                              Qwen3_5ForConditionalGeneration)

    spec = MODELS[model_name]
    local = snapshot(spec)
    model_class = {"lighton": LightOnOcrForConditionalGeneration, "hunyuan": HunYuanVLForConditionalGeneration,
                   "qwen": Qwen3_5ForConditionalGeneration}[spec.implementation]
    processor_class = LightOnOcrProcessor if spec.implementation == "lighton" else AutoProcessor
    processor_options = {"fix_mistral_regex": True} if spec.implementation == "lighton" else {}
    processor = processor_class.from_pretrained(processor_path or local, **processor_options)
    base, loading = model_class.from_pretrained(local, dtype=torch.bfloat16, attn_implementation="sdpa",
                                                output_loading_info=True)
    missing = set(loading.get("missing_keys", ()))
    if base.get_output_embeddings().weight is base.get_input_embeddings().weight:
        missing.discard("lm_head.weight")
    unexpected = set(loading.get("unexpected_keys", ()))
    if missing or unexpected or loading.get("mismatched_keys") or loading.get("error_msgs"):
        raise RuntimeError(f"Incomplete checkpoint load for {model_name}: {loading}")
    return base.to(device), processor


def load_model(model_name, edge, seed=42, *, question=RECEIPT_PROMPT):
    from peft import LoraConfig, get_peft_model

    base, processor = load_base(model_name, "cuda")
    base.config.use_cache = False
    base.gradient_checkpointing_enable(gradient_checkpointing_kwargs={"use_reentrant": False})
    projections = {"q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj",
                   "gate_and_up_proj", "gate_up_proj"}
    targets = [name for name, module in base.named_modules() if isinstance(module, torch.nn.Linear)
               and ".language_model." in name and name.rsplit(".", 1)[-1] in projections]
    if not targets:
        raise RuntimeError(f"No language-decoder projection layers matched {type(base).__name__}.")
    torch.manual_seed(seed)
    model = get_peft_model(base, LoraConfig(r=16, lora_alpha=32, lora_dropout=0.05,
                                            target_modules=targets, bias="none"))
    model.print_trainable_parameters()
    return model, VLMReceipt(processor, model_name, edge, question)


def load_saved_adapter(adapter, device):
    from peft import PeftModel

    config = json.loads((adapter / "receipt_config.json").read_text(encoding="utf-8"))
    model_name = config["model"]
    spec = MODELS[model_name]
    if (config["repo"], config["revision"], config["subfolder"], config["schema_version"]) != (
        spec.repo, spec.revision, spec.subfolder, SCHEMA_VERSION
    ):
        raise ValueError(f"Adapter configuration does not match the pinned receipt model: {adapter}")
    base, processor = load_base(model_name, device, processor_path=adapter)
    model = PeftModel.from_pretrained(base, adapter, is_trainable=False)
    pipeline = VLMReceipt(processor, model_name, config["image_longest_edge"], config["question"])
    pipeline.max_tokens = config["max_new_tokens"]
    return model, pipeline


class VLMReceipt:
    def __init__(self, processor, model_name, edge, question=RECEIPT_PROMPT):
        self.processor = processor
        self.model_name = model_name
        self.edge = edge
        self.question = question
        self.max_tokens = 1536

    def render(self, messages, generation):
        template_options = {"enable_thinking": False} if MODELS[self.model_name].implementation == "qwen" else {}
        return self.processor.apply_chat_template(messages, tokenize=False, add_generation_prompt=generation,
                                                  **template_options)

    def encode_text(self, text, image):
        return self.processor(text=[text], images=[image], add_special_tokens=False, return_tensors="pt")

    def messages(self, question=None):
        return [{"role": "user", "content": [
            {"type": "image"}, {"type": "text", "text": self.question if question is None else question},
        ]}]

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

    def receipt_generator(self, model, *, constrained=True):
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

        if constrained:
            import xgrammar
            from xgrammar.contrib.hf import LogitsProcessor

            eos = model.generation_config.eos_token_id
            if eos is None:
                eos = tokenizer.eos_token_id
            if eos is None:
                raise ValueError("Constrained receipt decoding requires an EOS token.")
            tokenizer_info = xgrammar.TokenizerInfo.from_huggingface(
                tokenizer, vocab_size=model.get_output_embeddings().weight.shape[0], stop_token_ids=eos,
            )
            grammar = xgrammar.GrammarCompiler(tokenizer_info).compile_json_schema(
                generation_schema(), max_whitespace_cnt=4,
            )

        model.eval()
        device = next(model.parameters()).device

        @torch.no_grad()
        def generate(image, rendered_prompt):
            inputs = self.encode_text(rendered_prompt, image).to(device)
            start = inputs["input_ids"].shape[1]
            options = (
                {"logits_processor": [LogitsProcessor(grammar)], "num_beams": 1,
                 "eos_token_id": eos, "forced_eos_token_id": None}
                if constrained else {"stopping_criteria": [CompleteObject(start)]}
            )
            began = time.perf_counter()
            generated = model.generate(**inputs, max_new_tokens=self.max_tokens,
                                       do_sample=False, use_cache=True, **options)
            new_ids = generated[0, start:].tolist()
            text = tokenizer.decode(new_ids, skip_special_tokens=True,
                                    clean_up_tokenization_spaces=False).strip()
            prediction, parse_error = parse_generated_receipt(text)
            return {
                "prediction": prediction, "raw_text": text, "parse_error": parse_error,
                "schema_valid": valid_receipt(prediction), "generated_tokens": len(new_ids),
                "at_token_limit": len(new_ids) == self.max_tokens,
                "latency_seconds": time.perf_counter() - began,
            }

        return generate

    @torch.no_grad()
    def evaluate(self, model, rows, output, name, *, constrained=True, question=None, retry_on_invalid=True):
        generate = self.receipt_generator(model, constrained=constrained)
        question = self.question if question is None else question
        prompt = self.render(self.messages(question), True)
        retry_question = retry_prompt = None
        if constrained and retry_on_invalid:
            retry_question = RECEIPT_PROMPT if question == REVISED_RECEIPT_PROMPT else REVISED_RECEIPT_PROMPT
            retry_prompt = self.render(self.messages(retry_question), True)

        predictions = []
        for index, row in enumerate(rows, start=1):
            image = prepared_image(row, self.edge)
            result = generate(image, prompt)
            if retry_prompt is not None and not result["schema_valid"]:
                first_attempt = result
                result = generate(image, retry_prompt)
                result["latency_seconds"] += first_attempt["latency_seconds"]
                result["first_attempt"] = first_attempt
            predictions.append({"dataset": row["dataset"], "id": row["id"], "target": row["target"],
                                **result})
            if index % 25 == 0:
                print(f"{name}: {index}/{len(rows)} receipts evaluated", flush=True)
        metrics = score_receipts(predictions)
        for dataset, scores in metrics.items():
            group = [row for row in predictions if row["dataset"] == dataset]
            scores["json_parse_error_rate"] = sum(row["parse_error"] is not None for row in group) / len(group)
            scores["token_limit_rate"] = sum(row["at_token_limit"] for row in group) / len(group)
            if retry_prompt is not None:
                retried = [row for row in group if "first_attempt" in row]
                scores["retry_count"] = len(retried)
                scores["recovered_count"] = sum(row["schema_valid"] for row in retried)
        write_json(output / f"{name}.json", {
            "generation": {"constrained": constrained, "question": question, "retry_question": retry_question,
                           "max_new_tokens": self.max_tokens},
            "metrics": metrics, "predictions": predictions,
        })
        print(name, metrics, flush=True)
        return metrics

    def save_best(self, model, output):
        spec = MODELS[self.model_name]
        model.save_pretrained(output)
        self.processor.save_pretrained(output)
        write_json(output / "receipt_config.json", {"model": self.model_name, "repo": spec.repo,
                    "revision": spec.revision, "subfolder": spec.subfolder, "image_longest_edge": self.edge,
                    "schema_version": SCHEMA_VERSION, "question": self.question, "max_new_tokens": self.max_tokens,
                    "constrained_decoding": True})

    @staticmethod
    def restore_best(model, output):
        from peft import set_peft_model_state_dict
        from safetensors.torch import load_file
        set_peft_model_state_dict(model, load_file(output / "adapter_model.safetensors"))
