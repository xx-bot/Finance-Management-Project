# Finance Management

Receipt extraction, a Flutter mobile finance app, and a **Go backend with PostgreSQL**. The backend defaults to the fine-tuned OCRia-1 receipt adapter and can also use Gemini.

The Go API provides accounts, authenticated receipt extraction, expense storage, budgets, and spending summaries. The Flutter app prefills the receipt in an editable review screen, provides a local SQLite ledger, and supports in-app registration/sign-in with secure session storage. Synchronization of local expenses with PostgreSQL is not implemented yet.

## Backend: Go, PostgreSQL, and Docker Compose

The backend lives in [apps/backend](apps/backend). It uses Go's standard HTTP router and PostgreSQL through `pgx`. The [OCRia-1 worker](apps/ocria/worker.py) runs on a separate GPU host or alongside a native Go backend. Flutter continues to use the Go API.

### Start the backend

Install Docker Engine and the Docker Compose plugin. Run commands from the repository root. On a fresh checkout, copy `.env.example` to `.env`.

Set these values in the root `.env`:

```dotenv
POSTGRES_PASSWORD=your_random_database_password
EXTRACTION_PROVIDER=ocria
OCRIA_URL=https://your-gpu-worker.example
OCRIA_TOKEN=your_shared_worker_token
```

Generate independent values for the database password and worker token with `python3 -c 'import secrets; print(secrets.token_urlsafe(32))'`. Set `OCRIA_URL` to the worker base URL reachable from the Go process (inside the container for Compose deployments). The API can start with an empty worker URL, in which case receipt extraction returns HTTP 503.

```bash
docker compose up --build -d
docker compose ps
curl http://127.0.0.1:8080/health/ready
```

The readiness response checks PostgreSQL connectivity and reports whether extraction settings are present. Migrations apply automatically at server startup and are recorded with checksums under a database lock. Verify model access with an authenticated receipt upload.

Compose publishes the API on `127.0.0.1:8080` by default. PostgreSQL stays on the internal Docker network. `BACKEND_PORT` can select a different host port. Database files live in the named `postgres_data` volume, mounted at `/var/lib/postgresql` for PostgreSQL 18. Normal `docker compose down` preserves this volume; `docker compose down -v` removes it and its records. Changing the password in `.env` does not rotate credentials in an already initialized database.

Useful operational commands:

```bash
docker compose logs -f backend
docker compose restart backend
docker compose down
```

To apply changed environment settings, use `docker compose up -d --force-recreate backend`. Restarting an existing container alone does not replace its environment.

### Run the OCRia-1 worker

On a CUDA host with BF16 support and sufficient VRAM, such as the A100 used for the benchmark, install CUDA-enabled PyTorch and torchvision followed by the experiment dependencies. Copy the complete saved `best/` directory from the OCRia-1 benchmark to the GPU host. On startup, the worker loads that LoRA adapter and downloads the pinned base weights from Hugging Face if they are missing from the cache.

```bash
python -m pip install -r experiments/ocr_a100/requirements-vlm.txt
python -m apps.ocria.worker --adapter outputs/ocr_a100/ocria_1/receipt_unified_v1/full/best
```

Export the same `OCRIA_TOKEN` in the worker's environment before starting it. The worker binds to `127.0.0.1:8090` by default. Use `OCRIA_URL=http://127.0.0.1:8090` for a native Go backend on the same host. For Compose or a remote backend, use a reachable address via a private network or an HTTPS reverse proxy. The worker processes one receipt at a time.

OCRia-1 fills the merchant, items, and total. It uses `other` for categories, which users can edit before saving. To use Gemini's category suggestions, select `EXTRACTION_PROVIDER=gemini` and set `GEMINI_API_KEY` in the root `.env`. `GEMINI_MODEL` defaults to `gemini-3.5-flash-lite`.

### Accounts and API endpoints

Register an account, replacing the example credentials with your own:

