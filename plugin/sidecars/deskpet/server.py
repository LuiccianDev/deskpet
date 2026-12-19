"""Optional Antigravity sidecar HTTP server for Deskpet."""

from __future__ import annotations

import errno
import io
import json
import os
import re
import secrets
import stat
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote, urlsplit

from deskpet.bridge import JsonHTTPHandler, LoopbackHTTPServer, post_bridge, probe_bridge
from deskpet.fs_safety import is_symlink_or_junction, read_regular_file_bytes
from deskpet.hooks import (
    DEFAULT_PET_ID,
    MAX_MESSAGE_LEN,
    default_bridge_token_file,
    default_state_file,
    load_state_snapshot,
    resolve_bridge_port,
    sanitize_text,
    update_state_snapshot,
)
from deskpet.models import (
    ANIMATIONS,
    CELL_HEIGHT,
    CELL_WIDTH,
    GRID_COLS,
    MAX_SPRITE_BYTES,
    PetState,
)
from deskpet.registry import (
    MAX_PACK_IMAGE_PIXELS,
    default_pets_dir,
    discover_pets_with_errors,
    validate_pack,
)
from deskpet.theme import load_ide_theme

SIDECAR_DIR = Path(__file__).resolve().parent
DEFAULT_SIDECAR_PORT = 47910
SIDECAR_STATE_LOCK_TIMEOUT_S = 0.5
LAUNCH_WINDOW_S = 15.0
RECALL_WAIT_TIMEOUT_S = 2.0
RECALL_POLL_INTERVAL_S = 0.05
DEFAULT_BRIDGE_PROBE_TTL_S = 1.5
_SPRITE_CACHE_CONTROL = "private, max-age=300"
THUMB_SIZE = 88
THUMB_WEBP_QUALITY = 85
MAX_THUMB_CACHE_ENTRIES = 64
_PIL_PIXEL_LIMIT_LOCK = threading.Lock()


def _serialize_pets_catalog(packs: dict) -> list[dict]:
    return [
        {
            "id": pid,
            "displayName": pack.manifest.display_name,
            "description": pack.manifest.description,
            "author": pack.manifest.author or "",
            "variants": {
                s_key: [
                    {
                        "id": var.id,
                        "frames": var.frames,
                        "triggers": list(var.triggers),
                    }
                    for var in v_list
                ]
                for s_key, v_list in pack.manifest.variants.items()
            },
        }
        for pid, pack in packs.items()
    ]


def _pets_dir_fingerprint(pets_dir: Path) -> tuple | None:
    try:
        dir_st = pets_dir.lstat()
    except OSError:
        return None
    if not stat.S_ISDIR(dir_st.st_mode):
        return (dir_st.st_mode, dir_st.st_mtime_ns, dir_st.st_size)

    entries: list[tuple] = []
    try:
        with os.scandir(pets_dir) as it:
            for entry in it:
                try:
                    est = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISDIR(est.st_mode):
                    manifest_path = Path(entry.path) / "pet.json"
                    try:
                        jst = manifest_path.lstat()
                        manifest_fp: tuple | None = (
                            jst.st_mode,
                            jst.st_mtime_ns,
                            jst.st_size,
                        )
                    except OSError:
                        manifest_fp = None
                    entries.append(
                        (entry.name, est.st_mode, est.st_mtime_ns, est.st_size, manifest_fp)
                    )
                else:
                    entries.append((entry.name, est.st_mode, est.st_mtime_ns, est.st_size, None))
    except OSError:
        return None

    entries.sort(key=lambda item: item[0].lower())
    return (dir_st.st_mode, dir_st.st_mtime_ns, dir_st.st_size, tuple(entries))


@dataclass(frozen=True)
class _PackCacheEntry:
    fingerprint: tuple | None
    packs: dict
    catalog: list[dict]
    error: str | None


def _wait_for_bridge_stop(
    bridge_port: int,
    *,
    timeout_s: float | None = None,
    poll_interval_s: float | None = None,
) -> bool:
    """Poll probe_bridge until the desktop bridge stops responding or the deadline expires."""
    deadline = time.monotonic() + (RECALL_WAIT_TIMEOUT_S if timeout_s is None else timeout_s)
    interval = RECALL_POLL_INTERVAL_S if poll_interval_s is None else poll_interval_s
    while True:
        if probe_bridge(bridge_port) is None:
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(interval, remaining))


class _AssetTooLargeError(ValueError):
    """Raised when a sprite or variant asset exceeds MAX_SPRITE_BYTES or pixel limits."""


class _ThumbUnavailableError(RuntimeError):
    """Raised when no image backend (Pillow or PySide6) can encode a WebP thumbnail."""


class _ThumbDecodeError(ValueError):
    """Raised when a spritesheet cannot be decoded into a thumbnail."""


def _thumb_crop_box(width: int, height: int) -> tuple[int, int]:
    cw = min(width, CELL_WIDTH)
    ch = min(height, CELL_HEIGHT)
    crop_h = min(ch, round(cw * 0.92))
    return cw, crop_h


