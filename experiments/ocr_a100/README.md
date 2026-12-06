# Receipt OCR experiments on one A100

| Notebook | Checkpoint and task | Environment |
|---|---|---|
| [LightOnOCR](notebooks/lightonocr_training.ipynb) | LightOnOCR-2-1B-base by default. Select the flagship checkpoint in the settings cell to fine-tune that version. Both produce receipt JSON. | VLM |
| [HunyuanOCR](notebooks/hunyuanocr_training.ipynb) | Select `hunyuan_1_0` or `hunyuan_1_5` and run once per version. The labels refer to model releases. | VLM |
| [OCRia-1](notebooks/ocria_1_training.ipynb) | The full Qwen-based OCRia-1 checkpoint adapted to receipt JSON. | VLM |
| [UniRec](notebooks/unirec_training.ipynb) | UniRec-0.1B's native recognition decoder fine-tuned on SROIE text crops. | UniRec |
| [OCRia-nano-1](notebooks/ocria_nano_evaluation.ipynb) | Released ONNX models through LiteParse. CPU page-transcription evaluation. | Nano |

The VLM checkpoints learn one receipt prompt and one JSON structure for both datasets, with the keys `merchant`, `date`, `address`, `items`, and `total`. SROIE's `company` becomes `merchant`. Values outside a dataset's annotations are represented by `null` in the training JSON and masked from the loss. Scoring uses the labels available in each dataset. UniRec reports text recognition with annotated boxes, and nano reports full-page OCR, including reading-order differences. Those two character error rates describe different tasks.

## Upload to the VPS

Preserve these paths relative to your project directory:

- `experiments/ocr_a100/`, including its notebooks, Python helpers and requirements.
- `dataset/SROIE2019/train/` and `dataset/SROIE2019/test/`, including `img/` and `entities/` in each. Include `box/` for UniRec and nano.
- `model/smolvlm-cord-items-lora/dataset_manifest.json` for the VLM notebooks. Only that file from the old adapter is required.

The VPS downloads the pinned model weights and the CORD image splits over the network. The CORD manifest contains normalized receipt targets and expected image hashes. UniRec also fetches pinned OpenOCR source. Nano pulls the publisher's LiteParse model bundle. These runs use local inference and need no Gemini key.

## Set up notebook kernels

Use Python 3.11. In each GPU environment, install a CUDA build of PyTorch with matching torchvision supported by the VPS driver before installing the notebook requirements. Select the corresponding kernel in Jupyter.

```bash
# In the CUDA VLM environment
python -m pip install -r experiments/ocr_a100/requirements-vlm.txt
python -m ipykernel install --user --name receipt-vlm --display-name "Receipt VLM (CUDA)"

# In a separate CUDA environment for the OpenOCR implementation
python -m pip install -r experiments/ocr_a100/requirements-unirec.txt
python -m ipykernel install --user --name receipt-unirec --display-name "Receipt UniRec (CUDA)"

# In a separate CPU environment, which can also be on your local machine
python -m pip install -r experiments/ocr_a100/requirements-nano.txt
python -m ipykernel install --user --name receipt-nano --display-name "Receipt OCRia Nano (CPU)"
```

Keep UniRec separate because upstream OpenOCR's UniRec uses Transformers 4.49. The VLM notebooks use 5.22. Running all VLMs requires space for their independent checkpoints, the CORD dataset and decoded image cache, and the saved adapters. Allow at least 30 GB free for the full set of runs. Review the [OCRia-1 license](https://huggingface.co/llamaindex/OCRia-1) and [OCRia-nano-1 license](https://huggingface.co/llamaindex/OCRia-nano-1) before reusing their checkpoints in the app.

## Run and copy back

1. Leave `SMOKE_TEST = True` for the first run. The notebooks stop after five optimizer updates and save to a separate `smoke/` directory.
2. Set `SMOKE_TEST = False` for full fine-tuning. Choose a fresh `RUN_NAME` for each independent run. Start with `AUGMENT = False`; give the optional train-only brightness and contrast experiment its own run name.
3. Compare `validation_base.json` and `validation_best.json`. Use validation to choose settings. Enable `EVALUATE_TEST` for a full run once the settings are chosen.
4. Copy back the entire chosen run directory under `outputs/ocr_a100/<model>/<run>/<full-or-smoke>/`. It contains `best/`, the split manifest, loss log, metric summaries and generated predictions. Nano's JSON reports are under `outputs/ocr_a100/ocria_nano/`.

The VLM benchmark tracks schema validity, exact printed totals, SROIE header accuracy, and CORD item F1. It scores generated responses independently of validation token loss. The 796 CORD training receipts and the portion of the local SROIE training set reserved for training are sufficient for a small adaptation experiment. Use additional labeled photos from the app's intended users and receipt styles to judge deployment performance, particularly on long, blurred or multilingual receipts.

