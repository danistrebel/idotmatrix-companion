# iDotMatrix Companion

A lightweight, zero-framework-dependency Python web app for controlling a wall-mounted `32×32` iDotMatrix Bluetooth Low Energy (BLE) LED pixel display.

Turn a compact pixel panel on your wall into an office or studio companion: show crisp logos, generate new `32×32` pixel art on demand with Vertex AI Nano Banana, cycle through selected images automatically, or run a full-screen LED pixel countdown timer with no upload/link icon flicker.

![iDotMatrix 32x32 LED pixel display mounted on a wall showing the generated diagonal banana with cyan action splashes](banana-wall-display.png)

*Example render: `library/banana-diagonal-with-action.png` generated via Nano Banana and displayed on a wall-mounted `32×32` LED matrix.*

## Web Interface

![iDotMatrix Companion Screenshot](screenshot.png)

## Features & Use Cases

1. **Pre-defined & Custom Picture Library**
   - Ships with five default logos: **Antigravity** (`library/antigravity.png`), **Google Cloud** (`library/google-cloud.png`), **Google G** (`library/google-g.png`), **Red Heart** (`library/red-heart.png`), and **Thumbs Up** (`library/thumbs-up.png`).
   - One-click display using `client.image.set_mode(ImageMode.EnableDIY)` + `client.image.upload_image_file()` (`LANCZOS` anti-aliased scaling), plus browser upload and per-card delete support (deleted defaults are tracked in `library/.deleted_defaults.json` so they are not recreated on restart).
   - **Multi-Picture Cycling**: Select two or more pictures (`#1`, `#2`, …) and rotate through them automatically with a configurable delay (`≥ 0.5s`).

2. **Ad-Hoc Pixel Art Generation (Nano Banana)**
   - Describe an icon directly in the web UI to generate a square PNG straight into `library/` via Vertex AI `gemini-nano-banana-3` using your local `gcloud` credentials.
   - Optional `32×32` pixel snapping (`BOX` downscale to `32×32`, then `NEAREST` upscale to `512×512`) produces crisp LED-ready icons without blurry gradients.

3. **Full-Screen LED Pixel Countdown Timer**
   - Enters DIY mode once (`ImageMode.EnableDIY`) and lights up all `1,024` pixels (`32×32`) in your chosen color using `client.graffiti.set_pixels()` in chunks of at most `255` pixels (`MAX_PIXEL_LIST_LENGTH`).
   - Extinguishes pixels one by one aligned to `time.monotonic()` so **no upload/link icon** is ever shown between updates.
   - Real-time progress bar in the web UI showing remaining time and remaining lit pixels, with instant Stop/Cancel support.

## How the Service Works

Everything in `app.py` runs inside a single Python `asyncio` event loop:

- **`WebServer`** (`asyncio.start_server`) serves the single-page UI (`INDEX_HTML`), static images under `/library/`, and the JSON API under `/api/*` at `http://127.0.0.1:8080`.
- **`NanoBananaGenerator`** runs blocking HTTPS requests in a worker thread (`asyncio.to_thread`), reads your project and cached OAuth token from the local `gcloud` CLI, calls Vertex AI `locations/global`, processes the returned image, and saves it to `library/`.
- **`CompanionController`** coordinates the BLE connection (`IDotMatrixClient`), background `asyncio.Task`s for cycling and countdowns, and serializes every hardware write behind `asyncio.Lock` (`_ble_lock`).
- **`init_library.py`** initializes default assets on startup and persists deleted default filenames in `library/.deleted_defaults.json`.

### Architecture Schematic

```mermaid
flowchart LR
    subgraph Clients["Clients"]
        UI["Browser Web UI\n(INDEX_HTML, 1s status poll)"]
        CLI["Agent Skill / CLI\n(idm_ctl.py)"]
    end

    subgraph App["app.py — Single asyncio Event Loop"]
        WS["WebServer\n(asyncio.start_server)\n127.0.0.1:8080"]
        NB["NanoBananaGenerator\n(asyncio.to_thread)"]
        CC["CompanionController\n(_ble_lock)"]
        CYC["Cycle Task\n(_run_picture_cycle)"]
        CD["Countdown Task\n(_run_pixel_countdown)"]
        INIT["init_library.py\n(ensure_library /\nmark_default_deleted)"]
    end

    subgraph Local["Local Filesystem & Auth"]
        LIB["library/*.png\n+ .deleted_defaults.json"]
        GCLOUD["gcloud CLI\n(project + access token)"]
    end

    subgraph Cloud["Google Cloud Vertex AI"]
        VAI["gemini-nano-banana-3\n:generateContent\n(locations/global)"]
    end

    subgraph Device["Hardware Display"]
        BLE["IDotMatrixClient\n(BLE, ImageMode.EnableDIY)"]
        PANEL["iDotMatrix 32x32 LED Matrix\n(1,024 pixels)"]
    end

    UI -->|"HTTP GET/POST\n/api/* & /library/*"| WS
    CLI -->|"HTTP API\n(or BLE fallback)"| WS
    CLI -.->|"direct BLE when offline"| BLE

    WS -->|"GET /api/status,\nPOST /api/show-picture,\n/api/cycle/*, /api/countdown/*,\n/api/brightness, /api/delete-picture"| CC
    WS -->|"POST /api/generate"| NB
    WS -->|"POST /api/upload\n(PNG normalize)"| LIB
    WS -->|"GET /library/*.png"| LIB

    NB -->|"45 min token cache"| GCLOUD
    NB -->|"HTTPS POST\n(TRANSPARENT, 512x512)"| VAI
    NB -->|"BOX 32x32 + NEAREST 512x512\n(or LANCZOS)"| LIB

    CC --> INIT
    INIT <--> LIB
    CC --> CYC
    CC --> CD
    CYC -->|"acquire _ble_lock"| BLE
    CD -->|"acquire _ble_lock\n(255 px batches)"| BLE
    CC -->|"upload_image_file /\nset_brightness"| BLE
    BLE -->|"Bluetooth Low Energy"| PANEL
```