def _generate_thumbnail_pillow(sprite_bytes: bytes) -> bytes:
    from PIL import Image

    with _PIL_PIXEL_LIMIT_LOCK:
        previous_limit = Image.MAX_IMAGE_PIXELS
        Image.MAX_IMAGE_PIXELS = (
            MAX_PACK_IMAGE_PIXELS
            if previous_limit is None
            else min(previous_limit, MAX_PACK_IMAGE_PIXELS)
        )
        try:
            with Image.open(io.BytesIO(sprite_bytes), formats=["WEBP"]) as img:
                width, height = img.size
                if width <= 0 or height <= 0:
                    raise _ThumbDecodeError("Invalid spritesheet dimensions")
                if width * height > MAX_PACK_IMAGE_PIXELS:
                    raise _AssetTooLargeError(f"Asset exceeds {MAX_PACK_IMAGE_PIXELS} pixel limit")
                cw, crop_h = _thumb_crop_box(width, height)
                cropped = img.crop((0, 0, cw, crop_h)).convert("RGBA")
        except Image.DecompressionBombError as exc:
            raise _AssetTooLargeError(f"Asset exceeds {MAX_PACK_IMAGE_PIXELS} pixel limit") from exc
        except (OSError, SyntaxError, ValueError) as exc:
            if isinstance(exc, (_AssetTooLargeError, _ThumbDecodeError)):
                raise
            raise _ThumbDecodeError(f"Failed to decode spritesheet: {exc}") from exc
        finally:
            Image.MAX_IMAGE_PIXELS = previous_limit

    resized = cropped.resize((THUMB_SIZE, THUMB_SIZE), Image.Resampling.LANCZOS)
    out = io.BytesIO()
    try:
        resized.save(out, format="WEBP", quality=THUMB_WEBP_QUALITY)
    except OSError as exc:
        raise _ThumbDecodeError(f"Failed to encode WebP thumbnail: {exc}") from exc
    return out.getvalue()


def _generate_thumbnail_pyside6(sprite_bytes: bytes) -> bytes:
    from PySide6.QtCore import QBuffer, QByteArray, QIODevice, Qt
    from PySide6.QtGui import QImageReader

    in_bytes = QByteArray(sprite_bytes)
    in_buf = QBuffer(in_bytes)
    if not in_buf.open(QIODevice.OpenModeFlag.ReadOnly):
        raise _ThumbDecodeError("Failed to open image buffer")

    reader = QImageReader(in_buf, b"webp")
    header_size = reader.size()
    if header_size.isValid():
        w, h = header_size.width(), header_size.height()
        if w <= 0 or h <= 0:
            raise _ThumbDecodeError("Invalid spritesheet dimensions")
        if w * h > MAX_PACK_IMAGE_PIXELS:
            raise _AssetTooLargeError(f"Asset exceeds {MAX_PACK_IMAGE_PIXELS} pixel limit")

    qimg = reader.read()
    if qimg.isNull():
        raise _ThumbDecodeError(f"Failed to decode spritesheet: {reader.errorString()}")

    w, h = qimg.width(), qimg.height()
    if w <= 0 or h <= 0:
        raise _ThumbDecodeError("Invalid spritesheet dimensions")
    if w * h > MAX_PACK_IMAGE_PIXELS:
        raise _AssetTooLargeError(f"Asset exceeds {MAX_PACK_IMAGE_PIXELS} pixel limit")

    cw, crop_h = _thumb_crop_box(w, h)
    thumb = qimg.copy(0, 0, cw, crop_h).scaled(
        THUMB_SIZE,
        THUMB_SIZE,
        Qt.AspectRatioMode.IgnoreAspectRatio,
        Qt.TransformationMode.SmoothTransformation,
    )

    out_bytes = QByteArray()
    out_buf = QBuffer(out_bytes)
    if not out_buf.open(QIODevice.OpenModeFlag.WriteOnly):
        raise _ThumbDecodeError("Failed to open thumbnail output buffer")
    if not thumb.save(out_buf, "WEBP", THUMB_WEBP_QUALITY):
        raise _ThumbUnavailableError("PySide6 failed to encode WebP thumbnail")
    return bytes(out_bytes)


def _generate_thumbnail_webp(sprite_bytes: bytes) -> bytes:
    """Crop the portrait region from a WebP spritesheet and encode an 88x88 WebP thumbnail."""
    try:
        return _generate_thumbnail_pillow(sprite_bytes)
    except ImportError:
        pass
    try:
        return _generate_thumbnail_pyside6(sprite_bytes)
    except ImportError as exc:
        raise _ThumbUnavailableError("No image backend available for thumbnail generation") from exc


