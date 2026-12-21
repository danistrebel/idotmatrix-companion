"""
iDotMatrix Companion Web Application.

Provides a lightweight web frontend and JSON API to:
1. Display pictures from a pre-defined library (Google Cloud, Google G, Antigravity) on a black screen.
2. Run a full-screen LED pixel countdown timer (using DIY + Graffiti mode so no upload/link icon appears).
"""

import argparse
import asyncio
import base64
import io
import json
import logging
import mimetypes
import os
import re
import shutil
import ssl
import subprocess
import threading
import time
import urllib.error
import urllib.request
from itertools import islice
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from PIL import Image

from idotmatrix import IDotMatrixClient, ScreenSize
from idotmatrix.modules.graffiti import MAX_PIXEL_LIST_LENGTH
from idotmatrix.modules.image import ImageMode
from idotmatrix.util import color_utils

from init_library import (
    LIBRARY_DIR,
    ensure_library,
    mark_default_deleted,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s :: %(levelname)s :: %(name)s :: %(message)s",
    datefmt="%H:%M:%S",
)
logging.getLogger("bleak").setLevel(logging.WARNING)
logger = logging.getLogger("idotmatrix_companion")


DEFAULT_NANO_BANANA_MODEL = os.environ.get("NANO_BANANA_MODEL", "gemini-nano-banana-3")
DEFAULT_VERTEX_LOCATION = os.environ.get("VERTEX_LOCATION", "global")
PIXEL_ART_32_PROMPT_SUFFIX = (
    " Render strictly as a crisp 32x32 pixel art grid image (only 32 by 32 logical pixels), "
    "hard square pixel edges, no anti-aliasing, no blur, no smooth gradients, limited bold palette, "
    "centered subject scaled up cleanly with sharp nearest-neighbor pixels."
)
FLAT_ICON_TRANSPARENT_SUFFIX = (
    " Flat minimalist icon style, vibrant high-contrast colors, crisp silhouette edges, "
    "centered subject with slight padding, no text, isolated subject with no drop shadows or background elements."
)
FLAT_ICON_BLACK_BG_SUFFIX = (
    " Flat minimalist icon style, vibrant high-contrast colors, crisp silhouette edges, "
    "centered subject with slight padding, no text, on a solid pure black (#000000) background."
)


def _build_ssl_context() -> ssl.SSLContext:
    """Create a verified TLS context, falling back to system CA bundles on macOS Python builds."""
    paths = ssl.get_default_verify_paths()
    if paths.cafile or paths.capath or os.environ.get("SSL_CERT_FILE"):
        return ssl.create_default_context()
    for candidate in ("/etc/ssl/cert.pem", "/etc/ssl/certs/ca-certificates.crt"):
        if os.path.exists(candidate):
            return ssl.create_default_context(cafile=candidate)
    try:
        import certifi  # type: ignore[import-not-found]

        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


def _slugify_name(raw: str, fallback: str = "generated") -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", raw.lower()).strip("-")
    slug = re.sub(r"-{2,}", "-", slug)[:40].strip("-")
    return slug or fallback


def _unique_library_filename(base_slug: str) -> str:
    candidate = f"{base_slug}.png"
    if not (LIBRARY_DIR / candidate).exists():
        return candidate
    for idx in range(2, 1000):
        candidate = f"{base_slug}-{idx}.png"
        if not (LIBRARY_DIR / candidate).exists():
            return candidate
    return f"{base_slug}-{int(time.time())}.png"