### Retrain with augmentation and parallel jobs

The queue can train the four receipt VLMs and UniRec with brightness and contrast augmentation. The training split and shuffle order stay fixed. Validation and test use the original images. Start with two simultaneous jobs on a shared A100.

```bash
python -u experiments/ocr_a100/run_queue.py \
  --jobs lighton hunyuan_1_0 hunyuan_1_5 ocria_1 unirec \
  --vlm-prompt original --augment --parallel 2 \
  --run-name receipt_augmented_v1 --skip-test
```

`--parallel 5` launches all five jobs together if the GPU has room. Each job shares the compute and memory of the same visible GPU, so more simultaneous jobs can slow the run or exhaust memory. The queue prints a directory under `outputs/ocr_a100/queue_logs/` with an individual log for each parallel job. Training and validation reports go to `outputs/ocr_a100/<model>/receipt_augmented_v1/full/`. OCRia-nano uses an inference-only notebook in this project.

### Compare JSON generation with an existing adapter

Install the updated VLM requirements in `receipt-vlm`. The receipt notebooks now default to `receipt_unified_v2` with the original prompt and schema guided decoding. The grammar restricts the output structure and leaves printed values as strings or null. It allows nested modifiers and only allows an end token after a complete object. Set `PROMPT_VARIANT = "revised"` in the notebook settings to train with the alternate prompt.

Run a comparison before retraining. This command loads the saved LightOnOCR adapter and uses the first five SROIE and five CORD receipts from its existing validation report:

```bash
python -m experiments.ocr_a100.compare_json_generation \
  outputs/ocr_a100/lighton/receipt_unified_v1/full/best
```

Use the corresponding `best/` path for either Hunyuan version or OCRia-1. Use `--limit 0` to replay all receipts from the saved validation sample. The three runs use the same adapter, receipts, and token budget, first with the saved prompt and original decoding, then with the saved prompt and schema guided decoding, then with the revised prompt and schema guided decoding.

Open `json_comparison/comparison.json` beside `best/` for the scores and the individual JSON reports for raw responses, parse errors, and cases that reached the token limit. The parser rejects duplicate keys in all three variants. Compare the schema pass rate alongside totals and CORD item F1 because a well formed object can still contain wrong values.

### Evaluate grammar and the revised prompt on the full test splits

From the repository root with `receipt-vlm` active, run the four saved receipt adapters sequentially.

```bash
for model in lighton hunyuan_1_0 hunyuan_1_5 ocria_1; do
  python -u -m experiments.ocr_a100.compare_json_generation \
    "outputs/ocr_a100/$model/receipt_unified_v1/full/best" \
    --split test --dataset both --limit 0 --grammar-and-prompt-only || break
done
```

The script checks the prepared SROIE and CORD test splits against each adapter's saved manifest. These adapters share 336 SROIE and 100 CORD test receipts. Each receipt is processed once using the revised prompt and grammar. Open `json_grammar_and_prompt_test/comparison.json` beside each adapter's `best/` folder for the scores, and `grammar_and_prompt.json` in the same directory for raw predictions.

### Evaluate recovery from incomplete JSON

The receipt notebooks retry once with the alternate prompt when constrained decoding returns incomplete JSON or an invalid receipt object. Each attempt uses the same token budget. Reports show how often the retry ran and how many invalid outputs it converted into valid JSON. They retain the first response for review and report any failure that remains after the retry.

Use `--retry-only` to run the same policy on an existing adapter and write the reports under `json_retry/`.

```bash
python -m experiments.ocr_a100.compare_json_generation \
  outputs/ocr_a100/hunyuan_1_0/receipt_unified_v1/full/best --retry-only
```

### Train with the revised prompt

Run the four structured receipt jobs in sequence on the A100. This starts fresh adapters from the same pinned base models, with the same split and training settings as before. The new run name preserves the original adapters. Use validation to decide which adapters to take forward.

```bash
python -u experiments/ocr_a100/run_queue.py \
  --jobs lighton hunyuan_1_0 hunyuan_1_5 ocria_1 \
  --vlm-prompt revised --run-name receipt_revised_v1 --skip-test
```

Compare the old and new adapters with the same inference prompt and retry behavior so the comparison measures the change in training. This example compares both LightOnOCR adapters on their saved validation receipts. Use the corresponding model directory for the other three jobs.

```bash
for run in receipt_unified_v1 receipt_revised_v1; do
  model_run="outputs/ocr_a100/lighton/$run/full"
  python -m experiments.ocr_a100.compare_json_generation "$model_run/best" \
    --retry-only --prompt revised --limit 0 --output "$model_run/json_retry_revised" || break
done
```

The data prep filters identical images using decoded pixels. It does not detect near-duplicates or establish that the public test sets were absent from any source model's pretraining.