def _stat_bounded_regular_asset(
    raw_path: Path, root: Path, max_bytes: int = MAX_SPRITE_BYTES
) -> os.stat_result:
    """Validate and lstat a pack asset without reading its contents."""
    if is_symlink_or_junction(raw_path):
        raise ValueError("Asset must be a regular file")
    st = raw_path.lstat()
    if not stat.S_ISREG(st.st_mode):
        raise ValueError("Asset must be a regular file")
    if not raw_path.resolve().is_relative_to(root):
        raise ValueError("Asset must be a regular file")
    if st.st_size == 0:
        raise ValueError("Asset file is empty")
    if st.st_size > max_bytes:
        raise _AssetTooLargeError(f"Asset exceeds {max_bytes} byte limit")
    return st


def _weak_etag(st: os.stat_result) -> str:
    return f'W/"{st.st_mtime_ns:x}-{st.st_size:x}"'


def _etag_matches(if_none_match: str | None, etag: str) -> bool:
    if not if_none_match:
        return False
    target = etag.removeprefix("W/")
    for raw_tag in if_none_match.split(","):
        candidate = raw_tag.strip()
        if candidate == "*" or candidate.removeprefix("W/") == target:
            return True
    return False


def _stat_bounded_regular_file(path: Path, max_bytes: int = MAX_SPRITE_BYTES) -> os.stat_result:
    if max_bytes < 0:
        raise ValueError("max_bytes must be non-negative")
    if is_symlink_or_junction(path):
        raise ValueError("Asset must be a regular file")
    try:
        st = os.lstat(path)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EINVAL, errno.EISDIR):
            raise ValueError("Asset must be a regular file") from exc
        raise
    if not stat.S_ISREG(st.st_mode):
        raise ValueError("Asset must be a regular file")
    if st.st_size > max_bytes:
        raise _AssetTooLargeError(f"Asset exceeds {max_bytes} byte limit")
    return st


def _read_bounded_regular_file_with_stat(
    path: Path, max_bytes: int = MAX_SPRITE_BYTES
) -> tuple[bytes, os.stat_result]:
    try:
        data, st = read_regular_file_bytes(path, max_bytes=max_bytes)
    except OSError as exc:
        if exc.errno == errno.EFBIG:
            raise _AssetTooLargeError(f"Asset exceeds {max_bytes} byte limit") from exc
        if exc.errno in (errno.ELOOP, errno.EINVAL, errno.EISDIR) or (
            os.name == "nt" and exc.errno == errno.EACCES and path.is_dir()
        ):
            raise ValueError("Asset must be a regular file") from exc
        raise
    return data, st


def _read_bounded_regular_file(path: Path, max_bytes: int = MAX_SPRITE_BYTES) -> bytes:
    data, _st = _read_bounded_regular_file_with_stat(path, max_bytes=max_bytes)
    return data


def _is_windows() -> bool:
    return os.name == "nt"


def _launch_executable() -> str:
    exe = sys.executable
    if _is_windows() and exe:
        pyw = os.path.join(os.path.dirname(exe), "pythonw.exe")
        if os.path.isfile(pyw):
            return pyw
    return exe


def _resolve_sidecar_port(explicit_port: int | None) -> int:
    if explicit_port is not None:
        if isinstance(explicit_port, bool) or not isinstance(explicit_port, int):
            raise ValueError(f"Invalid sidecar port: {explicit_port!r}")
        if not (0 <= explicit_port <= 65535):
            raise ValueError(f"Sidecar port out of range (0..65535): {explicit_port}")
        return explicit_port
    for env_name in ("ANTIGRAVITY_SIDECAR_WEB_PORT", "PORT"):
        raw = os.environ.get(env_name, "").strip()
        if raw.isdigit():
            parsed = int(raw)
            if 1 <= parsed <= 65535:
                return parsed
    return DEFAULT_SIDECAR_PORT