```bash
curl -sS http://127.0.0.1:8080/api/auth/register \
  -H 'Content-Type: application/json' \
  --data '{"email":"you@example.com","password":"choose-your-own-password"}'
```

The response contains `user`, `access_token`, `token_type`, and `expires_at`. Use the same request body at `/api/auth/login` for an existing account. Passwords require at least eight characters and at most 72 UTF-8 bytes. They are stored as bcrypt hashes. Session tokens are random, stored only as SHA-256 hashes, expire after `SESSION_TTL` (30 days by default), and can be revoked by logout.

Set the returned token in the terminal:

```bash
export API_AUTH_TOKEN='paste_the_access_token_here'
curl -sS http://127.0.0.1:8080/api/me \
  -H "Authorization: Bearer $API_AUTH_TOKEN"
```

All `/api` endpoints below except registration and login require `Authorization: Bearer <access_token>`. Every expense and budget query is scoped to that account.

| Method | Endpoint | Purpose |
| --- | --- | --- |
| GET | `/health/live` | Process liveness; public. |
| GET | `/health/ready` | Database readiness and extraction configuration; public. |
| POST | `/api/auth/register` | Create an account and session. |
| POST | `/api/auth/login` | Create a session for an existing account. |
| POST | `/api/auth/logout` | Revoke the current session. |
| GET | `/api/me` | Current account. |
| POST | `/api/receipts/extract` | Multipart upload in `image`; return merchant, items, total, category suggestions, and provider/usage metadata. |
| GET | `/api/categories` | Category identifiers and display names shared with Flutter. |
| GET | `/api/expenses` | List records; optional `currency`, `month=YYYY-MM`, `limit=1..100`, and `offset`. |
| PUT | `/api/expenses/{id}` | Create or replace a reviewed expense using a stable client ID. |
| GET | `/api/expenses/{id}` | Read an expense. |
| DELETE | `/api/expenses/{id}` | Delete an expense and its items. |
| GET | `/api/budgets` | Monthly budget amounts for each currency. |
| PUT | `/api/budgets/{currency}` | Set `{"amount_minor": ...}` for IDR, MYR, or USD. |
| GET | `/api/summary?currency=MYR&month=2026-11` | Paid total, expense count, budget, category allocations, and daily totals. |

Extraction accepts JPEG, PNG, and WebP files up to 15 MiB and 25 million pixels, with a 16 MiB multipart body limit. Requests to Gemini must also fit its 20 MB inline limit. The backend forwards images to the selected provider and returns the common payload under `receipt`, with `provider`, `model`, `usage`, and `model_version` when supplied. The user reviews the response before saving it with a separate expense request. Per-account limits and a configurable concurrency cap apply to extraction.

For example, save a reviewed expense:

```bash
curl -sS -X PUT http://127.0.0.1:8080/api/expenses/example-1 \
  -H "Authorization: Bearer $API_AUTH_TOKEN" \
  -H 'Content-Type: application/json' \
  --data '{
    "id":"example-1", "merchant":"Corner shop", "date":"2026-11-12",
    "currency":"MYR", "total_minor":1200, "category":"dining",
    "lines":[{"description":"Coffee", "amount_minor":1200, "category":"dining",
      "quantity":"1x", "unit_price":"12.00", "sub_items":[]}],
    "adjustments":[], "note":"", "status":"verified"
  }'
```

Expense writes accept the Flutter `Expense.toJson()` shape. Amounts use integer hundredths, including IDR; quantities, unit prices, and nested subitem prices retain printed strings. The URL and body IDs must match. A stable ID makes retries replace the same account's record. Items and adjustments must match the total unless `status` is `reviewed_difference`. The server accepts ISO date-times from Flutter or `YYYY-MM-DD` and stores the receipt's calendar date. Device-local `image_path` values are discarded; cloud image storage is future work. Receipt and item writes are transactional. Summaries keep currencies separate and allocate the paid total across item categories using the same largest-remainder rule as Flutter.

