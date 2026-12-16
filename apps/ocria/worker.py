"""Serve the saved OCRia-1 receipt adapter to the Go backend."""

import argparse
import hmac
import json
import logging
import os
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from threading import Lock

from PIL import Image, ImageOps, UnidentifiedImageError

from experiments.ocr_a100.receipt_schema import REVISED_RECEIPT_PROMPT


class InvalidImage(ValueError):
    pass


def app_receipt(prediction):
    def app_item(item):
        return {**item, "category": "other", "sub_items": [app_item(child) for child in item["sub_items"]]}

    return {
        "merchant": prediction["merchant"],
        "category": "other",
        "items": [app_item(item) for item in prediction["items"] or []],
        "total": prediction["total"],
    }


def load_predictor(adapter):
    import torch

    config = json.loads((adapter / "receipt_config.json").read_text(encoding="utf-8"))
    if config["model"] != "ocria_1":
        raise ValueError("OCRIA_ADAPTER must point to an OCRia-1 receipt adapter")
    if not torch.cuda.is_available() or not torch.cuda.is_bf16_supported():
        raise RuntimeError("OCRia-1 requires a CUDA GPU with BF16 support")

    from experiments.ocr_a100.vlm import load_saved_adapter

    model, pipeline = load_saved_adapter(adapter, "cuda")
    prompt = pipeline.render(pipeline.messages(REVISED_RECEIPT_PROMPT), True)
    generate = pipeline.receipt_generator(model)

    def predict(data):
        try:
            with Image.open(BytesIO(data), formats=("JPEG", "PNG", "WEBP")) as source:
                if source.width * source.height > 25_000_000:
                    raise InvalidImage("Image exceeds 25 million pixels")
                image = ImageOps.exif_transpose(source).convert("RGB")
                image.thumbnail((pipeline.edge, pipeline.edge), Image.Resampling.LANCZOS)
        except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
            raise InvalidImage("Cannot decode receipt image") from exc

        result = generate(image, prompt)
        if not result["schema_valid"]:
            raise ValueError("OCRia-1 returned an incomplete or invalid receipt")
        return {"receipt": app_receipt(result["prediction"]), "output_tokens": result["generated_tokens"]}

    return predict


class ReceiptHandler(BaseHTTPRequestHandler):
    def __init__(self, *args, predict, token, slot, **kwargs):
        self.predict = predict
        self.authorization = f"Bearer {token}".encode()
        self.slot = slot
        super().__init__(*args, **kwargs)

    def setup(self):
        self.request.settimeout(15)
        super().setup()

    def do_POST(self):
        if self.path != "/extract":
            self.respond(404, {"error": "Unknown route"})
            return
        if not hmac.compare_digest(self.headers.get("Authorization", "").encode(), self.authorization):
            self.respond(401, {"error": "Unauthorized"})
            return
        if self.headers.get_content_type() not in {"image/jpeg", "image/png", "image/webp"}:
            self.respond(415, {"error": "Unsupported image format"})
            return
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            length = 0
        if not 0 < length <= 15 * 1024 * 1024:
            self.respond(413, {"error": "Expected an image up to 15 MiB"})
            return

        if not self.slot.acquire(blocking=False):
            self.respond(429, {"error": "OCRia-1 is busy"})
            return
        try:
            data = self.rfile.read(length)
            if len(data) != length:
                raise InvalidImage("Incomplete image")
            result = self.predict(data)
        except InvalidImage:
            self.respond(400, {"error": "Cannot decode receipt image"})
        except TimeoutError:
            self.respond(408, {"error": "Receipt upload timed out"})
        except Exception as exc:
            logging.error("OCRia-1 inference failed (%s)", type(exc).__name__)
            self.respond(502, {"error": "OCRia-1 could not complete extraction"})
        else:
            self.respond(200, result)
        finally:
            self.slot.release()

    def respond(self, status, result):
        data = json.dumps(result).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except OSError:
            # A caller may have reached its deadline while inference was running.
            pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8090)
    parser.add_argument("--adapter", type=Path, default=os.environ.get("OCRIA_ADAPTER") or
                        "outputs/ocr_a100/ocria_1/receipt_unified_v1/full/best")
    args = parser.parse_args()
    token = os.environ.get("OCRIA_TOKEN", "").strip()
    if not token:
        parser.error("Set OCRIA_TOKEN to the token used by the Go backend")
    handler = partial(ReceiptHandler, predict=load_predictor(args.adapter), token=token, slot=Lock())
    with ThreadingHTTPServer((args.host, args.port), handler) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