@dataclass
class _SidecarContext:
    state_file: Path
    bridge_port: int
    pets_dir: Path
    index_html: bytes
    theme_file: Path | None = None
    session_token: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    launch_lock: threading.Lock = field(default_factory=threading.Lock)
    launch_deadline_mono: float | None = None
    launch_proc: subprocess.Popen | None = None
    bridge_probe_ttl_s: float = DEFAULT_BRIDGE_PROBE_TTL_S
    _pack_cache_lock: threading.Lock = field(default_factory=threading.Lock)
    _pack_cache: _PackCacheEntry | None = None
    _bridge_cache_lock: threading.Lock = field(default_factory=threading.Lock)
    _bridge_cache_mono: float | None = None
    _bridge_cache_value: dict | None = None
    _bridge_cache_gen: int = 0
    _thumb_cache_lock: threading.Lock = field(default_factory=threading.Lock)
    _thumb_cache: OrderedDict[tuple[str, int, int], bytes] = field(default_factory=OrderedDict)
    max_thumb_cache_entries: int = MAX_THUMB_CACHE_ENTRIES

    def get_cached_thumb(self, key: tuple[str, int, int]) -> bytes | None:
        with self._thumb_cache_lock:
            cached = self._thumb_cache.get(key)
            if cached is not None:
                self._thumb_cache.move_to_end(key)
            return cached

    def put_cached_thumb(self, key: tuple[str, int, int], data: bytes) -> None:
        with self._thumb_cache_lock:
            self._thumb_cache[key] = data
            self._thumb_cache.move_to_end(key)
            while len(self._thumb_cache) > self.max_thumb_cache_entries:
                self._thumb_cache.popitem(last=False)

    def _is_launching_locked(self, now: float) -> bool:
        if self.launch_deadline_mono is None:
            self.launch_proc = None
            return False
        if now >= self.launch_deadline_mono:
            self.launch_deadline_mono = None
            self.launch_proc = None
            return False
        proc = self.launch_proc
        poll = getattr(proc, "poll", None)
        if callable(poll):
            exit_code = poll()
            if exit_code is not None:
                self.launch_proc = None
                if exit_code != 0:
                    self.launch_deadline_mono = None
                    return False
        return True

    def is_launching(self, now: float | None = None) -> bool:
        current = time.monotonic() if now is None else now
        with self.launch_lock:
            return self._is_launching_locked(current)

    def clear_launching(self) -> None:
        with self.launch_lock:
            self.launch_deadline_mono = None
            self.launch_proc = None

    def _get_pack_cache(self) -> _PackCacheEntry:
        fingerprint = _pets_dir_fingerprint(self.pets_dir)
        with self._pack_cache_lock:
            cached = self._pack_cache
            if fingerprint is not None and cached is not None and cached.fingerprint == fingerprint:
                return cached
            packs, errors = discover_pets_with_errors(self.pets_dir)
            for err in errors:
                print(f"deskpet sidecar: failed to discover pets: {err}", file=sys.stderr)
            valid_packs = {
                pid: pack
                for pid, pack in packs.items()
                if not validate_pack(pack, check_dimensions=False)
            }
            post_fp = _pets_dir_fingerprint(self.pets_dir)
            cached_fp = post_fp if post_fp is not None else fingerprint
            if not valid_packs and errors:
                entry = _PackCacheEntry(
                    fingerprint=cached_fp,
                    packs={},
                    catalog=[],
                    error="Failed to load pet packs",
                )
            else:
                entry = _PackCacheEntry(
                    fingerprint=cached_fp,
                    packs=valid_packs,
                    catalog=_serialize_pets_catalog(valid_packs),
                    error=None,
                )
            self._pack_cache = entry
            return entry

    def safe_discover_pets(self) -> tuple[dict, str | None]:
        entry = self._get_pack_cache()
        return entry.packs, entry.error

    def get_pet_catalog(self) -> tuple[dict, list[dict], str | None]:
        entry = self._get_pack_cache()
        return entry.packs, entry.catalog, entry.error

    def probe_bridge_cached(self) -> dict | None:
        bypass = self.is_launching()
        now = time.monotonic()
        with self._bridge_cache_lock:
            if (
                not bypass
                and self._bridge_cache_mono is not None
                and now - self._bridge_cache_mono < self.bridge_probe_ttl_s
            ):
                return (
                    dict(self._bridge_cache_value) if self._bridge_cache_value is not None else None
                )
            gen = self._bridge_cache_gen

        result = probe_bridge(self.bridge_port)
        fetched_at = time.monotonic()
        with self._bridge_cache_lock:
            if self._bridge_cache_gen == gen:
                self._bridge_cache_mono = fetched_at
                self._bridge_cache_value = dict(result) if result is not None else None
        return result

    def invalidate_bridge_probe(self) -> None:
        with self._bridge_cache_lock:
            self._bridge_cache_gen += 1
            self._bridge_cache_mono = None
            self._bridge_cache_value = None

    def build_config_payload(self) -> dict:
        return {
            "cellWidth": CELL_WIDTH,
            "cellHeight": CELL_HEIGHT,
            "gridCols": GRID_COLS,
            "states": {
                state.value: {
                    "row": spec.row,
                    "label": spec.label,
                    "times": list(spec.frame_times_ms),
                }
                for state, spec in ANIMATIONS.items()
            },
        }