For local personal use, `ALLOW_REGISTRATION=false` can disable new account creation after registering. The defaults target local development. A public deployment still needs HTTPS, deployment configuration, and the desired account-verification/recovery and operational backup flows.

### Backend code map and tests

```text
apps/backend/
  cmd/api/main.go                 Startup, HTTP timeouts, graceful shutdown
  internal/config/               Environment and root .env loading
  internal/auth/                 Password hashes and opaque session tokens
  internal/domain/               Receipt schema, expense validation, allocations
  internal/extraction/           OCRia-1 and Gemini clients behind an Extractor interface
  internal/httpapi/              Routes, authentication, uploads, request limits
  internal/store/                PostgreSQL queries and embedded SQL migrations
  Dockerfile                     Runtime build and a separate test target
apps/ocria/worker.py              GPU-powered OCRia-1 worker
compose.yaml                     Go API, PostgreSQL, and optional test runner
```

With Docker, run both unit and real PostgreSQL integration tests:

```bash
docker compose --profile test run --build --rm tests
```

Tests use mocked Gemini responses and never call the live API. Integration tests create isolated test accounts and remove them afterward; they do not clear the database. They cover sessions, cross-account isolation, idempotent expense writes, item persistence, validation, summaries, budgets, uploads, and the requirement to review before saving.

For native Go development, install Go 1.26+ and run `go test ./...` or `go run ./cmd/api` from `apps/backend`. Database integration tests require `TEST_DATABASE_URL`; without it they skip. A native server needs a reachable PostgreSQL instance via `DATABASE_URL`; the Compose database has no host port published by default.

## Mobile app: Flutter

[apps/frontend](apps/frontend) contains **Pocket Ledger**, an Android/iOS app with a warm green interface inspired by Copilot Money's personal finance views and Ramp's receipt review workflow.

- Home: monthly spending, budget progress, recent expenses, and receipts needing review.
- Expenses: merchant/item search, month and category filters, editing, and deletion.
- Scan: camera/gallery selection, photo preview, and a sample receipt flow.
- Review: editable items, quantities, prices, categories, tax/discount adjustments, and final total.
- Insights: spending charts based on recorded expenses and item categories.
- Settings: receipt service connection/sign-in, IDR/MYR/USD ledgers, monthly budgets, CSV copy, and sample data controls.

### Run the app