### Example Flow: Generate a Banana Icon & Display It on the Wall

```mermaid
sequenceDiagram
    actor User
    participant UI as Browser UI
    participant WS as WebServer (app.py)
    participant NB as NanoBananaGenerator
    participant GC as gcloud CLI
    participant VAI as Vertex AI (Nano Banana)
    participant FS as library/
    participant CC as CompanionController
    participant LED as iDotMatrix 32x32 (BLE)

    User->>UI: Enter prompt & click Generate Image
    UI->>WS: POST /api/generate
    WS->>NB: asyncio.to_thread(generate_to_library)
    NB->>GC: print-access-token & config get-value project
    GC-->>NB: Bearer token + project ID
    NB->>VAI: POST :generateContent (512x512, TRANSPARENT)
    VAI-->>NB: Base64 PNG inlineData
    NB->>FS: BOX->32x32, NEAREST->512x512
    NB-->>WS: "banana-diagonal-with-action.png"
    WS-->>UI: 200 OK (updated library state)

    User->>UI: Click Show on Display
    UI->>WS: POST /api/show-picture {id}
    WS->>CC: show_picture("banana-diagonal-with-action.png")
    CC->>CC: Stop active countdown or cycle, acquire _ble_lock
    CC->>LED: set_mode(ImageMode.EnableDIY)
    CC->>LED: upload_image_file(file_path)
    LED-->>CC: Ack
    CC-->>WS: active_mode="picture"
    WS-->>UI: 200 OK ("Showing banana-diagonal-with-action.png")
```

## Setup & Quick Start

### Prerequisites

- Python 3 with Bluetooth access enabled for your machine (macOS/Linux)
- An iDotMatrix `32×32` LED display powered on within BLE range
- *(Optional, for Nano Banana image generation)* Google Cloud CLI (`gcloud`) authenticated with a project that has Vertex AI enabled

### Install & Run

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
python app.py
```

Open **http://127.0.0.1:8080** in your browser. The server auto-discovers your display over BLE when you connect or send your first command.

### CLI Options

```bash
# Auto-discovers your iDotMatrix display by default, or pass --mac / BLE UUID:
python app.py --host 127.0.0.1 --port 8080 --mac XX:XX:XX:XX:XX:XX
```

### Nano Banana Image Generation Configuration

Authenticate locally with `gcloud` (`gcloud auth login` or `gcloud auth application-default login`) and ensure a project is set (`gcloud config set project YOUR_PROJECT_ID`). You can optionally override defaults via environment variables:

```bash
export GOOGLE_CLOUD_PROJECT=your-project-id   # defaults to `gcloud config get-value project`
export NANO_BANANA_MODEL=gemini-nano-banana-3 # optional override
export VERTEX_LOCATION=global                 # optional override
```

## HTTP API Reference

| Endpoint | Method | Purpose |
| :--- | :--- | :--- |
| `/` | `GET` | Serves the single-page web UI |
| `/api/status` | `GET` | Returns connection state, active mode/picture, countdown, cycle, and library metadata |
| `/library/<file>` | `GET` | Serves PNG/JPG/GIF images from `library/` |
| `/api/connect` / `/api/disconnect` | `POST` | Connects to or disconnects from the BLE display |
| `/api/brightness` | `POST` | Sets LED brightness (`5`–`100`) |
| `/api/show-picture` | `POST` | Stops active cycle/countdown and uploads `id` in DIY mode |
| `/api/delete-picture` | `POST` | Removes an image from `library/` (and records defaults in `.deleted_defaults.json`) |
| `/api/cycle/start` / `/api/cycle/stop` | `POST` | Starts or stops rotating through `≥ 2` selected images every `≥ 0.5s` |
| `/api/countdown/start` / `/api/countdown/stop` | `POST` | Starts or stops the `1,024`-pixel graffiti countdown timer |
| `/api/generate` | `POST` | Generates an icon via Vertex AI Nano Banana and saves it to `library/` |
| `/api/upload` | `POST` | Accepts a base64 image and saves it as a PNG in `library/` |
