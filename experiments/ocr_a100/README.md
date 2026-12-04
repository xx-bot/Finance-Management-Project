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

The data prep filters identical images using decoded pixels. It does not detect near-duplicates or establish that the public test sets were absent from any source model's pretraining.