class NanoBananaGenerator:
    """Generates square black-background PNG icons via Vertex AI Nano Banana using local gcloud credentials."""

    def __init__(
        self,
        model: str = DEFAULT_NANO_BANANA_MODEL,
        location: str = DEFAULT_VERTEX_LOCATION,
        project: str | None = None,
    ) -> None:
        self.model = model
        self.location = location
        self._explicit_project = project or os.environ.get("GOOGLE_CLOUD_PROJECT") or os.environ.get("GCLOUD_PROJECT")
        self._cached_project: str | None = None
        self._cached_token: str | None = None
        self._token_expires_at: float = 0.0
        self._auth_lock = threading.Lock()
        self._ssl_ctx = _build_ssl_context()

    def _gcloud_bin(self) -> str:
        gcloud = shutil.which("gcloud")
        if not gcloud:
            raise RuntimeError(
                "gcloud CLI not found on PATH. Install Google Cloud CLI and run 'gcloud auth login'."
            )
        return gcloud

    def _get_project(self) -> str:
        if self._explicit_project:
            return self._explicit_project.strip()
        with self._auth_lock:
            if self._cached_project:
                return self._cached_project
            gcloud = self._gcloud_bin()
            proc = subprocess.run(
                [gcloud, "config", "get-value", "project"],
                capture_output=True,
                text=True,
                timeout=15,
            )
            project = proc.stdout.strip()
            if proc.returncode != 0 or not project or project == "(unset)":
                raise RuntimeError(
                    "No Google Cloud project configured. Run 'gcloud config set project PROJECT_ID' "
                    "or set GOOGLE_CLOUD_PROJECT."
                )
            self._cached_project = project
            return project

    def _get_access_token(self, force_refresh: bool = False) -> str:
        with self._auth_lock:
            now = time.monotonic()
            if not force_refresh and self._cached_token and now < self._token_expires_at:
                return self._cached_token

            gcloud = self._gcloud_bin()
            errors: list[str] = []
            for args in (
                [gcloud, "auth", "print-access-token"],
                [gcloud, "auth", "application-default", "print-access-token"],
            ):
                proc = subprocess.run(args, capture_output=True, text=True, timeout=20)
                token = proc.stdout.strip()
                if proc.returncode == 0 and token:
                    self._cached_token = token
                    self._token_expires_at = now + 45 * 60
                    return token
                err = proc.stderr.strip() or f"exit code {proc.returncode}"
                errors.append(f"{' '.join(args[1:])}: {err}")

            raise RuntimeError(
                "Could not obtain local gcloud credentials. Run 'gcloud auth login' or "
                "'gcloud auth application-default login'. Details: " + "; ".join(errors)
            )

    def _build_endpoint(self, project: str) -> str:
        host = (
            "aiplatform.googleapis.com"
            if self.location == "global"
            else f"{self.location}-aiplatform.googleapis.com"
        )
        return (
            f"https://{host}/v1/projects/{project}/locations/{self.location}"
            f"/publishers/google/models/{self.model}:generateContent"
        )

    def _build_payload(
        self,
        prompt: str,
        pixel_art_32: bool,
        flat_black_bg: bool,
    ) -> dict[str, Any]:
        final_prompt = prompt.strip()
        is_nb3 = self.model.startswith("gemini-nano-banana-3")

        if pixel_art_32:
            final_prompt = f"{final_prompt}{PIXEL_ART_32_PROMPT_SUFFIX}"
        if flat_black_bg:
            final_prompt = (
                f"{final_prompt}"
                f"{FLAT_ICON_TRANSPARENT_SUFFIX if is_nb3 else FLAT_ICON_BLACK_BG_SUFFIX}"
            )

        image_config: dict[str, Any] = {
            "imageOutputOptions": {"mimeType": "image/png"},
        }
        if is_nb3 and pixel_art_32:
            # Custom dimensions are mutually exclusive with aspectRatio; 512x512 is an exact 16x multiple of 32x32.
            image_config["imageSize"] = "512x512"
        else:
            image_config["aspectRatio"] = "1:1"
            image_config["imageSize"] = "1K"

        gen_config: dict[str, Any] = {
            "responseModalities": ["IMAGE"],
            "imageConfig": image_config,
        }
        if is_nb3:
            gen_config["thinkingConfig"] = {"thinkingLevel": "MINIMAL", "includeThoughts": False}
            if flat_black_bg:
                image_config["background"] = "TRANSPARENT"

        return {
            "contents": [{"role": "user", "parts": [{"text": final_prompt}]}],
            "generationConfig": gen_config,
        }

    def generate_to_library(
        self,
        prompt: str,
        name: str = "",
        pixel_art_32: bool = True,
        flat_black_bg: bool = True,
        size: int = 512,
    ) -> str:
        prompt = prompt.strip()
        if not prompt:
            raise ValueError("Please enter an image prompt.")
        if len(prompt) > 1000:
            raise ValueError("Prompt must be 1000 characters or fewer.")

        project = self._get_project()
        url = self._build_endpoint(project)
        body = json.dumps(self._build_payload(prompt, pixel_art_32, flat_black_bg)).encode("utf-8")

        response_json: dict[str, Any] | None = None
        for attempt in range(2):
            token = self._get_access_token(force_refresh=(attempt == 1))
            req = urllib.request.Request(
                url,
                data=body,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json; charset=utf-8",
                    "x-goog-user-project": project,
                },
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=90, context=self._ssl_ctx) as resp:
                    response_json = json.loads(resp.read().decode("utf-8"))
                break
            except urllib.error.HTTPError as exc:
                raw_err = exc.read().decode("utf-8", errors="replace")
                if exc.code == 401 and attempt == 0:
                    continue
                message = raw_err[:400]
                try:
                    err_obj = json.loads(raw_err)
                    message = err_obj.get("error", {}).get("message", message)
                except Exception:
                    pass
                raise RuntimeError(f"Vertex AI ({self.model}) error {exc.code}: {message}") from exc
            except urllib.error.URLError as exc:
                raise RuntimeError(f"Network error calling Vertex AI: {exc.reason}") from exc

        if response_json is None:
            raise RuntimeError("Vertex AI request returned no response.")

        image_bytes: bytes | None = None
        for cand in response_json.get("candidates", []):
            for part in cand.get("content", {}).get("parts", []):
                inline = part.get("inlineData")
                if inline and inline.get("data"):
                    image_bytes = base64.b64decode(inline["data"])
                    break
            if image_bytes:
                break

        if not image_bytes:
            raise RuntimeError("Nano Banana did not return an image. Try refining your prompt.")

        LIBRARY_DIR.mkdir(parents=True, exist_ok=True)
        raw_name = name.strip() if name and name.strip() else " ".join(prompt.split()[:4])
        filename = _unique_library_filename(_slugify_name(raw_name))
        target_path = (LIBRARY_DIR / filename).resolve()
        if target_path.parent != LIBRARY_DIR.resolve():
            raise ValueError("Invalid generated filename.")

        with Image.open(io.BytesIO(image_bytes)) as img:
            rgba = img.convert("RGBA")
            w, h = rgba.size
            side = max(w, h)
            square = Image.new("RGBA", (side, side), (0, 0, 0, 0))
            square.paste(rgba, ((side - w) // 2, (side - h) // 2), rgba)
            bg = Image.new("RGBA", (side, side), (0, 0, 0, 255))
            composited = Image.alpha_composite(bg, square).convert("RGB")
            if pixel_art_32:
                # Snap to an exact 32x32 pixel grid and scale back up sharply with nearest-neighbor.
                grid_32 = composited.resize((32, 32), Image.Resampling.BOX)
                final_img = grid_32.resize((size, size), Image.Resampling.NEAREST)
            else:
                final_img = composited.resize((size, size), Image.Resampling.LANCZOS)
            final_img.save(target_path, "PNG")

        logger.info("Generated library image %s using %s", filename, self.model)
        return filename


class CompanionController:
    """Manages the iDotMatrix BLE connection, picture display, and pixel countdown task."""

    def __init__(self, mac_address: str | None = None, screen_size: ScreenSize | None = None) -> None:
        self.mac_address = mac_address
        self.default_screen_size = screen_size
        self.client: IDotMatrixClient | None = None
        self._ble_lock = asyncio.Lock()
        self.busy = False
        self.active_mode: str = "idle"
        self.active_picture: str | None = None
        self.status_message: str = "Ready"

        # Countdown state
        self._countdown_task: asyncio.Task[None] | None = None
        self.countdown_running: bool = False
        self.countdown_total_seconds: float = 0.0
        self.countdown_elapsed_seconds: float = 0.0
        self.countdown_total_pixels: int = 0
        self.countdown_cleared_pixels: int = 0
        self.countdown_color: str = "#00ff00"

        # Picture cycle (slideshow) state
        self._cycle_task: asyncio.Task[None] | None = None
        self.cycle_running: bool = False
        self.cycle_pictures: list[str] = []
        self.cycle_delay_seconds: float = 5.0
        self.cycle_current_index: int = 0

    @property
    def is_connected(self) -> bool:
        return (
            self.client is not None
            and self.client._connection_manager is not None
            and self.client._connection_manager.is_connected()
        )

    async def ensure_connected(self) -> IDotMatrixClient:
        if self.is_connected and self.client is not None:
            return self.client

        self.status_message = "Connecting to iDotMatrix display..."
        logger.info("Connecting to iDotMatrix display (mac=%s)...", self.mac_address or "auto-discover")
        self.client = IDotMatrixClient(
            screen_size=self.default_screen_size,
            mac_address=self.mac_address,
            install_signal_handlers=False,
        )
        await self.client.connect()
        if self.client._connection_manager.address:
            self.mac_address = self.client._connection_manager.address
        self.status_message = f"Connected ({self.screen_size_label})"
        return self.client

    @property
    def screen_size_label(self) -> str:
        if self.client is not None and self.client.screen_size_known:
            w, h = self.client.screen_size.value
            return f"{w}x{h}"
        if self.default_screen_size is not None:
            w, h = self.default_screen_size.value
            return f"{w}x{h}"
        return "auto"

    async def disconnect(self) -> None:
        await self.stop_countdown()
        await self.stop_cycle()
        if self.client is not None:
            await self.client.disconnect()
        self.active_mode = "idle"
        self.status_message = "Disconnected"

    async def set_brightness(self, brightness: int) -> None:
        brightness = max(5, min(100, int(brightness)))
        async with self._ble_lock:
            client = await self.ensure_connected()
            await client.set_brightness(brightness)
            self.status_message = f"Brightness set to {brightness}%"

    async def show_picture(self, filename: str) -> None:
        file_path = (LIBRARY_DIR / Path(filename).name).resolve()
        if not file_path.exists() or file_path.parent != LIBRARY_DIR.resolve():
            raise FileNotFoundError(f"Picture '{filename}' not found in library")

        await self.stop_countdown()
        await self.stop_cycle()
        self.busy = True
        self.status_message = f"Sending {filename} to display..."
        try:
            async with self._ble_lock:
                client = await self.ensure_connected()
                await client.image.set_mode(ImageMode.EnableDIY)
                await client.image.upload_image_file(
                    file_path=file_path,
                    background_color=(0, 0, 0),
                )
            self.active_mode = "picture"
            self.active_picture = file_path.name
            self.status_message = f"Showing {file_path.name}"
        finally:
            self.busy = False

    async def delete_picture(self, filename: str) -> str:
        safe_name = Path(filename).name
        if not safe_name:
            raise ValueError("Missing picture filename")
        file_path = (LIBRARY_DIR / safe_name).resolve()
        if file_path.parent != LIBRARY_DIR.resolve() or not file_path.exists():
            raise FileNotFoundError(f"Picture '{safe_name}' not found in library")

        if self.cycle_running and file_path.name in self.cycle_pictures:
            await self.stop_cycle()

        file_path.unlink()
        mark_default_deleted(file_path.name)

        if self.active_picture == file_path.name:
            self.active_picture = None
            if self.active_mode == "picture":
                self.active_mode = "idle"
        self.status_message = f"Removed {file_path.name} from library"
        logger.info("Removed picture %s from library", file_path.name)
        return file_path.name

    async def start_cycle(self, pictures: list[str], delay_seconds: float = 5.0) -> None:
        if delay_seconds < 0.5:
            raise ValueError("Cycle delay must be at least 0.5 seconds")

        file_paths: list[Path] = []
        for pic in pictures:
            if not pic:
                continue
            fp = (LIBRARY_DIR / Path(pic).name).resolve()
            if not fp.exists() or fp.parent != LIBRARY_DIR.resolve():
                raise FileNotFoundError(f"Picture '{pic}' not found in library")
            file_paths.append(fp)

        if len(file_paths) < 2:
            raise ValueError("Please select at least 2 pictures to cycle through")

        await self.stop_countdown()
        await self.stop_cycle()

        self.cycle_pictures = [fp.name for fp in file_paths]
        self.cycle_delay_seconds = float(delay_seconds)
        self.cycle_current_index = 0
        self.cycle_running = True
        self.active_mode = "cycle"
        self.active_picture = self.cycle_pictures[0]

        self._cycle_task = asyncio.create_task(
            self._run_picture_cycle(file_paths=file_paths, delay_seconds=float(delay_seconds))
        )

    async def stop_cycle(self) -> None:
        if self._cycle_task is not None and not self._cycle_task.done():
            self._cycle_task.cancel()
            try:
                await self._cycle_task
            except asyncio.CancelledError:
                pass
        self._cycle_task = None
        if self.cycle_running:
            self.cycle_running = False
            self.busy = False
            if self.active_mode == "cycle":
                self.active_mode = "picture" if self.active_picture else "idle"
            self.status_message = "Picture cycling stopped"

    async def _run_picture_cycle(self, file_paths: list[Path], delay_seconds: float) -> None:
        try:
            total = len(file_paths)
            idx = 0
            while True:
                file_path = file_paths[idx]
                self.cycle_current_index = idx
                self.busy = True
                self.status_message = f"Cycling ({idx + 1}/{total}): Sending {file_path.name}..."
                try:
                    async with self._ble_lock:
                        client = await self.ensure_connected()
                        await client.image.set_mode(ImageMode.EnableDIY)
                        await client.image.upload_image_file(
                            file_path=file_path,
                            background_color=(0, 0, 0),
                        )
                    self.active_mode = "cycle"
                    self.active_picture = file_path.name
                    self.status_message = (
                        f"Cycling ({idx + 1}/{total}): Showing {file_path.name} "
                        f"(every {delay_seconds:g}s)"
                    )
                finally:
                    self.busy = False

                await asyncio.sleep(delay_seconds)
                idx = (idx + 1) % total
        except asyncio.CancelledError:
            logger.info("Picture cycle cancelled")
            raise
        except Exception as exc:
            logger.exception("Picture cycle failed")
            self.cycle_running = False
            self.busy = False
            self.status_message = f"Cycle error: {exc}"

    async def start_countdown(self, total_seconds: float, color_hex: str = "#00ff00") -> None:
        if total_seconds <= 0:
            raise ValueError("Countdown duration must be greater than 0 seconds")

        await self.stop_countdown()
        await self.stop_cycle()
        color_rgb = color_utils.parse_color_rgb(color_hex)
        self.countdown_color = color_hex
        self.countdown_total_seconds = float(total_seconds)
        self.countdown_elapsed_seconds = 0.0
        self.countdown_cleared_pixels = 0
        self.countdown_running = True
        self.active_mode = "countdown"
        self.active_picture = None

        self._countdown_task = asyncio.create_task(
            self._run_pixel_countdown(total_seconds=float(total_seconds), color=color_rgb)
        )

    async def stop_countdown(self) -> None:
        if self._countdown_task is not None and not self._countdown_task.done():
            self._countdown_task.cancel()
            try:
                await self._countdown_task
            except asyncio.CancelledError:
                pass
        self._countdown_task = None
        if self.countdown_running:
            self.countdown_running = False
            self.status_message = "Countdown stopped"

    async def _run_pixel_countdown(self, total_seconds: float, color: tuple[int, int, int]) -> None:
        try:
            async with self._ble_lock:
                client = await self.ensure_connected()
                width, height = client.screen_size.value
                all_pixels = [(x, y) for y in range(height) for x in range(width)]
                total_pixels = len(all_pixels)
                self.countdown_total_pixels = total_pixels
                self.status_message = f"Lighting up all {total_pixels} pixels..."

                # 1. Enter DIY mode once and light up all pixels in 255-pixel batches (no upload icon)
                await client.image.set_mode(ImageMode.EnableDIY)
                it = iter(all_pixels)
                while chunk := list(islice(it, MAX_PIXEL_LIST_LENGTH)):
                    await client.graffiti.set_pixels(color, chunk)

            logger.info(
                "All %d pixels lit. Running %.1fs countdown (%.3fs/pixel)...",
                total_pixels,
                total_seconds,
                total_seconds / total_pixels,
            )
            start = time.monotonic()
            cleared = 0

            while cleared < total_pixels:
                next_target_time = start + ((cleared + 1) / total_pixels) * total_seconds
                now = time.monotonic()
                self.countdown_elapsed_seconds = min(total_seconds, now - start)
                sleep_duration = next_target_time - now
                if sleep_duration > 0:
                    await asyncio.sleep(sleep_duration)

                elapsed = time.monotonic() - start
                self.countdown_elapsed_seconds = min(total_seconds, elapsed)
                target_cleared = min(
                    total_pixels,
                    max(cleared + 1, int((elapsed / total_seconds) * total_pixels)),
                )
                to_clear = all_pixels[cleared:target_cleared]

                async with self._ble_lock:
                    client = await self.ensure_connected()
                    it_clear = iter(to_clear)
                    while chunk := list(islice(it_clear, MAX_PIXEL_LIST_LENGTH)):
                        await client.graffiti.set_pixels((0, 0, 0), chunk)

                cleared = target_cleared
                self.countdown_cleared_pixels = cleared
                lit = total_pixels - cleared
                rem = max(0.0, total_seconds - (time.monotonic() - start))
                mins, secs = divmod(int(round(rem)), 60)
                self.status_message = f"Countdown: {mins:02d}:{secs:02d} left ({lit}/{total_pixels} px lit)"

            self.countdown_elapsed_seconds = total_seconds
            self.countdown_running = False
            self.active_mode = "idle"
            self.status_message = "Countdown finished (0 pixels lit)"
            logger.info("Countdown complete!")
        except asyncio.CancelledError:
            logger.info("Countdown cancelled")
            raise
        except Exception as exc:
            logger.exception("Countdown failed")
            self.countdown_running = False
            self.status_message = f"Countdown error: {exc}"

    def get_state(self) -> dict[str, Any]:
        total_px = self.countdown_total_pixels or 1024
        cleared_px = self.countdown_cleared_pixels
        lit_px = max(0, total_px - cleared_px) if (self.countdown_running or cleared_px > 0) else 0
        rem_sec = max(0.0, self.countdown_total_seconds - self.countdown_elapsed_seconds)
        percent = (
            min(100.0, (self.countdown_elapsed_seconds / self.countdown_total_seconds) * 100.0)
            if self.countdown_total_seconds > 0
            else 0.0
        )
        return {
            "connected": self.is_connected,
            "device_address": self.mac_address,
            "screen_size": self.screen_size_label,
            "busy": self.busy,
            "active_mode": self.active_mode,
            "active_picture": self.active_picture,
            "status_message": self.status_message,
            "countdown": {
                "running": self.countdown_running,
                "total_seconds": self.countdown_total_seconds,
                "elapsed_seconds": round(self.countdown_elapsed_seconds, 1),
                "remaining_seconds": round(rem_sec, 1),
                "total_pixels": total_px,
                "cleared_pixels": cleared_px,
                "lit_pixels": lit_px,
                "percent": round(percent, 1),
                "color": self.countdown_color,
            },
            "cycle": {
                "running": self.cycle_running,
                "pictures": self.cycle_pictures,
                "delay_seconds": self.cycle_delay_seconds,
                "current_index": self.cycle_current_index,
                "current_picture": self.active_picture if self.cycle_running else None,
            },
            "library": ensure_library(),
        }


INDEX_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>iDotMatrix Companion</title>
  <style>
    :root {
      --bg: #0d1117;
      --panel: #161b22;
      --border: #30363d;
      --text: #e6edf3;
      --muted: #8b949e;
      --accent: #4285f4;
      --green: #34a853;
      --red: #ea4335;
      --yellow: #fbbc05;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      padding: 24px 16px 48px;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background: var(--bg);
      color: var(--text);
    }
    .container {
      max-width: 880px;
      margin: 0 auto;
      display: flex;
      flex-direction: column;
      gap: 20px;
    }
    header {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      padding: 16px 20px;
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 12px;
    }
    .title-group h1 {
      margin: 0;
      font-size: 1.25rem;
      display: flex;
      align-items: center;
      gap: 10px;
    }
    .badge {
      font-size: 0.78rem;
      padding: 3px 10px;
      border-radius: 999px;
      font-weight: 600;
      background: #21262d;
      border: 1px solid var(--border);
    }
    .badge.online {
      background: rgba(52, 168, 83, 0.18);
      color: #56d364;
      border-color: rgba(52, 168, 83, 0.45);
    }
    .status-line {
      margin-top: 4px;
      font-size: 0.88rem;
      color: var(--muted);
    }
    .controls-row {
      display: flex;
      align-items: center;
      gap: 10px;
      flex-wrap: wrap;
    }
    .card {
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 20px;
    }
    .card h2 {
      margin: 0 0 6px;
      font-size: 1.1rem;
    }
    .card p.sub {
      margin: 0 0 16px;
      font-size: 0.88rem;
      color: var(--muted);
    }
    .library-grid {
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(190px, 1fr));
      gap: 16px;
    }
    .pic-card {
      background: #090d11;
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 12px 14px 14px;
      display: flex;
      flex-direction: column;
      align-items: center;
      gap: 10px;
      transition: border-color 0.15s, box-shadow 0.15s, transform 0.15s;
      position: relative;
    }
    .pic-card.selected {
      border-color: rgba(66, 133, 244, 0.75);
      background: #0d1522;
    }
    .pic-card.active {
      border-color: var(--green);
      box-shadow: 0 0 0 1px var(--green);
    }
    .pic-card-top {
      width: 100%;
      display: flex;
      align-items: center;
      justify-content: space-between;
      font-size: 0.78rem;
      color: var(--muted);
      cursor: pointer;
      user-select: none;
    }
    .pic-select-label {
      display: flex;
      align-items: center;
      gap: 6px;
      cursor: pointer;
      font-weight: 500;
      color: var(--text);
    }
    .pic-select-label input[type="checkbox"] {
      width: 15px;
      height: 15px;
      accent-color: var(--accent);
      cursor: pointer;
      margin: 0;
    }
    .pic-order-badge {
      font-size: 0.72rem;
      font-weight: 700;
      padding: 2px 7px;
      border-radius: 999px;
      background: rgba(66, 133, 244, 0.22);
      color: #79b8ff;
      border: 1px solid rgba(66, 133, 244, 0.45);
    }
    .pic-active-badge {
      font-size: 0.72rem;
      font-weight: 700;
      padding: 2px 7px;
      border-radius: 999px;
      background: rgba(52, 168, 83, 0.2);
      color: #56d364;
      border: 1px solid rgba(52, 168, 83, 0.45);
    }
    .pic-preview {
      width: 112px;
      height: 112px;
      background: #000;
      border-radius: 8px;
      border: 1px solid #222;
      display: flex;
      align-items: center;
      justify-content: center;
      overflow: hidden;
      cursor: pointer;
    }
    .pic-preview img {
      width: 100%;
      height: 100%;
      object-fit: contain;
      image-rendering: auto;
    }
    .pic-title {
      font-weight: 600;
      font-size: 0.95rem;
      text-align: center;
    }
    .pic-remove-btn {
      width: 24px;
      height: 24px;
      padding: 0;
      border-radius: 6px;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      color: var(--muted);
      background: transparent;
      border: 1px solid transparent;
      line-height: 1;
    }
    .pic-remove-btn svg {
      width: 14px;
      height: 14px;
      display: block;
    }
    .pic-remove-btn:hover:not(:disabled) {
      background: rgba(234, 67, 53, 0.16);
      border-color: rgba(234, 67, 53, 0.45);
      color: #ff7b72;
    }
    .cycle-panel {
      margin-top: 16px;
      padding: 14px 16px;
      border-radius: 10px;
      background: #090d11;
      border: 1px solid var(--border);
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
    }
    .cycle-left {
      display: flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
    }
    .cycle-right {
      display: flex;
      align-items: center;
      gap: 10px;
      flex-wrap: wrap;
    }
    .cycle-status-text {
      font-size: 0.85rem;
      color: var(--muted);
      margin-left: 4px;
    }
    .cycle-status-text.running {
      color: #56d364;
      font-weight: 600;
    }
    button {
      cursor: pointer;
      font: inherit;
      font-size: 0.88rem;
      font-weight: 600;
      padding: 8px 14px;
      border-radius: 8px;
      border: 1px solid var(--border);
      background: #21262d;
      color: var(--text);
      transition: background 0.15s, opacity 0.15s;
    }
    button.sm {
      font-size: 0.8rem;
      padding: 5px 10px;
    }
    button:hover:not(:disabled) {
      background: #30363d;
    }
    button:disabled {
      opacity: 0.5;
      cursor: not-allowed;
    }
    button.primary {
      background: var(--accent);
      border-color: var(--accent);
      color: #fff;
    }
    button.primary:hover:not(:disabled) {
      background: #3367d6;
    }
    button.success {
      background: var(--green);
      border-color: var(--green);
      color: #fff;
    }
    button.danger {
      background: var(--red);
      border-color: var(--red);
      color: #fff;
    }
    .preset-row {
      display: flex;
      gap: 8px;
      flex-wrap: wrap;
      margin-bottom: 14px;
    }
    .countdown-form {
      display: flex;
      flex-wrap: wrap;
      gap: 12px;
      align-items: flex-end;
    }
    .field {
      display: flex;
      flex-direction: column;
      gap: 4px;
      font-size: 0.82rem;
      color: var(--muted);
    }
    .inline-field {
      display: flex;
      align-items: center;
      gap: 6px;
      font-size: 0.84rem;
      color: var(--muted);
    }
    input[type="number"], input[type="text"] {
      background: #0d1117;
      border: 1px solid var(--border);
      color: var(--text);
      border-radius: 6px;
      padding: 7px 10px;
      width: 90px;
      font-size: 0.95rem;
    }
    input[type="color"] {
      background: #0d1117;
      border: 1px solid var(--border);
      border-radius: 6px;
      width: 48px;
      height: 35px;
      padding: 2px;
      cursor: pointer;
    }
    .progress-box {
      margin-top: 16px;
      padding: 14px;
      border-radius: 8px;
      background: #090d11;
      border: 1px solid var(--border);
    }
    .progress-header {
      display: flex;
      justify-content: space-between;
      font-size: 0.9rem;
      margin-bottom: 8px;
    }
    .progress-bar-outer {
      width: 100%;
      height: 12px;
      background: #21262d;
      border-radius: 999px;
      overflow: hidden;
    }
    .progress-bar-inner {
      height: 100%;
      width: 0%;
      background: var(--green);
      transition: width 0.25s linear;
    }
    .upload-row {
      margin-top: 16px;
      padding-top: 14px;
      border-top: 1px solid var(--border);
      display: flex;
      align-items: center;
      justify-content: space-between;
      flex-wrap: wrap;
      gap: 10px;
      font-size: 0.85rem;
      color: var(--muted);
    }
    .generate-panel {
      margin-top: 16px;
      padding: 14px 16px;
      border-radius: 10px;
      background: #090d11;
      border: 1px solid var(--border);
      display: flex;
      flex-direction: column;
      gap: 10px;
    }
    .generate-header {
      display: flex;
      align-items: center;
      justify-content: space-between;
      flex-wrap: wrap;
      gap: 8px;
      font-size: 0.9rem;
      font-weight: 600;
      color: var(--text);
    }
    .generate-row {
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      align-items: center;
    }
    .generate-row input[type="text"].prompt-input {
      flex: 1 1 280px;
      width: auto;
    }
    .generate-row input[type="text"].name-input {
      flex: 0 1 160px;
      width: auto;
    }
    .generate-status {
      font-size: 0.82rem;
      color: var(--muted);
      min-height: 1.1em;
    }
    .generate-status.error {
      color: #ff7b72;
    }
    .generate-status.success {
      color: #56d364;
    }
  </style>
</head>
<body>
  <div class="container">
    <header>
      <div class="title-group">
        <h1>
          iDotMatrix Companion
          <span id="connBadge" class="badge">Disconnected</span>
        </h1>
        <div id="statusText" class="status-line">Ready</div>
      </div>
      <div class="controls-row">
        <label style="font-size:0.84rem; color:var(--muted); display:flex; align-items:center; gap:6px;">
          Brightness
          <input id="brightnessSlider" type="range" min="5" max="100" value="80" onchange="setBrightness(this.value)" />
        </label>
        <button id="connectBtn" onclick="toggleConnection()">Connect</button>
      </div>
    </header>

    <section class="card">
      <h2>Picture Library (Black Screen)</h2>
      <p class="sub">
        Click <strong>Show on Display</strong> for a single picture, or check multiple pictures below to cycle through them automatically.
      </p>
      <div id="libraryGrid" class="library-grid"></div>

      <div class="cycle-panel">
        <div class="cycle-left">
          <button class="sm" onclick="selectAllPictures()">Select All</button>
          <button class="sm" onclick="clearSelectedPictures()">Clear</button>
          <span id="cycleStatusLabel" class="cycle-status-text">0 selected (pick at least 2 to cycle)</span>
        </div>
        <div class="cycle-right">
          <label class="inline-field" for="cycleDelay">
            Delay (sec)
            <input id="cycleDelay" type="number" min="0.5" max="3600" step="0.5" value="5" style="width:78px;" />
          </label>
          <button id="startCycleBtn" class="success" onclick="startCycle()" disabled>
            Cycle Selected
          </button>
          <button id="stopCycleBtn" class="danger" onclick="stopCycle()" disabled>
            Stop Cycling
          </button>
        </div>
      </div>

      <div class="generate-panel">
        <div class="generate-header">
          <span>Generate Image with Nano Banana</span>
        </div>
        <div class="generate-row">
          <input
            type="text"
            id="genPrompt"
            class="prompt-input"
            placeholder="Describe an icon (e.g. bright coffee mug, pixel rocket, glowing star)..."
            onkeydown="if (event.key === 'Enter') generateImage()"
          />
          <input
            type="text"
            id="genName"
            class="name-input"
            placeholder="Optional name"
            onkeydown="if (event.key === 'Enter') generateImage()"
          />
          <button id="generateBtn" class="primary" onclick="generateImage()">Generate Image</button>
        </div>
        <div class="generate-row" style="justify-content:space-between;">
          <div style="display:flex; flex-wrap:wrap; gap:14px; align-items:center;">
            <label class="inline-field" for="genPixelArt32" style="cursor:pointer;">
              <input type="checkbox" id="genPixelArt32" checked style="accent-color:var(--accent);" />
              32&times;32 pixel image (scaled up)
            </label>
            <label class="inline-field" for="genFlatBlackBg" style="cursor:pointer;">
              <input type="checkbox" id="genFlatBlackBg" checked style="accent-color:var(--accent);" />
              Flat icon &amp; black background
            </label>
          </div>
          <span id="genStatus" class="generate-status"></span>
        </div>
      </div>

      <div class="upload-row">
        <span>Add custom image to library:</span>
        <div style="display:flex; gap:8px; align-items:center;">
          <input type="file" id="uploadInput" accept="image/*" style="font-size:0.82rem;" />
          <button onclick="uploadImage()">Add to Library</button>
        </div>
      </div>
    </section>

    <section class="card">
      <h2>LED Pixel Countdown Timer</h2>
      <p class="sub">
        Lights up all pixels in DIY mode and turns them black one by one over the total time without showing any upload/link icon.
      </p>
      <div class="preset-row">
        <button onclick="setPreset(1, 0)">1 min</button>
        <button onclick="setPreset(2, 0)">2 min</button>
        <button onclick="setPreset(5, 0)">5 min</button>
        <button onclick="setPreset(15, 0)">15 min</button>
        <button onclick="setPreset(30, 0)">30 min</button>
        <button onclick="setPreset(60, 0)">60 min</button>
      </div>
      <div class="countdown-form">
        <div class="field">
          <label for="cdMinutes">Minutes</label>
          <input id="cdMinutes" type="number" min="0" max="999" value="60" />
        </div>
        <div class="field">
          <label for="cdSeconds">Seconds</label>
          <input id="cdSeconds" type="number" min="0" max="59" value="0" />
        </div>
        <div class="field">
          <label for="cdColor">Pixel Color</label>
          <input id="cdColor" type="color" value="#00ff00" />
        </div>
        <button class="success" onclick="startCountdown()">Start Countdown</button>
        <button id="stopCdBtn" class="danger" onclick="stopCountdown()" disabled>Stop</button>
      </div>

      <div class="progress-box">
        <div class="progress-header">
          <span id="cdTimeLabel">Idle</span>
          <span id="cdPixelLabel">0 / 1024 pixels lit</span>
        </div>
        <div class="progress-bar-outer">
          <div id="cdProgressBar" class="progress-bar-inner"></div>
        </div>
      </div>
    </section>
  </div>

  <script>
    let currentLibraryJson = "";
    let cachedLibrary = [];
    let selectedPictures = [];
    let latestActivePic = null;
    let latestCycleState = { running: false, pictures: [], delay_seconds: 5, current_index: 0 };
    let syncedInitialCycle = false;

    function formatTime(sec) {
      sec = Math.max(0, Math.round(sec));
      const m = Math.floor(sec / 60);
      const s = sec % 60;
      return String(m).padStart(2, "0") + ":" + String(s).padStart(2, "0");
    }

    async function apiPost(path, body = {}) {
      const res = await fetch(path, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      const data = await res.json();
      if (!res.ok) {
        alert(data.error || "Request failed");
      }
      await refreshStatus();
      return data;
    }

    async function showPicture(id) {
      await apiPost("/api/show-picture", { id });
    }

    function toggleSelectPicture(filename) {
      const idx = selectedPictures.indexOf(filename);
      if (idx >= 0) {
        selectedPictures.splice(idx, 1);
      } else {
        selectedPictures.push(filename);
      }
      renderLibrary(cachedLibrary, latestActivePic);
      updateCycleControls();
    }

    function selectAllPictures() {
      selectedPictures = cachedLibrary.map(item => item.filename);
      renderLibrary(cachedLibrary, latestActivePic);
      updateCycleControls();
    }

    function clearSelectedPictures() {
      selectedPictures = [];
      renderLibrary(cachedLibrary, latestActivePic);
      updateCycleControls();
    }

    function updateCycleControls() {
      const count = selectedPictures.length;
      const startBtn = document.getElementById("startCycleBtn");
      const stopBtn = document.getElementById("stopCycleBtn");
      const statusLabel = document.getElementById("cycleStatusLabel");

      startBtn.disabled = count < 2;
      stopBtn.disabled = !latestCycleState.running;

      if (latestCycleState.running) {
        const total = (latestCycleState.pictures || []).length;
        const idx = (latestCycleState.current_index || 0) + 1;
        const picName = latestCycleState.current_picture || "";
        statusLabel.textContent = `Cycling ${idx}/${total}: ${picName} (every ${latestCycleState.delay_seconds}s) • ${count} selected`;
        statusLabel.classList.add("running");
      } else {
        statusLabel.classList.remove("running");
        if (count === 0) {
          statusLabel.textContent = "0 selected (pick at least 2 to cycle)";
        } else if (count === 1) {
          statusLabel.textContent = "1 selected (pick at least 1 more to cycle)";
        } else {
          statusLabel.textContent = `${count} pictures selected for cycling`;
        }
      }
    }

    async function startCycle() {
      if (selectedPictures.length < 2) {
        alert("Please select at least 2 pictures from the library to cycle through.");
        return;
      }
      const delayInput = document.getElementById("cycleDelay");
      const delaySeconds = parseFloat(delayInput.value || "5");
      if (isNaN(delaySeconds) || delaySeconds < 0.5) {
        alert("Please enter a delay of at least 0.5 seconds.");
        return;
      }
      await apiPost("/api/cycle/start", {
        pictures: selectedPictures,
        delay_seconds: delaySeconds,
      });
    }

    async function stopCycle() {
      await apiPost("/api/cycle/stop");
    }

    function setPreset(mins, secs) {
      document.getElementById("cdMinutes").value = mins;
      document.getElementById("cdSeconds").value = secs;
    }

    async function startCountdown() {
      const mins = parseInt(document.getElementById("cdMinutes").value || "0", 10);
      const secs = parseInt(document.getElementById("cdSeconds").value || "0", 10);
      const color = document.getElementById("cdColor").value;
      const totalSeconds = mins * 60 + secs;
      if (totalSeconds <= 0) {
        alert("Please enter a duration greater than 0 seconds.");
        return;
      }
      await apiPost("/api/countdown/start", { total_seconds: totalSeconds, color });
    }

    async function stopCountdown() {
      await apiPost("/api/countdown/stop");
    }

    async function setBrightness(val) {
      await apiPost("/api/brightness", { brightness: parseInt(val, 10) });
    }

    async function toggleConnection() {
      const badge = document.getElementById("connBadge");
      if (badge.classList.contains("online")) {
        await apiPost("/api/disconnect");
      } else {
        await apiPost("/api/connect");
      }
    }

    async function generateImage() {
      const promptInput = document.getElementById("genPrompt");
      const nameInput = document.getElementById("genName");
      const pixelArtInput = document.getElementById("genPixelArt32");
      const flatBlackInput = document.getElementById("genFlatBlackBg");
      const btn = document.getElementById("generateBtn");
      const statusEl = document.getElementById("genStatus");

      const prompt = (promptInput.value || "").trim();
      if (!prompt) {
        statusEl.textContent = "Enter a prompt first.";
        statusEl.className = "generate-status error";
        promptInput.focus();
        return;
      }

      btn.disabled = true;
      btn.textContent = "Generating...";
      statusEl.textContent = "Calling Nano Banana via local gcloud credentials...";
      statusEl.className = "generate-status";

      try {
        const res = await fetch("/api/generate", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            prompt,
            name: (nameInput.value || "").trim(),
            pixel_art_32: Boolean(pixelArtInput.checked),
            flat_black_bg: Boolean(flatBlackInput.checked),
          }),
        });
        const data = await res.json();
        if (!res.ok) {
          statusEl.textContent = data.error || "Generation failed";
          statusEl.className = "generate-status error";
        } else {
          const fname = data.generated && data.generated.filename ? data.generated.filename : "image";
          statusEl.textContent = `Added ${fname} to library.`;
          statusEl.className = "generate-status success";
          promptInput.value = "";
          nameInput.value = "";
        }
        await refreshStatus();
      } catch (err) {
        statusEl.textContent = `Request failed: ${err.message || err}`;
        statusEl.className = "generate-status error";
      } finally {
        btn.disabled = false;
        btn.textContent = "Generate Image";
      }
    }

    async function deletePicture(filename) {
      const item = cachedLibrary.find(entry => entry.filename === filename);
      const label = item ? item.title : filename;
      if (!confirm(`Remove "${label}" from the library?`)) {
        return;
      }
      selectedPictures = selectedPictures.filter(fn => fn !== filename);
      await apiPost("/api/delete-picture", { id: filename });
    }

    async function uploadImage() {
      const input = document.getElementById("uploadInput");
      if (!input.files || !input.files[0]) {
        alert("Choose an image file first.");
        return;
      }
      const file = input.files[0];
      const reader = new FileReader();
      reader.onload = async () => {
        const base64Data = reader.result.split(",")[1];
        await apiPost("/api/upload", { filename: file.name, data_base64: base64Data });
        input.value = "";
      };
      reader.readAsDataURL(file);
    }

    function renderLibrary(library, activePic) {
      cachedLibrary = library;
      latestActivePic = activePic;
      const validFiles = new Set(library.map(item => item.filename));
      selectedPictures = selectedPictures.filter(fn => validFiles.has(fn));

      const key = JSON.stringify({ library, activePic, selectedPictures });
      if (key === currentLibraryJson) return;
      currentLibraryJson = key;
      const grid = document.getElementById("libraryGrid");
      grid.innerHTML = library.map(item => {
        const selIdx = selectedPictures.indexOf(item.filename);
        const isSelected = selIdx >= 0;
        const isActive = activePic === item.filename;
        return `
        <div class="pic-card ${isSelected ? 'selected' : ''} ${isActive ? 'active' : ''}">
          <div class="pic-card-top" onclick="toggleSelectPicture('${item.filename}')">
            <label class="pic-select-label" onclick="event.stopPropagation()" title="Select for cycling">
              <input
                type="checkbox"
                ${isSelected ? 'checked' : ''}
                aria-label="Select ${item.title} for cycling"
                onchange="toggleSelectPicture('${item.filename}')"
              />
            </label>
            <div style="display:flex; gap:4px; align-items:center;">
              ${isSelected ? `<span class="pic-order-badge">#${selIdx + 1}</span>` : ''}
              ${isActive ? `<span class="pic-active-badge">Active</span>` : ''}
              <button
                class="pic-remove-btn"
                title="Remove from library"
                aria-label="Remove ${item.title} from library"
                onclick="event.stopPropagation(); deletePicture('${item.filename}')"
              >
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                  <polyline points="3 6 5 6 21 6"></polyline>
                  <path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"></path>
                  <path d="M10 11v6"></path>
                  <path d="M14 11v6"></path>
                  <path d="M9 6V4a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v2"></path>
                </svg>
              </button>
            </div>
          </div>
          <div class="pic-preview" onclick="toggleSelectPicture('${item.filename}')" title="Click to select/deselect for cycling">
            <img src="/library/${encodeURIComponent(item.filename)}?v=${item.mtime || 1}" alt="${item.title}" />
          </div>
          <div class="pic-title">${item.title}</div>
          <button class="primary" style="width:100%" onclick="showPicture('${item.filename}')">
            Show on Display
          </button>
        </div>
        `;
      }).join("");
    }

    async function refreshStatus() {
      try {
        const res = await fetch("/api/status");
        const st = await res.json();

        const badge = document.getElementById("connBadge");
        const connBtn = document.getElementById("connectBtn");
        if (st.connected) {
          badge.textContent = `Connected (${st.screen_size})`;
          badge.classList.add("online");
          connBtn.textContent = "Disconnect";
        } else {
          badge.textContent = "Disconnected";
          badge.classList.remove("online");
          connBtn.textContent = "Connect";
        }

        document.getElementById("statusText").textContent = st.status_message;

        latestCycleState = st.cycle || { running: false, pictures: [], delay_seconds: 5, current_index: 0 };
        if (!syncedInitialCycle && latestCycleState.running && latestCycleState.pictures && latestCycleState.pictures.length >= 2) {
          selectedPictures = [...latestCycleState.pictures];
          document.getElementById("cycleDelay").value = latestCycleState.delay_seconds || 5;
          syncedInitialCycle = true;
        } else if (st.library) {
          syncedInitialCycle = true;
        }

        const activePic = (st.active_mode === "picture" || st.active_mode === "cycle") ? st.active_picture : null;
        renderLibrary(st.library || [], activePic);
        updateCycleControls();

        const cd = st.countdown;
        document.getElementById("stopCdBtn").disabled = !cd.running;
        const bar = document.getElementById("cdProgressBar");
        bar.style.background = cd.color || "#34a853";

        if (cd.running || cd.elapsed_seconds > 0) {
          const remainingRatio = cd.total_seconds > 0 ? Math.max(0, 100 - cd.percent) : 0;
          bar.style.width = remainingRatio + "%";
          document.getElementById("cdTimeLabel").textContent =
            cd.running
              ? `Remaining: ${formatTime(cd.remaining_seconds)} / ${formatTime(cd.total_seconds)}`
              : `Finished (${formatTime(cd.total_seconds)})`;
          document.getElementById("cdPixelLabel").textContent =
            `${cd.lit_pixels} / ${cd.total_pixels} pixels lit (${(100 - cd.percent).toFixed(0)}%)`;
        } else {
          bar.style.width = "0%";
          document.getElementById("cdTimeLabel").textContent = "Idle";
          document.getElementById("cdPixelLabel").textContent = `0 / ${cd.total_pixels} pixels lit`;
        }
      } catch (e) {
        console.error(e);
      }
    }

    refreshStatus();
    setInterval(refreshStatus, 1000);
  </script>
</body>
</html>
"""


class WebServer:
    """Minimal asyncio HTTP server so BLE and Web UI share a single event loop with zero extra dependencies."""

    def __init__(self, controller: CompanionController, generator: NanoBananaGenerator | None = None) -> None:
        self.controller = controller
        self.generator = generator or NanoBananaGenerator()

    async def handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            request_line = await asyncio.wait_for(reader.readline(), timeout=5.0)
            if not request_line:
                return
            parts = request_line.decode("utf-8", errors="replace").strip().split(" ")
            if len(parts) < 2:
                return
            method, raw_path = parts[0], parts[1]
            path = unquote(raw_path.split("?", 1)[0])

            headers: dict[str, str] = {}
            while True:
                line = await asyncio.wait_for(reader.readline(), timeout=5.0)
                if not line or line in (b"\r\n", b"\n"):
                    break
                decoded = line.decode("utf-8", errors="replace").strip()
                if ":" in decoded:
                    k, v = decoded.split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            content_length = int(headers.get("content-length", "0"))
            body_bytes = await asyncio.wait_for(reader.readexactly(content_length), timeout=10.0) if content_length > 0 else b""

            status, content_type, payload = await self.route(method, path, body_bytes)
            await self._send_response(writer, status, content_type, payload)
        except Exception as exc:
            logger.debug("HTTP handler error: %s", exc)
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    async def route(self, method: str, path: str, body: bytes) -> tuple[str, str, bytes]:
        if method == "GET" and path == "/":
            return "200 OK", "text/html; charset=utf-8", INDEX_HTML.encode("utf-8")

        if method == "GET" and path == "/api/status":
            state = self.controller.get_state()
            state["generator_model"] = self.generator.model
            return self._json_response("200 OK", state)

        if method == "GET" and path.startswith("/library/"):
            filename = Path(path.removeprefix("/library/")).name
            file_path = (LIBRARY_DIR / filename).resolve()
            if file_path.exists() and file_path.parent == LIBRARY_DIR.resolve():
                mime, _ = mimetypes.guess_type(str(file_path))
                return "200 OK", mime or "image/png", file_path.read_bytes()
            return self._json_response("404 Not Found", {"error": "File not found"})

        if method == "POST":
            try:
                data = json.loads(body.decode("utf-8")) if body else {}
            except Exception:
                data = {}

            try:
                if path == "/api/connect":
                    await self.controller.ensure_connected()
                    return self._json_response("200 OK", self.controller.get_state())

                if path == "/api/disconnect":
                    await self.controller.disconnect()
                    return self._json_response("200 OK", self.controller.get_state())

                if path == "/api/brightness":
                    await self.controller.set_brightness(int(data.get("brightness", 80)))
                    return self._json_response("200 OK", self.controller.get_state())

                if path == "/api/show-picture":
                    pic_id = data.get("id", "")
                    await self.controller.show_picture(pic_id)
                    return self._json_response("200 OK", self.controller.get_state())

                if path == "/api/delete-picture":
                    pic_id = str(data.get("id", "")).strip()
                    removed = await self.controller.delete_picture(pic_id)
                    state = self.controller.get_state()
                    state["removed"] = {"filename": removed}
                    return self._json_response("200 OK", state)

                if path == "/api/cycle/start":
                    pictures = data.get("pictures", [])
                    if not isinstance(pictures, list):
                        raise ValueError("'pictures' must be a list of filenames")
                    delay_seconds = float(data.get("delay_seconds", 5.0))
                    await self.controller.start_cycle(pictures=pictures, delay_seconds=delay_seconds)
                    return self._json_response("200 OK", self.controller.get_state())

                if path == "/api/cycle/stop":
                    await self.controller.stop_cycle()
                    return self._json_response("200 OK", self.controller.get_state())

                if path == "/api/countdown/start":
                    total_seconds = float(data.get("total_seconds", 60))
                    color = str(data.get("color", "#00ff00"))
                    await self.controller.start_countdown(total_seconds=total_seconds, color_hex=color)
                    return self._json_response("200 OK", self.controller.get_state())

                if path == "/api/countdown/stop":
                    await self.controller.stop_countdown()
                    return self._json_response("200 OK", self.controller.get_state())

                if path == "/api/generate":
                    prompt = str(data.get("prompt", "")).strip()
                    name = str(data.get("name", "")).strip()
                    pixel_art_32 = bool(data.get("pixel_art_32", True))
                    flat_black_bg = bool(data.get("flat_black_bg", True))
                    self.controller.status_message = f"Generating image with {self.generator.model}..."
                    try:
                        filename = await asyncio.to_thread(
                            self.generator.generate_to_library,
                            prompt=prompt,
                            name=name,
                            pixel_art_32=pixel_art_32,
                            flat_black_bg=flat_black_bg,
                        )
                    except Exception as exc:
                        self.controller.status_message = f"Image generation failed: {exc}"
                        raise
                    self.controller.status_message = f"Generated {filename} and added to library"
                    state = self.controller.get_state()
                    state["generator_model"] = self.generator.model
                    state["generated"] = {"filename": filename}
                    return self._json_response("200 OK", state)

                if path == "/api/upload":
                    filename = Path(data.get("filename", "custom.png")).stem + ".png"
                    raw = base64.b64decode(data.get("data_base64", ""))
                    with Image.open(io.BytesIO(raw)) as uploaded:
                        rgba = uploaded.convert("RGBA")
                        bg = Image.new("RGBA", rgba.size, (0, 0, 0, 255))
                        composited = Image.alpha_composite(bg, rgba).convert("RGB")
                        composited.save(LIBRARY_DIR / filename, "PNG")
                    return self._json_response("200 OK", self.controller.get_state())
            except Exception as exc:
                logger.exception("API error on %s", path)
                return self._json_response("400 Bad Request", {"error": str(exc)})

        return self._json_response("404 Not Found", {"error": "Not found"})

    @staticmethod
    def _json_response(status: str, obj: dict[str, Any]) -> tuple[str, str, bytes]:
        return status, "application/json; charset=utf-8", json.dumps(obj).encode("utf-8")

    @staticmethod
    async def _send_response(
        writer: asyncio.StreamWriter, status: str, content_type: str, payload: bytes
    ) -> None:
        header = (
            f"HTTP/1.1 {status}\r\n"
            f"Content-Type: {content_type}\r\n"
            f"Content-Length: {len(payload)}\r\n"
            "Cache-Control: no-cache\r\n"
            "Connection: close\r\n\r\n"
        ).encode("utf-8")
        writer.write(header + payload)
        await writer.drain()


async def async_main(host: str, port: int, mac_address: str | None) -> None:
    # Ensure predefined logos exist in the library on a black background
    ensure_library()

    controller = CompanionController(mac_address=mac_address)
    web = WebServer(controller)
    server = await asyncio.start_server(web.handle_client, host, port)
    logger.info("iDotMatrix Companion running at http://%s:%d", host, port)
    async with server:
        await server.serve_forever()


def main() -> None:
    parser = argparse.ArgumentParser(description="iDotMatrix Companion Web App")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8080, help="Bind port (default: 8080)")
    parser.add_argument(
        "--mac",
        default=None,
        help="Optional BLE address/UUID of the iDotMatrix device (default: auto-discover)",
    )
    args = parser.parse_args()
    try:
        asyncio.run(async_main(args.host, args.port, args.mac))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
