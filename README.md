# HSL Invoice Extraction API

A FastAPI service that accepts a PDF invoice, extracts layout-preserving text from it (the PDF's own text layer, or OCR for scanned pages), sends that text to a local Qwen3.5 model through Ollama, and returns structured JSON. Extraction behaviour — what to extract and how to structure the output — is driven entirely by config files, keeping the application code document-agnostic.

---

## Table of Contents

1. [Project Overview](#1-project-overview)
2. [Architecture & How It Works](#2-architecture--how-it-works)
3. [Project Structure](#3-project-structure)
4. [Codebase Walkthrough](#4-codebase-walkthrough)
5. [Local Setup](#5-local-setup)
6. [Docker Setup](#6-docker-setup)
7. [Testing the API using Postman](#7-testing-the-api-using-postman)
8. [Config Files](#8-config-files)
9. [API Reference](#9-api-reference)
10. [Environment Variables](#10-environment-variables)

---

## 1. Project Overview

HSL provides a single HTTP endpoint — `POST /extract` — that:

1. Accepts a PDF invoice as an upload.
2. Extracts layout-preserving text from every page with **PyMuPDF** — from the PDF's own text layer, or with **RapidOCR** for scanned pages.
3. Sends the text and an extraction prompt to a local **Qwen3.5** model through **Ollama**, which returns a structured JSON object constrained by a predefined schema.
4. Resolves a configured set of fields of interest from the full response and returns them to the caller.

**Tech stack**

| Layer               | Technology                         |
|---------------------|------------------------------------|
| Web framework       | FastAPI + Uvicorn                  |
| LLM                 | Qwen3.5 via Ollama (`ollama`)      |
| PDF text extraction | PyMuPDF (text layer)               |
| OCR (scanned pages) | RapidOCR on ONNX Runtime           |
| Page-count check    | pdf2image + Poppler (`pdfinfo`)    |
| Config format       | Plain JSON                         |
| Containerisation    | Docker + Docker Compose            |

---

## 2. Architecture & How It Works

```
Client
  │
  │  POST /extract
  │  Body: <PDF bytes>
  │
  ▼
api.py  ──►  Validates the uploaded file
        ──►  Saves PDF to temp/
        ──►  Calls OllamaClient.extract_invoice_data()
                │
                ├─ helper.load_config()        Loads system instruction, prompt,
                │                              schema, and fields of interest
                ├─ helper.extract_text()       Layout-preserving text for every page:
                │                              PDF text layer (PyMuPDF), or OCR
                │                              (RapidOCR) for scanned pages
                ├─ OllamaClient.call_llm()     Sends text + prompt + schema to the
                │                              local model through Ollama
                │
                └─ Returns the parsed JSON (full dict)
        ──►  helper.resolve_paths()   Resolves dot-path fields of interest
        ──►  Returns JSONResponse
```

**Config-driven design.** A `.json` config file in `configs/` defines the system instruction (the model's persona and extraction rules), the per-call prompt, the JSON Schema constraining the model's output, and the `fields_of_interest` dot-path map that filters the response down to the fields the caller needs. No application code needs to change to alter extraction behaviour or add new document types.

**Temp file lifecycle.** The uploaded PDF is written to `HSL/temp/` (or `/app/temp/` in Docker) and is unconditionally deleted in a `finally` block, even when errors occur. Pages that need OCR are rendered in memory; nothing else is written to disk.

---

## 3. Project Structure

```
HSL/
├── .dockerignore           # Files excluded from the Docker build context
├── .env                    # Runtime settings — never committed to version control
├── .gitignore
├── docker-compose.yml      # Single-service Compose definition
├── Dockerfile              # python:3.11-slim + Poppler + OCR models + app files
├── requirements.txt        # Pinned Python dependencies
│
├── configs/
│   └── extraction.json     # System instruction, prompt, schema, fields of interest
│
├── src/
│   ├── __init__.py
│   ├── api.py              # FastAPI app and /extract endpoint
│   ├── ollama_client.py    # OllamaClient — LLM calls and PDF extraction
│   ├── helper.py           # Shared utilities (config, PDF to text, cleanup, resolve)
│   └── logger.py           # Centralised logger file
└── temp/                   # Transient scratch space for uploaded PDFs
```

---

## 4. Codebase Walkthrough

### `src/api.py`

The FastAPI application. Exposes two routes:

**`GET /`**

- Health check

**`POST /extract`**

- Validates the uploaded file by checking its content type and filename extension.
- Saves the raw PDF bytes to a UUID-named temp file via `_save_upload()`, preventing filename collisions on concurrent requests.
- Calls `extract_invoice_data()` on the `OllamaClient` created at startup.
- Loads `fields_of_interest` from the config and passes the result through `resolve_paths()` to produce the final flat response dict.
- Cleans up the temp PDF in a `finally` block regardless of success or failure.

---

### `src/ollama_client.py`

Contains `OllamaClient`, the sole interface to the LLM.

**`__init__(host, model_name)`** — Reads settings from environment variables (`OLLAMA_HOST`, default `http://localhost:11434`, and `OLLAMA_MODEL_NAME`) and initialises an `ollama.Client`.

**`_auth(self)`** — Confirms the Ollama server is reachable and the requested model has been pulled.

**`call_llm(prompt, system_instruction, document_text, response_schema)`** — Builds the user message (the document text, then the prompt, then the response schema as JSON) and sends it with the system instruction to Ollama. Key generation settings:

| Setting       | Value              | Reason                                                                       |
|---------------|--------------------|------------------------------------------------------------------------------|
| `temperature` | `0.1`              | Near-deterministic output for structured extraction                          |
| `format`      | from config        | Constrains decoding to the schema's field names and types                    |
| `think`       | `False`            | Disables reasoning to reduce latency                                         |
| `num_ctx`     | `16384`            | Ollama's default window is too small for the system prompt plus a multi-page invoice |

Ollama uses the schema only to constrain decoding and never shows it to the model, so the schema (with its field descriptions) is also appended to the user message. Ollama silently truncates a prompt that does not fit the window, so if the prompt uses more than `num_ctx − 1024` tokens the request fails with `413` instead of returning a result from a truncated prompt.

**`extract_invoice_data(pdf_path, config_path)`** — Orchestrates the full extraction pipeline: loads config → extracts text from all PDF pages → calls `call_llm` → validates and returns the parsed JSON.

---

### `src/helper.py`

Shared utilities used by both `api.py` and `ollama_client.py`.

**`load_config(config_path)`** — Reads and validates a `.json` config file. Raises `FileNotFoundError` if the path is wrong, `ValueError` if the JSON is malformed, if required keys are missing, or if any value is empty or of the wrong type.

**`extract_text(pdf_path, max_pages)`** — Returns layout-preserving text for every page of a PDF, deterministically (same PDF + same package versions → same string):

- Counts pages with PyMuPDF and cross-checks the count with Poppler's `pdfinfo`; raises if they disagree, so it never returns empty text silently. Raises if the page count exceeds `max_pages` (default 30) before any page is processed.
- Reads a page from its text layer when it has at least 30 visible characters and no single image covers 80% or more of it. Otherwise it treats the page as scanned: renders it at 300 DPI and runs RapidOCR (word-level boxes), dropping specks of scan noise.
- Both sources go through the same layout step: words are placed on a character grid so that horizontal position mirrors the page, and skewed scans are straightened first.
- Each page starts with a header line `--- Page N of M (text|ocr) ---`.

The RapidOCR engine is created on the first page that needs OCR, with a fixed thread count so results do not vary with the host's core count.

**`cleanup_temp_file(path)` / `cleanup_temp_files(paths)`** — Deletes one or more files, silently ignoring missing-file errors.

**`normalize_subtotal(subtotal)`** — Strips non-numeric characters from a raw subtotal string.

**`resolve_paths(data, fields_of_interest)`** — Walks a set of dot-path expressions against the parsed model response dict and returns a flat alias → value mapping. Missing or unresolvable paths return `null` rather than raising an error.

---

### `configs/extraction.json`

Defines how the model processes documents. Contains four top-level keys:

| Key                  | Type   | Purpose                                                                 |
|----------------------|--------|-------------------------------------------------------------------------|
| `system_instruction` | string | Persona and extraction rules given to the model as context              |
| `prompt`             | string | Per-call instruction sent after the extracted document text             |
| `response_schema`    | object | JSON Schema constraining the model's output structure and field types   |
| `fields_of_interest` | object | Alias → dot-path map of fields to extract from the full response        |

**Dot-path syntax**

Paths in `fields_of_interest` use dot-separated keys with optional array indices:

- `"letter_head.company_name"` → `data["letter_head"]["company_name"]`
- `"line_items[0].hsn"` → `data["line_items"][0]["hsn"]`

---

## 5. Local Setup

### Prerequisites

- Python 3.11 or later
- Poppler (required for the page-count check)
- Ollama, with the model pulled

**Install Poppler:**

```bash
# Ubuntu / Debian
sudo apt-get install poppler-utils

# macOS
brew install poppler

# Windows
# Download from https://github.com/oschwartz10612/poppler-windows/releases
# Extract and add the bin/ folder to your PATH
```

**Install Ollama and pull the model:**

Download Ollama from https://ollama.com/download, then:

```bash
ollama pull qwen3.5:9b
```

Ollama runs as a background service after installation (or start it with `ollama serve`). The API checks at startup that Ollama is reachable and the model is pulled.

### Steps

**1. Clone the repository**

```bash
git clone <repository-url>
cd HSL
```

**2. Create the `.env` file**

```
OLLAMA_MODEL_NAME=qwen3.5:9b
# Optional; defaults to http://localhost:11434
# OLLAMA_HOST=http://localhost:11434
```

> `.env` is listed in `.gitignore` and must never be committed to version control.

**3. Create and activate a virtual environment**

```bash
python -m venv .venv

# Windows (PowerShell)
.venv\Scripts\Activate.ps1

# macOS / Linux
source .venv/bin/activate
```

**4. Install dependencies**

```bash
pip install -r requirements.txt
```

**5. Start the server**

```bash
cd src
uvicorn api:app --host 0.0.0.0 --port 8000
```

The API will be available at `http://localhost:8000`. Interactive docs (Swagger UI) are served at `http://localhost:8000/docs`.

> The first PDF page that needs OCR makes RapidOCR download its model files, so that first run needs internet access.

---

## 6. Docker Setup

### Prerequisites

- Docker Desktop (or Docker Engine + Docker Compose plugin)
- Ollama running on the Docker host, with the model pulled (see [Local Setup](#5-local-setup))

### Steps

**1. Create the `.env` file** (same as local setup above)

**2. Let the container reach Ollama**

`docker-compose.yml` points the API at `http://host.docker.internal:11434`, the Ollama server on the Docker host.

- **Docker Desktop (macOS / Windows):** nothing to do.
- **Linux:** Ollama listens only on `127.0.0.1` by default, which the container cannot reach. Make it listen on all interfaces:

  ```bash
  sudo systemctl edit ollama.service
  # Add these lines in the editor, then save:
  #   [Service]
  #   Environment="OLLAMA_HOST=0.0.0.0"
  sudo systemctl daemon-reload
  sudo systemctl restart ollama
  ```

  Port 11434 is then reachable from other machines on your network as well; block it with your firewall if that is not wanted.

If Ollama runs on another machine, change `OLLAMA_HOST` in `docker-compose.yml`.

**3. Build and start the container**

```bash
docker compose up --build
```

The `--build` flag forces Docker to rebuild the image. Omit it on subsequent starts if nothing has changed. The build downloads RapidOCR's model files once and bakes them into the image, so the container needs no internet access at runtime.

**4. Verify the container is healthy**

Docker Compose is configured with a health check that polls `http://localhost:8000/docs` every 30 seconds. Once the container status shows `healthy`, the API is ready:

```bash
docker ps
# CONTAINER ID   IMAGE                    STATUS
# abc123...      hsl-invoice-api:latest   Up 2 minutes (healthy)
```

**5. Stop the container**

```bash
docker compose down
```

**6. Rebuild after code or config changes**

```bash
docker compose up --build
```

### Notes

- Settings are injected at runtime via `env_file: .env` in `docker-compose.yml`, except `OLLAMA_HOST`, which `docker-compose.yml` sets. They are never baked into the image.
- The Docker image is based on `python:3.11-slim`. Poppler (`poppler-utils`) and the shared libraries used by OpenCV and ONNX Runtime (`libglib2.0-0`, `libgomp1`) are installed as system dependencies during the build.
- `requirements.txt` is copied and installed before application files to exploit Docker layer caching — dependencies and OCR model files are only re-downloaded when `requirements.txt` changes.
- Temp files are written to `/app/temp/` inside the container, controlled by the `TEMP_DIR` environment variable set in the Dockerfile.
- The container is configured with `restart: unless-stopped` and will automatically restart after a Docker daemon restart unless explicitly stopped.

---

## 7. Testing the API using Postman

Postman is a convenient way to test the `/extract` endpoint without writing any code.

### Steps

**1. Set the method and URL**

- Method: `POST`
- URL: `http://localhost:8000/extract`

**2. Attach the PDF**

- Open the **Body** tab.
- Select **form-data**.
- Add a key named `File`, set its type to **File**, and select your PDF (e.g. `test_data/tax_invoice.pdf`).

**3. Send the request**

Click **Send**. A successful extraction returns HTTP `200` with the fields defined in `fields_of_interest` under `data`:

```json
{
  "success": true,
  "code": 200,
  "message": "Invoice data extracted successfully.",
  "error": null,
  "data": {
    "company_name": "...",
    "invoice_no": "...",
    "po_no": "...",
    "gst_no": "...",
    "subtotal": "..."
  }
}
```

Fields absent or unreadable in the document are returned as `""`.

### Troubleshooting

| Symptom                      | Likely cause                                         | Fix                                                                                       |
|------------------------------|------------------------------------------------------|-------------------------------------------------------------------------------------------|
| API fails to start           | Ollama not reachable, or the model is not pulled     | Start Ollama and run `ollama pull <model>`; for Docker on Linux, see [Docker Setup](#6-docker-setup) |
| `415 Unsupported Media Type` | File type not recognised                             | Ensure the file has a `.pdf` extension and the field type is set to **File** in form-data |
| `400 Bad Request`            | Uploaded file is empty                               | Confirm the file is a valid, non-empty PDF                                                |
| `413 Payload Too Large`      | File over 20 MB, over 30 pages, or text too long for the model's context window | Upload a shorter document                                       |
| `500 Internal Server Error`  | Server-side error (Ollama, OCR, Poppler, config)     | Check the server logs for the full error message                                          |

---

## 8. Config Files

Extraction behaviour is controlled entirely by JSON config files in `configs/`. The config defines what the model is told, what structure it must return, and which fields from that structure are included in the API response.

### Required keys

```json
{
  "system_instruction": "You are an expert financial-document parser.\n...",
  "prompt": "The following text was extracted from the pages of a single document, in order...",
  "response_schema": {
    "type": "object",
    "properties": {
      "company_name": { "type": "string", "description": "" },
      "invoice_no":   { "type": "string", "description": "" },
      "po_no":        { "type": "string", "description": "" },
      "gst_no":       { "type": "string", "description": "" },
      "subtotal":     { "type": "string", "description": "" }
    },
    "required": ["company_name", "invoice_no", "po_no", "gst_no", "subtotal"],
    "propertyOrdering": ["company_name", "invoice_no", "po_no", "gst_no", "subtotal"]
  },
  "fields_of_interest": {
    "company_name": "company_name",
    "invoice_no":   "invoice_no",
    "po_no":        "po_no",
    "gst_no":       "gst_no",
    "subtotal":     "subtotal"
  }
}
```

| Key                  | Purpose                                                                                     |
|----------------------|---------------------------------------------------------------------------------------------|
| `system_instruction` | Sets the model's persona and global extraction rules                                        |
| `prompt`             | Per-request instruction following the document text                                         |
| `response_schema`    | JSON Schema that constrains the model's output (and is shown to it in the prompt); guarantees structure |
| `fields_of_interest` | Maps response alias names to dot-paths in the model's full output                           |

Modifying the config file is the only change needed to alter what fields are extracted or how the model is instructed to behave.

---

## 9. API Reference

### `POST /extract`

Accepts a PDF upload and returns structured JSON.

**Request**

The endpoint accepts `multipart/form-data` with a single file field:

| Field  | Type | Required | Description                                                                                                                               |
|--------|------|----------|-------------------------------------------------------------------------------------------------------------------------------------------|
| `File` | file | Yes      | The PDF to extract data from. Validated by content type (`application/pdf`, `application/octet-stream`) and/or `.pdf` filename extension. |

**Response — `200 OK`**

A JSON envelope; `data` holds one key per entry in `fields_of_interest`. Field values are `""` if absent or unreadable in the document, and `null` only if the model's output lacks that path.

```json
{
  "success": true,
  "code": 200,
  "message": "Invoice data extracted successfully.",
  "error": null,
  "data": {
    "company_name": "...",
    "invoice_no": "...",
    "po_no": "...",
    "gst_no": "...",
    "subtotal": "..."
  }
}
```

**Error responses**

Errors use the same envelope with `success: false`, a client-facing `message` and an operator-facing `error`.

| Status | Reason                                                                                                  |
|--------|---------------------------------------------------------------------------------------------------------|
| `400`  | Uploaded file is empty                                                                                  |
| `413`  | File over 20 MB, PDF over 30 pages, or document text too long for the model's context window            |
| `415`  | File is not a PDF (wrong content type and no `.pdf` extension)                                          |
| `500`  | Config missing on disk, Ollama error, OCR or Poppler error, unreadable PDF, or no structured output returned |

**Interactive docs**

Swagger UI is available at `http://localhost:8000/docs` when the server is running.

---

## 10. Environment Variables

| Variable            | Required | Description                                                                                                           |
|---------------------|----------|-----------------------------------------------------------------------------------------------------------------------|
| `OLLAMA_MODEL_NAME` | Yes      | Ollama model name, e.g. `qwen3.5:9b`. Must already be pulled (`ollama pull`).                                          |
| `OLLAMA_HOST`       | No       | Ollama server URL. Defaults to `http://localhost:11434`; `docker-compose.yml` sets it to `http://host.docker.internal:11434` |
| `TEMP_DIR`          | No       | Directory for transient PDF files. Defaults to `HSL/temp/` locally; set to `/app/temp/` in the Docker image            |

All variables are read from the `.env` file in the project root via `python-dotenv`. In Docker they are injected through the `env_file` directive in `docker-compose.yml`, except `OLLAMA_HOST`, which `docker-compose.yml` sets directly.