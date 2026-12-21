# iDotMatrix Companion

A lightweight, zero-framework-dependency Python web app for controlling your iDotMatrix LED pixel display.

![iDotMatrix Companion Screenshot](screenshot.png)

## Features

1. **Pre-defined Picture Library (on a Black Screen)**
   - **Antigravity** (`library/antigravity.png`)
   - **Google Cloud** (`library/google-cloud.png`)
   - **Google G** (`library/google-g.png`)
   - **Red Heart** (`library/red-heart.png`)
   - **Thumbs Up** (`library/thumbs-up.png`)
   - One-click display using `client.image.set_mode(ImageMode.EnableDIY)` + `client.image.upload_image_file()` (`LANCZOS` anti-aliased scaling on a black background), plus browser upload to add more pictures to the library.
   - **Ad-Hoc Image Generation (Nano Banana)**: Generate new black-background icons straight into the library via Vertex AI `gemini-nano-banana-3` using your local `gcloud` credentials (`gcloud auth login` / `gcloud auth application-default login` and configured project).
   - **Multi-Picture Cycling**: Select multiple pictures from the library (showing cycle order `#1`, `#2`, ...) and cycle through them automatically with a configurable delay in seconds.

2. **Full-Screen LED Pixel Countdown Timer**
   - Enters DIY mode once (`ImageMode.EnableDIY`) and lights up all pixels (`1,024` pixels on `32x32`) in your chosen color.
   - Turns pixels black (`(0, 0, 0)`) one after another aligned to `time.monotonic()` using `client.graffiti.set_pixels()` so **no upload/link icon** is ever shown between updates.
   - Real-time web progress bar showing remaining time and remaining lit pixels, with instant Stop/Cancel support.

## Quick Start

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
python app.py
```

Then open **http://127.0.0.1:8080** in your browser.

### CLI Options

```bash
# Auto-discovers your iDotMatrix display by default, or pass --mac / BLE UUID:
python app.py --host 127.0.0.1 --port 8080
```

### Nano Banana Image Generation Configuration

By default, image generation uses `gemini-nano-banana-3` on Vertex AI `locations/global` with your active `gcloud` project and access token. You can optionally override these with environment variables:

```bash
export GOOGLE_CLOUD_PROJECT=your-project-id   # defaults to `gcloud config get-value project`
export NANO_BANANA_MODEL=gemini-nano-banana-3 # optional override
export VERTEX_LOCATION=global                 # optional override
```