Install the [Flutter SDK](https://docs.flutter.dev/install) and run `flutter doctor`. The project requires Flutter 3.35+ and Dart 3.9+. Android needs the Android toolchain, a compatible JDK (17 or later for the generated Gradle 9 runner), and an emulator or connected phone. iOS builds require macOS and Xcode.

From the repository root:

```bash
python3 apps/frontend/tool/bootstrap.py --check
cd apps/frontend
flutter devices
```

Start an Android emulator or connect an Android phone before launching the app. If `flutter devices` lists only Linux, Flutter currently sees your desktop, which this mobile project does not target.

- **Emulator:** in Android Studio, open **Tools → Device Manager**, create a phone virtual device if needed, and start it using the play button. Run `flutter devices` again after it finishes booting.
- **Phone:** enable Developer options and USB debugging, connect it by USB, and accept the debugging authorization on the phone. Run `flutter devices` to confirm it appears.

From `apps/frontend`, launch using the Android device ID printed by `flutter devices`:

```bash
flutter run -d YOUR_ANDROID_DEVICE_ID
```

Replace `YOUR_ANDROID_DEVICE_ID` with the actual ID, for example `emulator-5554`. If Android tooling is missing, run `flutter doctor -v` and follow the [Flutter Android setup guide](https://docs.flutter.dev/platform-integration/android/setup). Generating a Linux runner does not configure an Android device; desktop support would also need compatible storage and camera implementations.

The bootstrap creates missing Android/iOS platform runners using your installed Flutter SDK, configures camera/photo descriptions and Android network access, resolves packages, formats Dart, and runs analysis and tests. It preserves the app's `lib/`, `test/`, and `pubspec.yaml`. Commit the generated platform runners and `pubspec.lock` after setup to make subsequent checkouts reproducible.

If Gradle reports that it is running on Java 11, check `flutter doctor -v` for the Java version Flutter selected. `JAVA_HOME` can still point to Java 11 even when `java -version` reports a newer installation. Point Flutter explicitly to a compatible installed JDK. For example, on Ubuntu with OpenJDK 17 installed at the usual path:

```bash
flutter config --jdk-dir=/usr/lib/jvm/java-17-openjdk-amd64
flutter doctor -v
```

Use the JDK path on your machine. This setting applies to all Flutter projects for your user. Restart VS Code after changing it, then retry `flutter run -d YOUR_ANDROID_DEVICE_ID`. See [Flutter's Java selection instructions](https://docs.flutter.dev/release/breaking-changes/android-java-gradle-migration-guide#solution-2-command-line). The Java/Kotlin compile target in the app does not select the JVM that launches Gradle.

### Missing Android tools or NDK license

If `flutter doctor -v` reports missing `cmdline-tools` and the build reports an unaccepted NDK license, install the command-line tools before running license commands. An SDK containing only `platform-tools` provides ADB but does not contain the Android build toolchain.

For a VS Code setup without Android Studio, download the **Linux command-line tools ZIP** from the [official Android downloads page](https://developer.android.com/studio#command-line-tools-only). Review its terms when downloading. Use an SDK directory owned by your user, such as `~/Android/Sdk`, so package installation does not need changes to `/usr/lib/android-sdk`.

For the currently published Linux ZIP, after downloading it to `~/Downloads`:

```bash
export ANDROID_HOME="$HOME/Android/Sdk"
export JAVA_HOME=/usr/lib/jvm/java-17-openjdk-amd64
mkdir -p "$ANDROID_HOME/cmdline-tools"
unzip "$HOME/Downloads/commandlinetools-linux-15859902_latest.zip" -d "$ANDROID_HOME/cmdline-tools"
mv "$ANDROID_HOME/cmdline-tools/cmdline-tools" "$ANDROID_HOME/cmdline-tools/latest"
export PATH="$ANDROID_HOME/cmdline-tools/latest/bin:$ANDROID_HOME/platform-tools:$PATH"
```

These extraction commands assume a fresh SDK directory. Use the filename you downloaded if Google has updated it, and the JDK path installed on your machine. The resulting executable must be at `~/Android/Sdk/cmdline-tools/latest/bin/sdkmanager`.

Install the packages requested by Flutter 3.47.x:

```bash
sdkmanager --sdk_root="$ANDROID_HOME" --licenses
sdkmanager --sdk_root="$ANDROID_HOME" --install \
  "platform-tools" "platforms;android-36" "build-tools;36.0.0" "ndk;28.2.13676358"
flutter config --android-sdk "$ANDROID_HOME"
flutter doctor -v
```

The license command is interactive: read each agreement and accept it if you agree. Keep these commands in the same terminal so the exported variables apply. Flutter's SDK selection persists; restart VS Code after changing it. Then retry `flutter run -d YOUR_ANDROID_DEVICE_ID` from `apps/frontend`. The missing Chrome and Linux desktop tooling checks do not block an Android phone build. See the [SDK Manager instructions](https://developer.android.com/tools/sdkmanager) and [NDK version installation guide](https://developer.android.com/studio/projects/install-ndk#install-specific-version).

### Xiaomi/Redmi/POCO installation blocked

If the APK builds successfully but deployment ends with `INSTALL_FAILED_USER_RESTRICTED: Install canceled by user`, check the phone's installation permissions. Open **Settings → Additional settings → Developer options**, enable **Install via USB**, keep **USB debugging** enabled, and complete the phone's confirmation prompts. Then unlock the phone, retry `flutter run -d YOUR_ANDROID_DEVICE_ID`, and approve the Pocket Ledger installation prompt when it appears. Menu names can vary by MIUI/HyperOS version. See the [Xiaomi installation settings in Digital.ai's device setup documentation](https://docs.digital.ai/continuous-testing/docs/sta/seetest-automation-home/seetestautomation-how-to/seetestautomation-connecting-devices-and-emulators/seetestautomation-connecting-real-physical-devices/seetestautomation-connecting-an-android-device/connect-xiaomi-device).

### Try the app

The app starts with clearly labeled **sample data**, which stays separate from personal expenses. Try **Scan → Try a sample receipt → Save sample expense** to explore the flow without a backend or API key. Use **Settings → Start tracking my expenses** or **Add expense** to start your own ledger. Personal expenses and receipt copies persist on the device; sample edits last only for that app session. Signing in connects receipt extraction; local expenses do not synchronize with the server yet.

### Connect the phone to the Go backend

Manual entry and sample scans work immediately after Flutter setup. Real image extraction uses the authenticated Go endpoint:

```http
POST /api/receipts/extract
Content-Type: multipart/form-data

image: <receipt image file>
```

The backend returns `{"receipt": ...}` and provider/usage metadata. The review screen asks for merchant, date, currency, and categories because the extraction contract contains items and total only.

Start Docker Compose from the repository root. For your USB-connected phone, forward port 8080 before launching:

```bash
# From the repository root, while your USB-connected Android phone is authorized:
adb -s fa041fa0 reverse tcp:8080 tcp:8080
cd apps/frontend
flutter run -d fa041fa0 \
  --dart-define=API_BASE_URL=http://127.0.0.1:8080
```

In the app, open **Settings → Receipt scanning** or **Scan → Connect receipt service**. Keep `http://127.0.0.1:8080` as the server address for USB development, tap **Check connection**, then choose **Create account** or **Sign in**. The session is stored using Android encrypted storage or iOS Keychain, so you do not need to copy tokens into build commands. You can change the server address and sign out on the same screen. Signing out keeps the device's local expenses. No login password is retained by the app.

Replace `fa041fa0` if your device ID differs. ADB reverse forwards the phone's port 8080 to the computer's loopback API port. Repeat the reverse command after disconnecting/reconnecting USB or restarting ADB. For an Android emulator, use `http://10.0.2.2:8080` as the server address. A hosted backend uses its HTTPS base URL. The backend must remain running while scanning.

Android debug builds allow local HTTP development; use HTTPS for deployed services and iOS. `API_BASE_URL` is an optional first-launch default; a connection saved through the app takes precedence. `API_AUTH_TOKEN` remains available for development compatibility but is no longer needed for the ordinary flow. **Keep `GEMINI_API_KEY` in the backend `.env`; never put it in Flutter assets or `--dart-define`.** A locally valid session does not guarantee server reachability; the connection check is separate. Reviewed expenses currently save to the phone's SQLite ledger; the API's expense/budget endpoints are available for the later sync implementation.

If you see **not connected**, open the connection screen and sign in. If you see **could not reach**, check Docker health, the address, and USB forwarding. If a session expires, sign in again. Connection checks do not call Gemini or consume extraction quota.

Before saving, the user must confirm the printed number convention (`1,234.56` or `1.234,56`). Malformed grouping such as `3,26000.00` is rejected. Missing item amounts or totals are not inferred. Differences between items, adjustments, and the final total require correction or explicit acknowledgment. Nested subitems are retained and displayed as details; independent subitem editing is future work. Currency ledgers stay separate without exchange-rate conversion. Category charts allocate the paid total proportionally across item categories, including tax and discounts.

### Frontend code map

```text
apps/frontend/
  lib/
    main.dart                     App entry point and backend URL
    app.dart                      Initialization, navigation, dependency wiring
    core/money.dart               Exact amount parsing and currency formatting
    models/                       Saved expenses and editable receipt drafts
    data/                         SQLite repository and isolated sample fixtures
    services/                     Backend auth/extraction, secure sessions, camera/gallery
    state/                        Ledger operations, budgets, filters, export
    ui/
      theme.dart                  Shared colors, typography, component styles
      components/                 Cards, receipt preview, category picker, charts
      screens/                    Home, expenses, scan, review, insights, settings
  test/                           Financial validation, state, HTTP, widget tests
  tool/bootstrap.py               Generate/configure native platform runners
```

Screens depend on `ReceiptService` and `LedgerRepository`, so a future extraction provider or storage implementation can be connected without putting model experiment code into the mobile UI.

## Quick start: Gemini extraction

Use Python 3.11 or newer. Run installation commands from the repository root.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements/application.txt
cp .env.example .env
```

Edit `.env`:

```dotenv
GEMINI_API_KEY=your_gemini_api_key_here
GEMINI_MODEL=gemini-3.5-flash-lite
```

The API key is read from the root `.env` file when you create the extractor. Existing environment variables take precedence. Run one extraction:

```bash
receipt-extract path/to/receipt.jpg --output results/receipt.json
```

The equivalent module command is:

```bash
python -m receipt_extraction path/to/receipt.jpg --output results/receipt.json
```

Receipt JSON is printed to stdout, and token usage to stderr. An API request sends the image to Google. Model access, free-tier quotas, pricing, and data handling depend on your project and Google's current terms. The application does not enforce a billing limit.

Useful options:

```bash
receipt-extract --help
receipt-extract receipt.jpg --env-file /path/to/.env
receipt-extract receipt.jpg --max-image-edge 1600 --max-output-tokens 2048
```

## Output contract

All future extraction providers should return this structure:

```json
{
  "merchant": "Corner shop",
  "category": "groceries",
  "items": [
    {
      "description": "Example item",
      "quantity": "2",
      "unit_price": "3.50",
      "line_total": "7.00",
      "category": "groceries",
      "sub_items": []
    }
  ],
  "total": "7.00"
}
```

Missing printed values, including an unreadable merchant, are `null`. Modifiers or subitems use the same item structure inside `sub_items`. Amounts retain their printed separators and precision as strings. Item amounts do not necessarily sum to the final total when taxes, discounts, service charges, or rounding apply.

`category` is a suggestion using one of `groceries`, `dining`, `transport`, `shopping`, `household`, `health`, `education`, or `other`. Each item is classified separately; the receipt category is the overall category and the default for newly added items. Unclear classifications use `other`. The review screen lets users correct the merchant, overall category, and individual item categories before saving. Changing the overall category does not overwrite existing item categories.

The package validates the required fields, category IDs, types, nesting, and JSON completeness. **A valid structure does not prove that the values or categories are correct.** User review and amount reconciliation are still needed before saving financial records. Extraction creates a draft; it never automatically saves an expense.

The Python application extractor requests the enriched contract using `receipt_schema(include_metadata=True)` and validates it using `parse_receipt(..., include_metadata=True)`. The shared benchmark helper and schema/validation defaults retain the original items-and-total contract so existing CORD targets and model comparisons remain compatible. The previous company/date/address/total workflow and its model-reported scores are preserved under `experiments/legacy_headers/`.

## Repository layout

```text
apps/
  backend/                        Go API: auth, Gemini extraction, PostgreSQL ledger
  frontend/                       Flutter mobile app; local SQLite expense storage
packages/
  receipt_extraction/
    providers/gemini.py           Hosted Gemini extractor for the Python CLI
    interfaces.py                 Provider interface and extraction result
    schemas.py                    Common receipt/item definitions and API schema
    validation.py                 Structural checks and explicit decimal parsing
    config.py                     Root .env loading and project paths
    cli.py                        receipt-extract command
experiments/
  smolvlm/
    inference.py                  Optional local 4-bit inference
    notebooks/
      sroie_training.ipynb        Original four-field A100 training
      cord_training.ipynb         CORD-only item/total A100 training
  benchmarks/
    receipt_benchmark.py          Cached, held-out comparison runner
    notebooks/
      model_comparison.ipynb      Training curves and comparison visualizations
  legacy_headers/
    gemini_inference.py           Previous four-field Gemini CLI
  shared/
    receipt_confidence.py         Experimental confidence utilities
requirements/
  application.txt                 Editable package install; no GPU stack
  experiments.txt                 Optional model/benchmark environment
  requirements-gemini.txt         Legacy standalone Gemini dependencies
  requirements-benchmark.txt      Optional benchmark dependencies
  requirements.txt               Historical model-development package snapshot
tests/                           Unit tests and optional model experiment tests
```

Local `dataset/`, `model/`, `outputs/`, and `results/` directories hold data and generated artifacts and are ignored by Git. Keep API keys and receipt images outside version control as configured in `.gitignore`.

## Python extraction for CLI use and model research

Install the Python application package, then call the provider through its extraction interface:

```python
from receipt_extraction import GeminiReceiptExtractor, ReceiptExtractor


def read_receipt(extractor: ReceiptExtractor, image_path):
    result = extractor.extract(image_path)
    return result.to_dict()


with GeminiReceiptExtractor.from_env() as extractor:
    result = read_receipt(extractor, "receipt.jpg")

print(result["receipt"])
print(result["usage"])
```

`ExtractionResult` separates the common receipt payload from provider/model metadata and token usage. A future local provider can implement `extract(image_path)` and return the same result type. The application should depend on that contract; experiments should not be imported into backend startup.

The Go backend implements the same receipt contract and can call either the OCRia-1 worker or Gemini. The Python package supports Gemini CLI use, benchmarks, and experiments. The mobile app currently stores reviewed expenses locally.

For known currency conventions, the validation module provides exact decimal parsing:

```python
from receipt_extraction.validation import parse_amount

amount = parse_amount("436.20", decimal_separator=".", thousands_separator=",")
```

It rejects malformed grouping such as `3,26000.00` under that convention. It does not guess whether `20.000` means twenty or twenty thousand, correct an OCR reading, or reconcile a receipt automatically. Supply the convention explicitly and keep the original printed values.

## Optional model experiments

The Gemini application does not require PyTorch, transformers, PEFT, or a CUDA GPU. Install a separate environment with a compatible PyTorch build for model work, then:

```bash
python -m pip install -r requirements/experiments.txt
```

`requirements/requirements.txt` is the historical environment snapshot, including CUDA-specific packages. Use it as a reproducibility reference when needed.

Run experiment modules from the repository root. Notebooks locate the root when opened from their own subdirectories; the training notebooks can also run standalone on an A100.

### SmolVLM inference

Keep the complete trained exports in `model/`. The earlier SROIE adapter remains the experimental inference default:

```bash
python -m experiments.smolvlm.inference receipt.jpg --no-confidence
```

Select the CORD item adapter explicitly:

```bash
python -m experiments.smolvlm.inference receipt.jpg \
  --adapter model/smolvlm-cord-items-lora --no-confidence
```

The confidence utilities were designed for flat receipt fields, so use `--no-confidence` with nested item output. Local inference uses a 4-bit base and requires compatible CUDA/bitsandbytes support. Resolution and output length affect memory and accuracy; A100 training does not establish performance on a local 4 GB GPU.

### Training notebooks

- [SROIE training](experiments/smolvlm/notebooks/sroie_training.ipynb): company, date, address, and total. Uses local `dataset/SROIE2019`.
- [CORD training](experiments/smolvlm/notebooks/cord_training.ipynb): items, subitems, prices, and total. Downloads only CORD v1/v2, deduplicates matching images, and prefers v2 labels. Ambiguous training labels are quarantined with a report; structural or hold-out conversion errors stop the run.

Both create separate adapters under `outputs/` and preserve a 768-pixel image setting. Start with `MAX_STEPS = 5` before a full A100 training run. No model is promoted into the application automatically.

The downloaded CORD export records three epochs and 300 optimizer updates. Validation token loss decreased from 0.2024 to 0.1730. Observed failures on real receipts led to the use of Gemini in the earlier application version.

### Benchmark and visualizations

Run both saved SmolVLM adapters on SROIE and CORD using their test splits:

```bash
python -m experiments.benchmarks.receipt_benchmark --dataset both --prepare --limit 10 \
  --models cord_smolvlm sroie_smolvlm
```

The limit is per dataset. Use `--limit 0` for all eligible receipts. SROIE uses the local `dataset/SROIE2019` directory, with `--sroie-root` available for a different location. CORD preparation loads the test images at the revisions recorded in the CORD adapter's training manifest. The two-dataset run uses each adapter's original prompt and maps predictions to `merchant`, `date`, `address`, `items`, and `total`. Use `--prompt-mode dataset` for the historical task-transfer comparison. Scoring uses the labeled fields in each dataset, and schema validity checks the raw model answer. The SROIE preparation reports test images excluded for training overlap, duplicates and conflicting duplicate labels.

The combined summary is `results/model_comparison/multidataset_metrics.json`. Each dataset subdirectory contains its selected images, cached predictions and per-receipt metrics. The two-adapter run uses CUDA and makes no Gemini requests.

Open [the model comparison notebook](experiments/benchmarks/notebooks/model_comparison.ipynb) to view saved training curves and inspect cached comparison results. Its execution flags default to `False`; enable them when you intend to download images or run inference/API requests.

Run a fresh ten-receipt comparison with:

```bash
python -m experiments.benchmarks.receipt_benchmark --prepare --limit 10 \
  --models cord_smolvlm sroie_smolvlm gemini
```

This uses the same held-out CORD receipts and item prompt across the three models. The older SROIE adapter is a task-transfer baseline. Outputs are cached, quota failures stop further Gemini requests, and operational failures remain visible. A completed fresh ten-receipt run sends ten Gemini requests.

The complete `results/model_comparison/` folder contains cached predictions, image/reference provenance, metrics, token usage, and charts. Copy this folder back from the A100 to visualize results locally. A100 latency and memory measurements describe the A100, not the deployment GPU. Evaluate on representative labeled user receipts before selecting a model or acceptance threshold.

### Previous four-field Gemini workflow

The original API workflow remains available for comparison:

```bash
python -m experiments.legacy_headers.gemini_inference receipt.jpg --no-confidence
```

Omit `--no-confidence` for the preserved model-reported scores. These scores are uncalibrated and do not establish correctness.

## Tests

Application tests need only the lightweight application environment. They use mocks and do not send API requests:

```bash
python -m unittest discover -s tests/unit -v
```

With the optional experiment dependencies installed, run the complete suite:

```bash
python -m unittest discover -s tests -v
```

Model tests do not train a model or require a GPU. They test conversion, parsing, stopping, score alignment, request configuration, cache behavior, and evaluation calculations. Actual extraction accuracy requires labeled receipts and live inference.

After Flutter setup, run the mobile tests separately:

```bash
cd apps/frontend
flutter analyze --no-fatal-infos
flutter test
```

These tests use sample data, an in-memory repository, and mocked HTTP responses. They cover strict money parsing, amount reconciliation, category allocation, sample/personal separation, save retries, backend response handling, and the sample scan/review flow. Native camera permissions and SQLite persistence also need checks on an emulator or phone.

## Local documentation and Git

`README.md` contains the public setup and usage instructions. Additional `docs/` notes are local working material. Exclude them in each checkout through `.git/info/exclude`:

```bash
printf '\n/docs/\n' >> .git/info/exclude
```

This local rule is not pushed to GitHub. README remains trackable, and the shared `.gitignore` contains no docs rule. Local excludes do not remove files that were already tracked.

## Next application work

Synchronize the SQLite ledger with the Go expense and budget endpoints. Evaluate extraction on representative receipts, including merchant extraction and category suggestions. Keep user review before saving financial records.