class SidecarHandler(JsonHTTPHandler):
    """HTTP handler serving the sidecar UI, snapshot status, sprites, and pet launcher."""

    ctx: _SidecarContext
    # Antigravity proxies the sidecar through its own loopback port, so Host carries the
    # proxy port while Origin must still match Host's port and /api/* requires same-origin.
    strict_loopback_port = False

    def _boot_index(self) -> bytes:
        """Return index.html with the session token and active IDE theme baked in."""
        token_boot = json.dumps(self.ctx.session_token).replace("<", "\\u003c").encode("utf-8")
        html = self.ctx.index_html.replace(b"/*__BOOT_TOKEN__*/ ''", token_boot)
        theme = load_ide_theme(self.ctx.theme_file).to_dict()
        hex_re = re.compile(r"^#[0-9a-fA-F]{6}$")
        if not all(
            hex_re.match(str(theme.get(k, ""))) for k in ("background", "foreground", "accent")
        ):
            return html

        def _hex_lum(color: str) -> float:
            r, g, b = int(color[1:3], 16), int(color[3:5], 16), int(color[5:7], 16)
            return (0.2126 * r + 0.7152 * g + 0.0722 * b) / 255.0

        scheme = "light" if _hex_lum(theme["background"]) > 0.6 else "dark"
        accent_ink = "#ffffff" if _hex_lum(theme["accent"]) < 0.45 else "#0e1116"
        css = (
            f":root{{color-scheme:{scheme};--ide-bg:{theme['background']};"
            f"--ide-fg:{theme['foreground']};--ide-accent:{theme['accent']};"
            f"--accent-ink:{accent_ink};}}"
        )
        boot = json.dumps(theme).replace("<", "\\u003c")
        return html.replace(b"/*__BOOT_CSS__*/", css.encode()).replace(
            b"/*__BOOT_THEME__*/ null", boot.encode()
        )

    def do_GET(self) -> None:
        if self._validate_framing(allow_body=False) is None:
            return
        path = urlsplit(self.path).path
        if not self._verify_loopback_request(allow_cross_site=(path == "/")):
            return

        if path == "/":
            self._send_bytes(200, "text/html; charset=utf-8", self._boot_index())
            return

        if path == "/api/config":
            self._send_json(200, self.ctx.build_config_payload())
            return

        if path == "/api/status":
            _packs, catalog, error = self.ctx.get_pet_catalog()
            snap = load_state_snapshot(self.ctx.state_file)
            health = self.ctx.probe_bridge_cached()
            desktop_running = health is not None
            if desktop_running:
                self.ctx.clear_launching()
                desktop_launching = False
            else:
                desktop_launching = self.ctx.is_launching()
            snap_dict = (
                snap.to_dict()
                if snap
                else {
                    "state": PetState.IDLE.value,
                    "message": "",
                    "agentBusy": False,
                    "petId": DEFAULT_PET_ID,
                    "source": "default",
                    "updatedAt": "",
                }
            )
            if health:
                if isinstance(health.get("petId"), str):
                    snap_dict["petId"] = health["petId"]
                if isinstance(health.get("state"), str):
                    snap_dict["state"] = health["state"]
                if "agentBusy" in health:
                    snap_dict["agentBusy"] = bool(health["agentBusy"])

            payload: dict = {
                "desktopRunning": desktop_running,
                "desktopLaunching": desktop_launching,
                "snapshot": snap_dict,
                "theme": load_ide_theme(self.ctx.theme_file).to_dict(),
                "pets": catalog,
            }
            if error:
                payload["error"] = error
            self._send_json(200, payload)
            return

        if path.startswith("/api/sprite/"):
            pet_id = unquote(path.removeprefix("/api/sprite/"))
            packs, error = self.ctx.safe_discover_pets()
            if error:
                self._send_json(500, {"error": error})
                return
            pack = packs.get(pet_id)
            if pack is None:
                self._send_json(404, {"error": "Unknown or invalid pet sprite"})
                return
            root = pack.root_dir.resolve()
            raw_sprite = root / pack.manifest.spritesheet_path
            sprite_file = raw_sprite.resolve()
            if (
                is_symlink_or_junction(raw_sprite)
                or not sprite_file.is_relative_to(root)
                or not sprite_file.is_file()
            ):
                self._send_json(404, {"error": "Sprite file not found"})
                return
            if_none_match = self.headers.get("If-None-Match")
            try:
                if if_none_match:
                    st = _stat_bounded_regular_file(raw_sprite, MAX_SPRITE_BYTES)
                    etag = _weak_etag(st)
                    if _etag_matches(if_none_match, etag):
                        self._send_bytes(
                            304,
                            "image/webp",
                            b"",
                            cache_control=_SPRITE_CACHE_CONTROL,
                            etag=etag,
                        )
                        return
                sprite_bytes, st = _read_bounded_regular_file_with_stat(
                    raw_sprite, MAX_SPRITE_BYTES
                )
            except _AssetTooLargeError as exc:
                self._send_json(413, {"error": str(exc)})
                return
            except ValueError as exc:
                self._send_json(404, {"error": str(exc)})
                return
            except OSError as exc:
                print(
                    f"deskpet sidecar: failed to read sprite for {pet_id}: {exc}",
                    file=sys.stderr,
                )
                self._send_json(500, {"error": "Failed to read sprite"})
                return
            etag = _weak_etag(st)
            self._send_bytes(
                200,
                "image/webp",
                sprite_bytes,
                cache_control=_SPRITE_CACHE_CONTROL,
                etag=etag,
            )
            return

        if path.startswith("/api/thumb/"):
            self._handle_thumb(unquote(path.removeprefix("/api/thumb/")))
            return

        if path.startswith("/api/variant/"):
            parts = [unquote(p) for p in path.removeprefix("/api/variant/").split("/")]
            if len(parts) != 3 or not all(parts):
                self._send_json(404, {"error": "Invalid variant path"})
                return
            pet_id, state_key, variant_id = parts
            packs, error = self.ctx.safe_discover_pets()
            if error:
                self._send_json(500, {"error": error})
                return
            pack = packs.get(pet_id)
            if pack is None:
                self._send_json(404, {"error": "Unknown or invalid pet pack"})
                return
            var = next(
                (v for v in pack.manifest.variants.get(state_key, ()) if v.id == variant_id),
                None,
            )
            if var is None:
                self._send_json(404, {"error": "Unknown variant"})
                return
            root = pack.root_dir.resolve()
            raw_vfile = root / var.path
            vfile = raw_vfile.resolve()
            if (
                is_symlink_or_junction(raw_vfile)
                or not vfile.is_relative_to(root)
                or not vfile.is_file()
            ):
                self._send_json(404, {"error": "Variant file not found"})
                return
            if_none_match = self.headers.get("If-None-Match")
            try:
                if if_none_match:
                    st = _stat_bounded_regular_file(raw_vfile, MAX_SPRITE_BYTES)
                    etag = _weak_etag(st)
                    if _etag_matches(if_none_match, etag):
                        self._send_bytes(
                            304,
                            "image/webp",
                            b"",
                            cache_control=_SPRITE_CACHE_CONTROL,
                            etag=etag,
                        )
                        return
                variant_bytes, st = _read_bounded_regular_file_with_stat(
                    raw_vfile, MAX_SPRITE_BYTES
                )
            except _AssetTooLargeError as exc:
                self._send_json(413, {"error": str(exc)})
                return
            except ValueError as exc:
                self._send_json(404, {"error": str(exc)})
                return
            except OSError as exc:
                print(
                    f"deskpet sidecar: failed to read variant "
                    f"{pet_id}/{state_key}/{variant_id}: {exc}",
                    file=sys.stderr,
                )
                self._send_json(500, {"error": "Failed to read variant"})
                return
            etag = _weak_etag(st)
            self._send_bytes(
                200,
                "image/webp",
                variant_bytes,
                cache_control=_SPRITE_CACHE_CONTROL,
                etag=etag,
            )
            return

        self._send_json(404, {"error": "Not found"})

    def _handle_thumb(self, pet_id: str) -> None:
        packs, error = self.ctx.safe_discover_pets()
        if error:
            self._send_json(500, {"error": error})
            return
        pack = packs.get(pet_id)
        if pack is None or validate_pack(pack, check_dimensions=False):
            self._send_json(404, {"error": "Unknown or invalid pet thumbnail"})
            return

        root = pack.root_dir.resolve()
        raw_thumb = root / "thumb.webp"
        try:
            thumb_st = _stat_bounded_regular_asset(raw_thumb, root, MAX_SPRITE_BYTES)
        except FileNotFoundError:
            thumb_st = None
        except _AssetTooLargeError as exc:
            self._send_json(413, {"error": str(exc)})
            return
        except ValueError as exc:
            self._send_json(404, {"error": str(exc)})
            return
        except OSError as exc:
            print(
                f"deskpet sidecar: failed to stat thumbnail for {pet_id}: {exc}",
                file=sys.stderr,
            )
            self._send_json(500, {"error": "Failed to read thumbnail"})
            return

        if thumb_st is not None:
            etag = _weak_etag(thumb_st)
            if _etag_matches(self.headers.get("If-None-Match"), etag):
                self._send_bytes(
                    304,
                    "image/webp",
                    b"",
                    cache_control=_SPRITE_CACHE_CONTROL,
                    etag=etag,
                )
                return
            try:
                thumb_bytes, file_st = _read_bounded_regular_file_with_stat(
                    raw_thumb, MAX_SPRITE_BYTES
                )
            except _AssetTooLargeError as exc:
                self._send_json(413, {"error": str(exc)})
                return
            except ValueError as exc:
                self._send_json(404, {"error": str(exc)})
                return
            except OSError as exc:
                print(
                    f"deskpet sidecar: failed to read thumbnail for {pet_id}: {exc}",
                    file=sys.stderr,
                )
                self._send_json(500, {"error": "Failed to read thumbnail"})
                return
            self._send_bytes(
                200,
                "image/webp",
                thumb_bytes,
                cache_control=_SPRITE_CACHE_CONTROL,
                etag=_weak_etag(file_st),
            )
            return

        raw_sprite = root / pack.manifest.spritesheet_path
        try:
            sprite_st = _stat_bounded_regular_asset(raw_sprite, root, MAX_SPRITE_BYTES)
        except FileNotFoundError:
            self._send_json(404, {"error": "Unknown or invalid pet thumbnail"})
            return
        except _AssetTooLargeError as exc:
            self._send_json(413, {"error": str(exc)})
            return
        except ValueError as exc:
            self._send_json(404, {"error": str(exc)})
            return
        except OSError as exc:
            print(
                f"deskpet sidecar: failed to stat sprite for thumbnail {pet_id}: {exc}",
                file=sys.stderr,
            )
            self._send_json(500, {"error": "Failed to read thumbnail"})
            return

        etag = _weak_etag(sprite_st)
        if _etag_matches(self.headers.get("If-None-Match"), etag):
            self._send_bytes(
                304,
                "image/webp",
                b"",
                cache_control=_SPRITE_CACHE_CONTROL,
                etag=etag,
            )
            return

        cache_key = (pet_id, sprite_st.st_mtime_ns, sprite_st.st_size)
        cached_thumb = self.ctx.get_cached_thumb(cache_key)
        if cached_thumb is not None:
            self._send_bytes(
                200,
                "image/webp",
                cached_thumb,
                cache_control=_SPRITE_CACHE_CONTROL,
                etag=etag,
            )
            return

        try:
            sprite_bytes, file_st = _read_bounded_regular_file_with_stat(
                raw_sprite, MAX_SPRITE_BYTES
            )
        except _AssetTooLargeError as exc:
            self._send_json(413, {"error": str(exc)})
            return
        except ValueError as exc:
            self._send_json(404, {"error": str(exc)})
            return
        except OSError as exc:
            print(
                f"deskpet sidecar: failed to read sprite for thumbnail {pet_id}: {exc}",
                file=sys.stderr,
            )
            self._send_json(500, {"error": "Failed to read thumbnail"})
            return

        try:
            thumb_bytes = _generate_thumbnail_webp(sprite_bytes)
        except _AssetTooLargeError as exc:
            self._send_json(413, {"error": str(exc)})
            return
        except _ThumbUnavailableError as exc:
            print(
                f"deskpet sidecar: thumbnail backend unavailable for {pet_id}: {exc}",
                file=sys.stderr,
            )
            self._send_json(503, {"error": str(exc)})
            return
        except _ThumbDecodeError as exc:
            print(
                f"deskpet sidecar: failed to generate thumbnail for {pet_id}: {exc}",
                file=sys.stderr,
            )
            self._send_json(500, {"error": "Failed to generate thumbnail"})
            return

        actual_key = (pet_id, file_st.st_mtime_ns, file_st.st_size)
        self.ctx.put_cached_thumb(actual_key, thumb_bytes)
        self._send_bytes(
            200,
            "image/webp",
            thumb_bytes,
            cache_control=_SPRITE_CACHE_CONTROL,
            etag=_weak_etag(file_st),
        )

    def do_POST(self) -> None:
        path = urlsplit(self.path).path

        if path == "/api/character":
            data = self._read_json_object(bearer_token=self.ctx.session_token)
            if data is None:
                return
            pet_id = data.get("petId")
            if not isinstance(pet_id, str) or not pet_id.strip():
                self._send_json(400, {"error": "Missing petId"})
                return
            pet_id = pet_id.strip()
            packs, error = self.ctx.safe_discover_pets()
            if error:
                self._send_json(500, {"error": error})
                return
            if pet_id not in packs:
                self._send_json(404, {"error": f"Unknown petId: {pet_id}"})
                return
            try:
                update_state_snapshot(
                    self.ctx.state_file,
                    pet_id=pet_id,
                    source="sidecar",
                    lock_timeout_s=SIDECAR_STATE_LOCK_TIMEOUT_S,
                )
            except TimeoutError as exc:
                print(f"deskpet sidecar: state lock busy: {exc}", file=sys.stderr)
                self._send_json(503, {"error": "State is temporarily busy; please retry"})
                return
            except OSError as exc:
                print(f"deskpet sidecar: failed to persist state: {exc}", file=sys.stderr)
                self._send_json(500, {"error": "Failed to persist state"})
                return
            post_bridge(
                self.ctx.bridge_port,
                "/character",
                {"petId": pet_id},
                token_file=default_bridge_token_file(self.ctx.state_file),
            )
            self.ctx.invalidate_bridge_probe()
            self._send_json(200, {"ok": True, "petId": pet_id})
            return

        if path == "/api/state":
            data = self._read_json_object(bearer_token=self.ctx.session_token)
            if data is None:
                return
            try:
                state = PetState(data.get("state", ""))
            except ValueError:
                self._send_json(400, {"error": "Invalid state"})
                return
            message = sanitize_text(data.get("message"), max_len=MAX_MESSAGE_LEN)
            try:
                update_state_snapshot(
                    self.ctx.state_file,
                    state=state,
                    message=message,
                    agent_busy=False,
                    source="sidecar",
                    lock_timeout_s=SIDECAR_STATE_LOCK_TIMEOUT_S,
                )
            except TimeoutError as exc:
                print(f"deskpet sidecar: state lock busy: {exc}", file=sys.stderr)
                self._send_json(503, {"error": "State is temporarily busy; please retry"})
                return
            except OSError as exc:
                print(f"deskpet sidecar: failed to persist state: {exc}", file=sys.stderr)
                self._send_json(500, {"error": "Failed to persist state"})
                return
            post_bridge(
                self.ctx.bridge_port,
                "/event",
                {"state": state.value, "message": message, "agentBusy": False},
                token_file=default_bridge_token_file(self.ctx.state_file),
            )
            self.ctx.invalidate_bridge_probe()
            self._send_json(200, {"ok": True, "state": state.value})
            return

        if path == "/api/launch":
            self._handle_launch()
            return

        if path == "/api/recall":
            data = self._read_json_object(bearer_token=self.ctx.session_token)
            if data is None:
                return
            recalled = post_bridge(
                self.ctx.bridge_port,
                "/shutdown",
                {},
                token_file=default_bridge_token_file(self.ctx.state_file),
            )
            self.ctx.clear_launching()
            self.ctx.invalidate_bridge_probe()
            if not recalled and probe_bridge(self.ctx.bridge_port) is not None:
                self._send_json(
                    502,
                    {
                        "ok": False,
                        "recalled": False,
                        "stopped": False,
                        "error": "Failed to recall desktop pet",
                    },
                )
                return
            stopped = _wait_for_bridge_stop(self.ctx.bridge_port) if recalled else True
            self.ctx.invalidate_bridge_probe()
            self._send_json(200, {"ok": True, "recalled": recalled, "stopped": stopped})
            return

        if self._validate_framing(allow_body=True) is None:
            return
        if not self._verify_loopback_request():
            return
        self._reject_json(404, {"error": "Not found"})

    def _handle_launch(self) -> None:
        data = self._read_json_object(bearer_token=self.ctx.session_token)
        if data is None:
            return
        self.ctx.invalidate_bridge_probe()

        with self.ctx.launch_lock:
            if probe_bridge(self.ctx.bridge_port) is not None:
                self.ctx.launch_deadline_mono = None
                self.ctx.launch_proc = None
                self._send_json(200, {"ok": True, "alreadyRunning": True})
                return
            now = time.monotonic()
            if self.ctx._is_launching_locked(now):
                self._send_json(200, {"ok": True, "launching": True})
                return

            packs, error = self.ctx.safe_discover_pets()
            if error or not packs:
                self._send_json(500, {"error": error or "No valid pet packs available"})
                return

            snap = load_state_snapshot(self.ctx.state_file)
            candidate = snap.pet_id if snap else DEFAULT_PET_ID
            pet_id = (
                candidate
                if candidate in packs
                else (DEFAULT_PET_ID if DEFAULT_PET_ID in packs else next(iter(packs)))
            )
            cmd = [
                _launch_executable(),
                "-m",
                "deskpet",
                f"--pets-dir={self.ctx.pets_dir}",
                f"--pet={pet_id}",
                "--hook-port",
                str(self.ctx.bridge_port),
            ]
            child_env = os.environ.copy()
            child_env["DESKPET_DATA_DIR"] = str(self.ctx.state_file.parent)
            popen_kwargs: dict = {
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
                "env": child_env,
            }
            if _is_windows():
                popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            else:
                popen_kwargs["start_new_session"] = True
            try:
                # cmd uses resolved Python executable and validated --pet=/--pets-dir= args
                self.ctx.launch_proc = subprocess.Popen(cmd, **popen_kwargs)  # noqa: S603
                self.ctx.launch_deadline_mono = time.monotonic() + LAUNCH_WINDOW_S
            except OSError as exc:
                print(f"deskpet sidecar: failed to launch deskpet: {exc}", file=sys.stderr)
                self._send_json(500, {"error": "Failed to launch deskpet"})
                return
        self._send_json(200, {"ok": True, "launched": True})


def create_server(
    *,
    host: str = "127.0.0.1",
    port: int | None = None,
    state_file: Path | None = None,
    bridge_port: int | None = None,
    pets_dir: Path | None = None,
    theme_file: Path | None = None,
) -> LoopbackHTTPServer:
    resolved_port = _resolve_sidecar_port(port)
    resolved_state = state_file or default_state_file()
    resolved_bridge = bridge_port if bridge_port is not None else resolve_bridge_port(None)
    resolved_pets_dir = pets_dir or default_pets_dir()
    index_path = SIDECAR_DIR / "index.html"
    try:
        index_html = index_path.read_bytes()
    except OSError as exc:
        detail = exc.strerror or str(exc)
        msg = f"Failed to read sidecar asset {index_path}: {detail}"
        if exc.errno is not None:
            raise OSError(exc.errno, msg) from exc
        raise OSError(msg) from exc

    ctx = _SidecarContext(
        state_file=resolved_state,
        bridge_port=resolved_bridge,
        pets_dir=resolved_pets_dir,
        index_html=index_html,
        theme_file=theme_file,
    )
    handler_cls = type("BoundSidecarHandler", (SidecarHandler,), {"ctx": ctx})
    try:
        return LoopbackHTTPServer((host, resolved_port), handler_cls)
    except OSError as exc:
        detail = exc.strerror or str(exc)
        msg = f"Failed to bind sidecar server on {host}:{resolved_port}: {detail}"
        if exc.errno is not None:
            raise OSError(exc.errno, msg) from exc
        raise OSError(msg) from exc


def start_in_thread(server: LoopbackHTTPServer) -> threading.Thread:
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return thread


def main() -> None:
    try:
        server = create_server()
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"deskpet sidecar: failed to start: {exc}", file=sys.stderr)
        sys.exit(1)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
