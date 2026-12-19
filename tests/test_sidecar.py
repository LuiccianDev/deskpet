import importlib.util
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

from PIL import Image

SIDECAR_SERVER = (
    Path(__file__).resolve().parents[1] / "plugin" / "sidecars" / "deskpet" / "server.py"
)


def _load_sidecar_module():
    spec = importlib.util.spec_from_file_location("deskpet_sidecar", SIDECAR_SERVER)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["deskpet_sidecar"] = mod
    spec.loader.exec_module(mod)
    return mod


def _sidecar_token(srv) -> str:
    return srv.RequestHandlerClass.ctx.session_token


def _hold_sidecar_lock_worker(lock_path_str: str, ready_event, release_event) -> None:
    from deskpet.fs_safety import advisory_file_lock

    with advisory_file_lock(Path(lock_path_str), timeout_s=2.0):
        ready_event.set()
        release_event.wait(timeout=5.0)


def test_sidecar_status_config_and_mutations(tmp_path: Path):
    mod = _load_sidecar_module()
    state_file = tmp_path / "state.json"
    state_file.write_text(
        json.dumps(
            {
                "state": "coding",
                "message": "Hi",
                "agentBusy": True,
                "petId": "amber",
                "source": "hook:PreToolUse",
                "updatedAt": "2026-12-07T22:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    pets_dir = Path(__file__).resolve().parents[1] / "pets"
    srv = mod.create_server(
        host="127.0.0.1",
        port=0,
        state_file=state_file,
        bridge_port=1,
        pets_dir=pets_dir,
    )
    port = srv.server_address[1]
    thread = mod.start_in_thread(srv)
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/config", timeout=2) as cresp:
            assert cresp.status == 200
            cfg = json.loads(cresp.read().decode("utf-8"))
        assert cfg["cellWidth"] == 192
        assert "coding" in cfg["states"]

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=2) as resp:
            assert resp.status == 200
            data = json.loads(resp.read().decode("utf-8"))
        assert data["desktopRunning"] is False
        assert data["snapshot"]["state"] == "coding"
        assert data["snapshot"]["petId"] == "amber"
        assert any(
            p["id"] == "kitsune" and isinstance(p["description"], str) and "author" in p
            for p in data["pets"]
        )

        auth_headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {_sidecar_token(srv)}",
        }
        char_req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/character",
            data=json.dumps({"petId": "kitsune"}).encode(),
            headers=auth_headers,
            method="POST",
        )
        with urllib.request.urlopen(char_req, timeout=2) as r_char:
            assert r_char.status == 200

        state_req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/state",
            data=json.dumps({"state": "review", "message": "Done"}).encode(),
            headers=auth_headers,
            method="POST",
        )
        with urllib.request.urlopen(state_req, timeout=2) as r_state:
            assert r_state.status == 200

        bad_json = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/state",
            data=b"{bad",
            headers=auth_headers,
            method="POST",
        )
        try:
            urllib.request.urlopen(bad_json, timeout=2)  # noqa: S310 - loopback HTTP
            raise AssertionError("expected 400")
        except urllib.error.HTTPError as exc:
            assert exc.code == 400
            body = json.loads(exc.read().decode("utf-8"))
            assert "error" in body

        launch_no_ct = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/launch",
            data=b"",
            headers={"Authorization": f"Bearer {_sidecar_token(srv)}"},
            method="POST",
        )
        try:
            urllib.request.urlopen(launch_no_ct, timeout=2)  # noqa: S310 - loopback HTTP
            raise AssertionError("expected 415")
        except urllib.error.HTTPError as exc:
            assert exc.code == 415
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)


def test_sidecar_blocks_sprite_path_traversal(tmp_path: Path):
    mod = _load_sidecar_module()
    secret = tmp_path / "secret.webp"
    Image.new("RGBA", (16, 16), (255, 0, 0, 255)).save(secret, format="WEBP")

    pets_dir = tmp_path / "pets"
    evil_dir = pets_dir / "evil"
    evil_dir.mkdir(parents=True)
    (evil_dir / "pet.json").write_text(
        json.dumps(
            {
                "id": "evil",
                "displayName": "Evil",
                "description": "traversal",
                "spriteVersionNumber": 2,
                "spritesheetPath": "../../secret.webp",
            }
        ),
        encoding="utf-8",
    )

    srv = mod.create_server(
        host="127.0.0.1",
        port=0,
        state_file=tmp_path / "state.json",
        bridge_port=1,
        pets_dir=pets_dir,
    )
    port = srv.server_address[1]
    thread = mod.start_in_thread(srv)
    try:
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/api/sprite/evil", timeout=2)
            raise AssertionError("expected 404")
        except urllib.error.HTTPError as exc:
            assert exc.code == 404
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)


def test_sidecar_launch_sets_no_window_flag_on_windows(tmp_path: Path, monkeypatch):
    mod = _load_sidecar_module()
    pets_dir = tmp_path / "pets"
    amber = pets_dir / "amber"
    amber.mkdir(parents=True)
    (amber / "pet.json").write_text(
        json.dumps(
            {
                "id": "amber",
                "displayName": "Amber",
                "description": "test",
                "spriteVersionNumber": 2,
                "spritesheetPath": "spritesheet.webp",
            }
        ),
        encoding="utf-8",
    )
    Image.new("RGBA", (1536, 2288), (0, 0, 0, 0)).save(amber / "spritesheet.webp", format="WEBP")

    captured: dict = {}

    class DummyProc:
        def poll(self):
            return None

    def fake_popen(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        return DummyProc()

    monkeypatch.setattr(mod, "probe_bridge", lambda _port: None)
    monkeypatch.setattr(mod, "_is_windows", lambda: True)
    monkeypatch.setattr(mod.subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    monkeypatch.setattr(mod.subprocess, "DETACHED_PROCESS", 0x00000008, raising=False)
    monkeypatch.setattr(mod.subprocess, "Popen", fake_popen)

    fake_scripts = tmp_path / "Scripts"
    fake_scripts.mkdir()
    fake_py = fake_scripts / "python.exe"
    fake_pyw = fake_scripts / "pythonw.exe"
    fake_py.write_text("", encoding="utf-8")
    fake_pyw.write_text("", encoding="utf-8")
    monkeypatch.setattr(mod.sys, "executable", str(fake_py))

    srv = mod.create_server(
        host="127.0.0.1",
        port=0,
        state_file=tmp_path / "state.json",
        bridge_port=1,
        pets_dir=pets_dir,
    )
    port = srv.server_address[1]
    thread = mod.start_in_thread(srv)
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/launch",
            data=b"{}",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {_sidecar_token(srv)}",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=2) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        assert payload["ok"] is True
        assert captured["cmd"][0] == str(fake_pyw)
        assert captured["kwargs"]["creationflags"] == 0x08000000
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)


def test_sidecar_resolves_antigravity_web_port_env(monkeypatch):
    mod = _load_sidecar_module()
    monkeypatch.setenv("PORT", "48001")
    monkeypatch.setenv("ANTIGRAVITY_SIDECAR_WEB_PORT", "48002")
    assert mod._resolve_sidecar_port(None) == 48002
    monkeypatch.delenv("ANTIGRAVITY_SIDECAR_WEB_PORT")
    assert mod._resolve_sidecar_port(None) == 48001
    assert mod._resolve_sidecar_port(49999) == 49999


def test_sidecar_launch_debounces_shim_and_supports_posix(tmp_path: Path, monkeypatch):
    mod = _load_sidecar_module()
    pets_dir = tmp_path / "pets"
    amber = pets_dir / "amber"
    amber.mkdir(parents=True)
    (amber / "pet.json").write_text(
        json.dumps(
            {
                "id": "amber",
                "displayName": "Amber",
                "description": "test",
                "spriteVersionNumber": 2,
                "spritesheetPath": "spritesheet.webp",
            }
        ),
        encoding="utf-8",
    )
    Image.new("RGBA", (1536, 2288), (0, 0, 0, 0)).save(amber / "spritesheet.webp", format="WEBP")

    calls: list[dict] = []

    class ShimProc:
        def poll(self):
            return 0

    def fake_popen(cmd, **kwargs):
        calls.append({"cmd": cmd, "kwargs": kwargs})
        return ShimProc()

    monkeypatch.setattr(mod, "probe_bridge", lambda _port: None)
    monkeypatch.setattr(mod, "_is_windows", lambda: False)
    monkeypatch.setattr(mod.subprocess, "Popen", fake_popen)

    srv = mod.create_server(
        host="127.0.0.1",
        port=0,
        state_file=tmp_path / "state.json",
        bridge_port=1,
        pets_dir=pets_dir,
    )
    port = srv.server_address[1]
    thread = mod.start_in_thread(srv)
    try:
        auth_headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {_sidecar_token(srv)}",
        }
        req1 = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/launch",
            data=b"{}",
            headers=auth_headers,
            method="POST",
        )
        with urllib.request.urlopen(req1, timeout=2) as resp1:
            p1 = json.loads(resp1.read().decode("utf-8"))
        req2 = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/launch",
            data=b"{}",
            headers=auth_headers,
            method="POST",
        )
        with urllib.request.urlopen(req2, timeout=2) as resp2:
            p2 = json.loads(resp2.read().decode("utf-8"))

        assert p1.get("launched") is True
        assert p2.get("launching") is True
        assert len(calls) == 1
        assert calls[0]["kwargs"].get("start_new_session") is True
        assert "creationflags" not in calls[0]["kwargs"]
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)


def test_sidecar_recall_posts_shutdown_and_clears_cooldown(tmp_path: Path, monkeypatch):
    mod = _load_sidecar_module()
    pets_dir = tmp_path / "pets"
    amber = pets_dir / "amber"
    amber.mkdir(parents=True)
    (amber / "pet.json").write_text(
        json.dumps(
            {
                "id": "amber",
                "displayName": "Amber",
                "description": "test",
                "spriteVersionNumber": 2,
                "spritesheetPath": "spritesheet.webp",
            }
        ),
        encoding="utf-8",
    )
    Image.new("RGBA", (1536, 2288), (0, 0, 0, 0)).save(amber / "spritesheet.webp", format="WEBP")

    posted: list[tuple[int, str, dict, Path | None]] = []
    launched: list[list[str]] = []

    monkeypatch.setattr(mod, "probe_bridge", lambda _port: None)
    monkeypatch.setattr(
        mod,
        "post_bridge",
        lambda port, path, payload, *, token_file=None: (
            posted.append((port, path, payload, token_file)) or True
        ),
    )
    monkeypatch.setattr(
        mod.subprocess,
        "Popen",
        lambda cmd, **_kwargs: launched.append(cmd) or object(),
    )

    srv = mod.create_server(
        host="127.0.0.1",
        port=0,
        state_file=tmp_path / "state.json",
        bridge_port=47890,
        pets_dir=pets_dir,
    )
    port = srv.server_address[1]
    thread = mod.start_in_thread(srv)
    try:
        auth_headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {_sidecar_token(srv)}",
        }
        r1 = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/launch",
            data=b"{}",
            headers=auth_headers,
            method="POST",
        )
        with urllib.request.urlopen(r1, timeout=2) as resp:
            assert json.loads(resp.read().decode("utf-8"))["launched"] is True

        recall_req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/recall",
            data=b"{}",
            headers=auth_headers,
            method="POST",
        )
        with urllib.request.urlopen(recall_req, timeout=2) as resp:
            recall_payload = json.loads(resp.read().decode("utf-8"))
        assert recall_payload == {"ok": True, "recalled": True, "stopped": True}
        assert posted == [(47890, "/shutdown", {}, tmp_path / "bridge.token")]

        r2 = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/launch",
            data=b"{}",
            headers=auth_headers,
            method="POST",
        )
        with urllib.request.urlopen(r2, timeout=2) as resp:
            assert json.loads(resp.read().decode("utf-8"))["launched"] is True
        assert len(launched) == 2
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)


def test_sidecar_status_includes_antigravity_theme(tmp_path: Path):
    mod = _load_sidecar_module()
    theme_file = tmp_path / "app_storage.json"
    theme_file.write_text(
        json.dumps({"theme-preset-dark": "Dracula", "hubSurfaceBackgroundColor": "#282A36"}),
        encoding="utf-8",
    )
    srv = mod.create_server(
        host="127.0.0.1",
        port=0,
        state_file=tmp_path / "state.json",
        bridge_port=1,
        pets_dir=Path(__file__).resolve().parents[1] / "pets",
        theme_file=theme_file,
    )
    port = srv.server_address[1]
    thread = mod.start_in_thread(srv)
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=2) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        assert data["theme"] == {
            "background": "#282a36",
            "foreground": "#f8f8f2",
            "accent": "#bd93f9",
            "preset": "Dracula",
        }
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)


def test_sidecar_status_theme_fallback(tmp_path: Path):
    mod = _load_sidecar_module()
    srv = mod.create_server(
        host="127.0.0.1",
        port=0,
        state_file=tmp_path / "state.json",
        bridge_port=1,
        pets_dir=Path(__file__).resolve().parents[1] / "pets",
        theme_file=tmp_path / "missing_app_storage.json",
    )
    port = srv.server_address[1]
    thread = mod.start_in_thread(srv)
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=2) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        assert data["theme"] == {
            "background": "#18191c",
            "foreground": "#e4e6eb",
            "accent": "#4da8da",
            "preset": "Default",
        }
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)


def test_sidecar_serves_variant_and_blocks_traversal(tmp_path: Path):
    mod = _load_sidecar_module()
    pets_dir = tmp_path / "pets"
    amber = pets_dir / "amber"
    (amber / "variants").mkdir(parents=True)
    Image.new("RGBA", (1536, 2288), (0, 0, 0, 0)).save(amber / "spritesheet.webp", format="WEBP")
    Image.new("RGBA", (1152, 208), (10, 20, 30, 255)).save(
        amber / "variants" / "coding_v2.webp", format="WEBP"
    )
    (amber / "pet.json").write_text(
        json.dumps(
            {
                "id": "amber",
                "displayName": "Amber",
                "description": "test",
                "spriteVersionNumber": 2,
                "spritesheetPath": "spritesheet.webp",
                "variants": {
                    "coding": [
                        {
                            "id": "v2",
                            "path": "variants/coding_v2.webp",
                            "frames": 6,
                            "triggers": ["PreToolUse:run_command"],
                        }
                    ]
                },
            }
        ),
        encoding="utf-8",
    )

    srv = mod.create_server(
        host="127.0.0.1",
        port=0,
        state_file=tmp_path / "state.json",
        bridge_port=1,
        pets_dir=pets_dir,
    )
    port = srv.server_address[1]
    thread = mod.start_in_thread(srv)
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=2) as resp:
            status = json.loads(resp.read().decode("utf-8"))
        amber_info = next(p for p in status["pets"] if p["id"] == "amber")
        assert "coding" in amber_info["variants"]
        assert amber_info["variants"]["coding"][0]["id"] == "v2"

        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/api/variant/amber/coding/v2", timeout=2
        ) as vresp:
            assert vresp.status == 200
            assert vresp.headers["Content-Type"] == "image/webp"

        try:
            urllib.request.urlopen(
                f"http://127.0.0.1:{port}/api/variant/amber/coding/missing", timeout=2
            )
            raise AssertionError("expected 404")
        except urllib.error.HTTPError as exc:
            assert exc.code == 404
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)


def test_sidecar_index_bakes_ide_theme_at_first_paint(tmp_path: Path):
    mod = _load_sidecar_module()
    theme_file = tmp_path / "app_storage.json"
    theme_file.write_text(
        json.dumps({"theme-preset-dark": "Dracula", "hubSurfaceBackgroundColor": "#282A36"}),
        encoding="utf-8",
    )
    srv = mod.create_server(
        host="127.0.0.1",
        port=0,
        state_file=tmp_path / "state.json",
        bridge_port=1,
        pets_dir=Path(__file__).resolve().parents[1] / "pets",
        theme_file=theme_file,
    )
    port = srv.server_address[1]
    mod.start_in_thread(srv)
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=2) as resp:
            html = resp.read().decode("utf-8")
        injected_css = (
            ":root{color-scheme:dark;--ide-bg:#282a36;--ide-fg:#f8f8f2;"
            "--ide-accent:#bd93f9;--accent-ink:#0e1116;}"
        )
        assert injected_css in html
        assert html.index("--ide-bg: #18191c;") < html.index(injected_css)
        assert "/*__BOOT_CSS__*/" not in html
        assert "/*__BOOT_THEME__*/" not in html
        assert "/*__BOOT_TOKEN__*/" not in html
        assert f'const SIDECAR_TOKEN = "{_sidecar_token(srv)}";' in html
        assert resp.headers["X-Content-Type-Options"] == "nosniff"
        assert resp.headers["Referrer-Policy"] == "no-referrer"
        assert "X-Frame-Options" not in resp.headers
        assert "default-src 'self'" in resp.headers["Content-Security-Policy"]
        assert "uniform float u_aspect;" in html
        assert "drawCurrent();" in html

        import re
        import shutil
        import subprocess

        m = re.search(
            r"let ideTheme = Object\.assign\(\{.*?\},\s*(\{.*?\})\s*\);",
            html,
            re.DOTALL,
        )
        assert m is not None, "Injected ideTheme Object.assign payload is malformed"
        assert json.loads(m.group(1)) == {
            "background": "#282a36",
            "foreground": "#f8f8f2",
            "accent": "#bd93f9",
            "preset": "Dracula",
        }
        assert "} null)" not in html

        node = shutil.which("node")
        if node:
            script_match = re.search(r"<script>(.*)</script>", html, re.DOTALL)
            assert script_match is not None
            js_file = tmp_path / "boot_check.js"
            js_file.write_text(script_match.group(1), encoding="utf-8")
            proc = subprocess.run(  # noqa: S603 - fixed node syntax check on temp file
                [node, "--check", str(js_file)], capture_output=True, text=True
            )
            assert proc.returncode == 0, f"Sidecar JS syntax error: {proc.stderr}"
    finally:
        srv.shutdown()
        srv.server_close()


def test_sidecar_state_sanitizes_and_caps_message(tmp_path: Path, monkeypatch):
    from deskpet.hooks import MAX_MESSAGE_LEN, load_state_snapshot

    mod = _load_sidecar_module()
    posted: list[tuple[int, str, dict, Path | None]] = []
    monkeypatch.setattr(
        mod,
        "post_bridge",
        lambda port, path, payload, *, token_file=None: (
            posted.append((port, path, payload, token_file)) or True
        ),
    )

    state_file = tmp_path / "state.json"
    srv = mod.create_server(
        host="127.0.0.1",
        port=0,
        state_file=state_file,
        bridge_port=47890,
        pets_dir=Path(__file__).resolve().parents[1] / "pets",
    )
    port = srv.server_address[1]
    thread = mod.start_in_thread(srv)
    try:
        dirty_message = "\x1b[31mDone\x00\r\n" + ("x" * 300) + "\x1b[0m"
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/state",
            data=json.dumps({"state": "review", "message": dirty_message}).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {_sidecar_token(srv)}",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=2) as resp:
            assert resp.status == 200

        snap = load_state_snapshot(state_file)
        assert snap is not None
        assert len(snap.message) == MAX_MESSAGE_LEN
        assert snap.message.startswith("Donex")
        assert "\x00" not in snap.message
        assert "\r" not in snap.message
        assert "\n" not in snap.message
        assert "\x1b" not in snap.message

        assert len(posted) == 1
        _, bridge_path, bridge_payload, bridge_token_file = posted[0]
        assert bridge_path == "/event"
        assert bridge_payload["message"] == snap.message
        assert bridge_token_file == tmp_path / "bridge.token"
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)


def test_sidecar_filters_invalid_packs_from_status_and_character(tmp_path: Path):
    mod = _load_sidecar_module()
    pets_dir = tmp_path / "pets"

    valid = pets_dir / "amber"
    valid.mkdir(parents=True)
    (valid / "pet.json").write_text(
        json.dumps(
            {
                "id": "amber",
                "displayName": "Amber",
                "description": "valid",
                "spriteVersionNumber": 2,
                "spritesheetPath": "spritesheet.webp",
            }
        ),
        encoding="utf-8",
    )
    Image.new("RGBA", (1536, 2288), (0, 0, 0, 0)).save(valid / "spritesheet.webp", format="WEBP")

    invalid = pets_dir / "evil"
    invalid.mkdir(parents=True)
    (invalid / "pet.json").write_text(
        json.dumps(
            {
                "id": "evil",
                "displayName": "Evil",
                "description": "traversal",
                "spriteVersionNumber": 2,
                "spritesheetPath": "../../secret.webp",
            }
        ),
        encoding="utf-8",
    )

    srv = mod.create_server(
        host="127.0.0.1",
        port=0,
        state_file=tmp_path / "state.json",
        bridge_port=1,
        pets_dir=pets_dir,
    )
    port = srv.server_address[1]
    thread = mod.start_in_thread(srv)
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=2) as resp:
            status = json.loads(resp.read().decode("utf-8"))
        assert [p["id"] for p in status["pets"]] == ["amber"]

        bad_char = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/character",
            data=json.dumps({"petId": "evil"}).encode(),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {_sidecar_token(srv)}",
            },
            method="POST",
        )
        try:
            urllib.request.urlopen(bad_char, timeout=2)
            raise AssertionError("expected 404")
        except urllib.error.HTTPError as exc:
            assert exc.code == 404
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)


def test_sidecar_rejects_oversized_sprite_and_variant(tmp_path: Path):
    from deskpet.models import MAX_SPRITE_BYTES

    mod = _load_sidecar_module()
    pets_dir = tmp_path / "pets"

    big_sprite = pets_dir / "big-sprite"
    big_sprite.mkdir(parents=True)
    (big_sprite / "pet.json").write_text(
        json.dumps(
            {
                "id": "big-sprite",
                "displayName": "Big",
                "description": "oversized sprite",
                "spriteVersionNumber": 2,
                "spritesheetPath": "spritesheet.webp",
            }
        ),
        encoding="utf-8",
    )
    with (big_sprite / "spritesheet.webp").open("wb") as fh:
        fh.truncate(MAX_SPRITE_BYTES + 1)

    big_var = pets_dir / "big-var"
    (big_var / "variants").mkdir(parents=True)
    Image.new("RGBA", (1536, 2288), (0, 0, 0, 0)).save(big_var / "spritesheet.webp", format="WEBP")
    with (big_var / "variants" / "coding_v2.webp").open("wb") as fh:
        fh.truncate(MAX_SPRITE_BYTES + 1)
    (big_var / "pet.json").write_text(
        json.dumps(
            {
                "id": "big-var",
                "displayName": "BigVar",
                "description": "oversized variant",
                "spriteVersionNumber": 2,
                "spritesheetPath": "spritesheet.webp",
                "variants": {
                    "coding": [{"id": "v2", "path": "variants/coding_v2.webp", "frames": 6}]
                },
            }
        ),
        encoding="utf-8",
    )

    srv = mod.create_server(
        host="127.0.0.1",
        port=0,
        state_file=tmp_path / "state.json",
        bridge_port=1,
        pets_dir=pets_dir,
    )
    port = srv.server_address[1]
    thread = mod.start_in_thread(srv)
    try:
        for url in (
            f"http://127.0.0.1:{port}/api/sprite/big-sprite",
            f"http://127.0.0.1:{port}/api/variant/big-var/coding/v2",
        ):
            try:
                urllib.request.urlopen(url, timeout=2)
                raise AssertionError(f"expected error for {url}")
            except urllib.error.HTTPError as exc:
                assert exc.code in (404, 413)
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)

    # Also verify the bounded reader helper enforces max_bytes directly.
    small_file = tmp_path / "small.webp"
    small_file.write_bytes(b"x" * 32)
    try:
        mod._read_bounded_regular_file(small_file, max_bytes=16)
        raise AssertionError("expected _AssetTooLargeError")
    except mod._AssetTooLargeError:
        pass


def test_sidecar_launch_uses_equals_flags_for_pet_and_pets_dir(tmp_path: Path, monkeypatch):
    mod = _load_sidecar_module()
    pets_dir = tmp_path / "pets"
    amber = pets_dir / "amber"
    amber.mkdir(parents=True)
    (amber / "pet.json").write_text(
        json.dumps(
            {
                "id": "amber",
                "displayName": "Amber",
                "description": "test",
                "spriteVersionNumber": 2,
                "spritesheetPath": "spritesheet.webp",
            }
        ),
        encoding="utf-8",
    )
    Image.new("RGBA", (1536, 2288), (0, 0, 0, 0)).save(amber / "spritesheet.webp", format="WEBP")

    captured: list[list[str]] = []
    monkeypatch.setattr(mod, "probe_bridge", lambda _port: None)
    monkeypatch.setattr(
        mod.subprocess, "Popen", lambda cmd, **_kw: captured.append(cmd) or object()
    )

    srv = mod.create_server(
        host="127.0.0.1",
        port=0,
        state_file=tmp_path / "state.json",
        bridge_port=47890,
        pets_dir=pets_dir,
    )
    port = srv.server_address[1]
    thread = mod.start_in_thread(srv)
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/launch",
            data=b"{}",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {_sidecar_token(srv)}",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=2) as resp:
            assert json.loads(resp.read().decode("utf-8"))["launched"] is True
        assert len(captured) == 1
        cmd = captured[0]
        assert "--pet=amber" in cmd
        assert f"--pets-dir={pets_dir}" in cmd
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)


def test_sidecar_requires_bearer_token_and_enforces_headers(tmp_path: Path, monkeypatch):
    mod = _load_sidecar_module()
    launched = []
    monkeypatch.setattr(mod.subprocess, "Popen", lambda *a, **kw: launched.append((a, kw)))
    srv = mod.create_server(
        host="127.0.0.1",
        port=0,
        state_file=tmp_path / "state.json",
        bridge_port=1,
        pets_dir=Path(__file__).resolve().parents[1] / "pets",
    )
    port = srv.server_address[1]
    thread = mod.start_in_thread(srv)
    try:
        for endpoint, body in (
            ("/api/launch", {}),
            ("/api/recall", {}),
            ("/api/state", {"state": "coding"}),
            ("/api/character", {"petId": "amber"}),
        ):
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}{endpoint}",
                data=json.dumps(body).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                urllib.request.urlopen(req, timeout=2)
                raise AssertionError(f"expected 401 on {endpoint}")
            except urllib.error.HTTPError as exc:
                assert exc.code == 401
                assert exc.headers["X-Frame-Options"] == "DENY"

        assert launched == []

        wrong_port = port + 1 if port < 65535 else port - 1
        bad_origin = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/launch",
            data=b"{}",
            headers={
                "Content-Type": "application/json",
                "Origin": f"http://127.0.0.1:{wrong_port}",
                "Authorization": f"Bearer {_sidecar_token(srv)}",
            },
            method="POST",
        )
        try:
            urllib.request.urlopen(bad_origin, timeout=2)
            raise AssertionError("expected 403 on cross-port Origin")
        except urllib.error.HTTPError as exc:
            assert exc.code == 403

        same_site = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/launch",
            data=b"{}",
            headers={
                "Content-Type": "application/json",
                "Sec-Fetch-Site": "same-site",
                "Authorization": f"Bearer {_sidecar_token(srv)}",
            },
            method="POST",
        )
        try:
            urllib.request.urlopen(same_site, timeout=2)
            raise AssertionError("expected 403 on Sec-Fetch-Site: same-site")
        except urllib.error.HTTPError as exc:
            assert exc.code == 403
        assert launched == []
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)


def test_sidecar_sanitizes_500_errors_and_logs_to_stderr(tmp_path: Path, monkeypatch, capsys):
    mod = _load_sidecar_module()
    broken_pets = tmp_path / "secret_local_path" / "pets"
    bad_pack = broken_pets / "broken"
    bad_pack.mkdir(parents=True)
    (bad_pack / "pet.json").write_text("{invalid json", encoding="utf-8")

    srv = mod.create_server(
        host="127.0.0.1",
        port=0,
        state_file=tmp_path / "state.json",
        bridge_port=1,
        pets_dir=broken_pets,
    )
    port = srv.server_address[1]
    thread = mod.start_in_thread(srv)
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=2) as resp:
            status_payload = json.loads(resp.read().decode("utf-8"))
        assert status_payload["error"] == "Failed to load pet packs"
        assert "secret_local_path" not in json.dumps(status_payload)

        for path in ("/api/sprite/broken", "/api/variant/broken/coding/v1"):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=2)
                raise AssertionError(f"expected 500 on {path}")
            except urllib.error.HTTPError as exc:
                assert exc.code == 500
                body = exc.read().decode("utf-8")
                assert "secret_local_path" not in body
                assert json.loads(body) == {"error": "Failed to load pet packs"}

        auth_headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {_sidecar_token(srv)}",
        }
        for endpoint, payload in (
            ("/api/character", {"petId": "broken"}),
            ("/api/launch", {}),
        ):
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}{endpoint}",
                data=json.dumps(payload).encode(),
                headers=auth_headers,
                method="POST",
            )
            try:
                urllib.request.urlopen(req, timeout=2)
                raise AssertionError(f"expected 500 on {endpoint}")
            except urllib.error.HTTPError as exc:
                assert exc.code == 500
                body = exc.read().decode("utf-8")
                assert "secret_local_path" not in body
                assert json.loads(body) == {"error": "Failed to load pet packs"}

        def boom_persist(*_a, **_kw):
            raise OSError(f"cannot write {tmp_path / 'secret_local_path' / 'state.json'}")

        monkeypatch.setattr(mod, "update_state_snapshot", boom_persist)
        state_req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/state",
            data=json.dumps({"state": "coding"}).encode(),
            headers=auth_headers,
            method="POST",
        )
        try:
            urllib.request.urlopen(state_req, timeout=2)
            raise AssertionError("expected 500 on /api/state")
        except urllib.error.HTTPError as exc:
            assert exc.code == 500
            body = exc.read().decode("utf-8")
            assert "secret_local_path" not in body
            assert json.loads(body) == {"error": "Failed to persist state"}

        stderr = capsys.readouterr().err
        assert "secret_local_path" in stderr
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)


def test_sidecar_index_allows_ide_embedding_while_keeping_api_strict(tmp_path: Path):
    mod = _load_sidecar_module()
    srv = mod.create_server(
        host="127.0.0.1",
        port=0,
        state_file=tmp_path / "state.json",
        bridge_port=1,
        pets_dir=Path(__file__).resolve().parents[1] / "pets",
    )
    port = srv.server_address[1]
    thread = mod.start_in_thread(srv)
    try:
        expected_ancestors = (
            "frame-ancestors 'self' "
            "http://127.0.0.1:* http://localhost:* http://[::1]:* "
            "https://127.0.0.1:* https://localhost:* https://[::1]:* "
            "vscode-webview: vscode-file: antigravity:"
        )
        for site in ("same-site", "cross-site"):
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/",
                headers={"Sec-Fetch-Site": site},
            )
            with urllib.request.urlopen(req, timeout=2) as resp:
                assert resp.status == 200
                assert "X-Frame-Options" not in resp.headers
                csp = resp.headers["Content-Security-Policy"]
                assert "object-src 'none'" in csp
                assert expected_ancestors in csp

            api_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/status",
                headers={"Sec-Fetch-Site": site},
            )
            try:
                urllib.request.urlopen(api_req, timeout=2)
                raise AssertionError(f"expected 403 on /api/status with Sec-Fetch-Site: {site}")
            except urllib.error.HTTPError as exc:
                assert exc.code == 403
                assert exc.headers["X-Frame-Options"] == "DENY"
                assert "frame-ancestors 'none'" in exc.headers["Content-Security-Policy"]

        proxy_port = port + 1 if port < 65535 else port - 1
        proxied_status = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/status",
            headers={
                "Host": f"127.0.0.1:{proxy_port}",
                "Sec-Fetch-Site": "same-origin",
            },
        )
        with urllib.request.urlopen(proxied_status, timeout=2) as resp:
            assert resp.status == 200

        proxied_post = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/state",
            data=json.dumps({"state": "coding"}).encode(),
            headers={
                "Host": f"127.0.0.1:{proxy_port}",
                "Origin": f"http://127.0.0.1:{proxy_port}",
                "Sec-Fetch-Site": "same-origin",
                "Content-Type": "application/json",
                "Authorization": f"Bearer {_sidecar_token(srv)}",
            },
            method="POST",
        )
        with urllib.request.urlopen(proxied_post, timeout=2) as resp:
            assert resp.status == 200
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)


def test_sidecar_index_renders_focus_ui_controls(tmp_path: Path):
    mod = _load_sidecar_module()
    srv = mod.create_server(
        host="127.0.0.1",
        port=0,
        state_file=tmp_path / "state.json",
        bridge_port=1,
        pets_dir=Path(__file__).resolve().parents[1] / "pets",
    )
    port = srv.server_address[1]
    thread = mod.start_in_thread(srv)
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=2) as resp:
            assert resp.status == 200
            html = resp.read().decode("utf-8")
            for marker in (
                'id="pet-strip"',
                'id="pet-active-pill"',
                'id="widget-stack"',
                'id="focus-card"',
                'id="focus-time"',
                'id="tasks-card"',
                'id="task-form"',
                'id="state-buttons"',
                'id="msg-form"',
                'id="cmd-menu"',
                'id="reminder-bar"',
                "function handleCommandInput(",
                "function scheduleReminder(",
                'id="depth-pct"',
                "uniform float u_mode;",
            ):
                assert marker in html
            assert 'id="pet-meta"' not in html
            assert 'id="behavior-details"' not in html
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)


def test_sidecar_frame_ancestors_env_appends_valid_and_rejects_malformed(
    monkeypatch, capsys, tmp_path: Path
):
    mod = _load_sidecar_module()
    srv = mod.create_server(
        host="127.0.0.1",
        port=0,
        state_file=tmp_path / "state.json",
        bridge_port=1,
        pets_dir=Path(__file__).resolve().parents[1] / "pets",
    )
    port = srv.server_address[1]
    thread = mod.start_in_thread(srv)
    try:
        monkeypatch.setenv(
            "DESKPET_FRAME_ANCESTORS",
            "custom-ide: https://ide.local:8443 antigravity:",
        )
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=2) as resp:
            assert resp.status == 200
            csp = resp.headers["Content-Security-Policy"]
            fa = csp.split("frame-ancestors ", 1)[1].split(";", 1)[0]
            tokens = fa.split(" ")
            assert "custom-ide:" in tokens
            assert "https://ide.local:8443" in tokens
            assert tokens.count("antigravity:") == 1

        monkeypatch.setenv(
            "DESKPET_FRAME_ANCESTORS",
            "* https://* http: https: bad;script-src good-ide: bad\r\ninjected: https://ide.local:99999",
        )
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=2) as resp:
            assert resp.status == 200
            csp = resp.headers["Content-Security-Policy"]
            fa = csp.split("frame-ancestors ", 1)[1].split(";", 1)[0]
            tokens = fa.split(" ")
            assert "good-ide:" in tokens
            assert "*" not in tokens
            assert "https://*" not in tokens
            assert "http:" not in tokens
            assert "https:" not in tokens
            assert "bad;script-src" not in tokens
            assert "script-src" not in tokens
            assert "https://ide.local:99999" not in tokens
            assert "\r" not in csp and "\n" not in csp

        stderr = capsys.readouterr().err
        assert "ignoring invalid DESKPET_FRAME_ANCESTORS token" in stderr
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)


def test_sidecar_bounded_reader_rejects_symlink_dir_and_fifo_promptly(tmp_path: Path):
    import os
    import time

    import pytest

    mod = _load_sidecar_module()

    real = tmp_path / "real.webp"
    real.write_bytes(b"abcd")
    assert mod._read_bounded_regular_file(real, max_bytes=4) == b"abcd"

    dir_path = tmp_path / "subdir"
    dir_path.mkdir()
    with pytest.raises(ValueError, match="regular file"):
        mod._read_bounded_regular_file(dir_path, max_bytes=16)

    sym = tmp_path / "link.webp"
    try:
        os.symlink(real, sym)
    except OSError:
        sym = None
    if sym is not None:
        with pytest.raises(ValueError, match="regular file"):
            mod._read_bounded_regular_file(sym, max_bytes=16)

    if hasattr(os, "mkfifo"):
        fifo = tmp_path / "asset.fifo"
        os.mkfifo(fifo)
        start = time.monotonic()
        with pytest.raises(ValueError, match="regular file"):
            mod._read_bounded_regular_file(fifo, max_bytes=16)
        assert time.monotonic() - start < 1.0


def test_sidecar_isolates_corrupt_pack_and_serves_valid_pack(tmp_path: Path, monkeypatch, capsys):
    mod = _load_sidecar_module()
    pets_dir = tmp_path / "pets"

    valid = pets_dir / "ryu-chan"
    (valid / "variants").mkdir(parents=True)
    Image.new("RGBA", (1536, 2288), (0, 0, 0, 0)).save(valid / "spritesheet.webp", format="WEBP")
    Image.new("RGBA", (1152, 208), (10, 20, 30, 255)).save(
        valid / "variants" / "coding_v2.webp", format="WEBP"
    )
    (valid / "pet.json").write_text(
        json.dumps(
            {
                "id": "ryu-chan",
                "displayName": "Ryu-chan",
                "description": "valid",
                "spriteVersionNumber": 2,
                "spritesheetPath": "spritesheet.webp",
                "variants": {
                    "coding": [
                        {
                            "id": "v2",
                            "path": "variants/coding_v2.webp",
                            "frames": 6,
                        }
                    ]
                },
            }
        ),
        encoding="utf-8",
    )

    broken = pets_dir / "broken"
    broken.mkdir(parents=True)
    (broken / "pet.json").write_text("{corrupt json", encoding="utf-8")

    launched: list[list[str]] = []
    monkeypatch.setattr(mod, "probe_bridge", lambda _port: None)
    monkeypatch.setattr(
        mod.subprocess, "Popen", lambda cmd, **_kw: launched.append(cmd) or object()
    )

    srv = mod.create_server(
        host="127.0.0.1",
        port=0,
        state_file=tmp_path / "state.json",
        bridge_port=47890,
        pets_dir=pets_dir,
    )
    port = srv.server_address[1]
    thread = mod.start_in_thread(srv)
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=2) as resp:
            assert resp.status == 200
            status = json.loads(resp.read().decode("utf-8"))
        assert [p["id"] for p in status["pets"]] == ["ryu-chan"]
        assert "error" not in status

        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/api/sprite/ryu-chan", timeout=2
        ) as sresp:
            assert sresp.status == 200
            assert sresp.headers["Content-Type"] == "image/webp"

        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/api/variant/ryu-chan/coding/v2", timeout=2
        ) as vresp:
            assert vresp.status == 200
            assert vresp.headers["Content-Type"] == "image/webp"

        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/api/sprite/broken", timeout=2)
            raise AssertionError("expected 404 for broken sprite")
        except urllib.error.HTTPError as exc:
            assert exc.code == 404

        auth_headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {_sidecar_token(srv)}",
        }
        char_req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/character",
            data=json.dumps({"petId": "ryu-chan"}).encode(),
            headers=auth_headers,
            method="POST",
        )
        with urllib.request.urlopen(char_req, timeout=2) as cresp:
            assert cresp.status == 200
            assert json.loads(cresp.read().decode("utf-8")) == {"ok": True, "petId": "ryu-chan"}

        launch_req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/launch",
            data=b"{}",
            headers=auth_headers,
            method="POST",
        )
        with urllib.request.urlopen(launch_req, timeout=2) as lresp:
            assert lresp.status == 200
            assert json.loads(lresp.read().decode("utf-8"))["launched"] is True
        assert len(launched) == 1
        assert "--pet=ryu-chan" in launched[0]

        stderr = capsys.readouterr().err
        assert "failed to discover pets" in stderr
        assert "broken" in stderr
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)


def test_sidecar_handles_unreadable_pets_dir_without_dropping_connections(
    tmp_path: Path, monkeypatch, capsys
):
    mod = _load_sidecar_module()
    pets_dir = tmp_path / "unreadable_pets"
    pets_dir.mkdir(parents=True)

    orig_iterdir = Path.iterdir

    def guarded_iterdir(self: Path):
        if self == pets_dir:
            raise PermissionError("Permission denied")
        return orig_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", guarded_iterdir)
    monkeypatch.setattr(mod, "probe_bridge", lambda _port: None)

    srv = mod.create_server(
        host="127.0.0.1",
        port=0,
        state_file=tmp_path / "state.json",
        bridge_port=1,
        pets_dir=pets_dir,
    )
    port = srv.server_address[1]
    thread = mod.start_in_thread(srv)
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=2) as resp:
            assert resp.status == 200
            status = json.loads(resp.read().decode("utf-8"))
        assert status["pets"] == []
        assert status["error"] == "Failed to load pet packs"
        assert "unreadable_pets" not in json.dumps(status)

        for path in ("/api/sprite/ryu-chan", "/api/variant/ryu-chan/coding/v2"):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=2)
                raise AssertionError(f"expected 500 on {path}")
            except urllib.error.HTTPError as exc:
                assert exc.code == 500
                body = exc.read().decode("utf-8")
                assert "unreadable_pets" not in body
                assert json.loads(body) == {"error": "Failed to load pet packs"}

        auth_headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {_sidecar_token(srv)}",
        }
        for endpoint, payload in (
            ("/api/character", {"petId": "ryu-chan"}),
            ("/api/launch", {}),
        ):
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}{endpoint}",
                data=json.dumps(payload).encode(),
                headers=auth_headers,
                method="POST",
            )
            try:
                urllib.request.urlopen(req, timeout=2)
                raise AssertionError(f"expected 500 on {endpoint}")
            except urllib.error.HTTPError as exc:
                assert exc.code == 500
                body = exc.read().decode("utf-8")
                assert "unreadable_pets" not in body
                assert json.loads(body) == {"error": "Failed to load pet packs"}

        stderr = capsys.readouterr().err
        assert "unreadable_pets" in stderr
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)


def test_sidecar_ignores_foreign_listener_on_bridge_port(tmp_path: Path, monkeypatch):
    import threading

    from deskpet.bridge import JsonHTTPHandler, LoopbackHTTPServer

    mod = _load_sidecar_module()
    foreign_payload = {"body": {"status": "healthy"}}

    class ForeignHandler(JsonHTTPHandler):
        def do_GET(self) -> None:
            self._send_json(200, foreign_payload["body"])

    foreign = LoopbackHTTPServer(("127.0.0.1", 0), ForeignHandler)
    foreign_port = foreign.server_address[1]
    foreign_thread = threading.Thread(target=foreign.serve_forever, daemon=True)
    foreign_thread.start()

    launched: list[list[str]] = []
    monkeypatch.setattr(
        mod.subprocess, "Popen", lambda cmd, **_kw: launched.append(cmd) or object()
    )

    srv = mod.create_server(
        host="127.0.0.1",
        port=0,
        state_file=tmp_path / "state.json",
        bridge_port=foreign_port,
        pets_dir=Path(__file__).resolve().parents[1] / "pets",
    )
    port = srv.server_address[1]
    thread = mod.start_in_thread(srv)
    try:
        for body in ({}, {"status": "healthy"}, {"ok": True}, {"ok": False, "service": "deskpet"}):
            foreign_payload["body"] = body
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=2) as resp:
                status = json.loads(resp.read().decode("utf-8"))
            assert status["desktopRunning"] is False

        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/launch",
            data=b"{}",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {_sidecar_token(srv)}",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=2) as resp:
            launch_payload = json.loads(resp.read().decode("utf-8"))
        assert launch_payload == {"ok": True, "launched": True}
        assert len(launched) == 1

        foreign_payload["body"] = {
            "ok": True,
            "service": "deskpet",
            "petId": "kitsune",
            "state": "coding",
            "agentBusy": True,
        }
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=2) as resp:
            status = json.loads(resp.read().decode("utf-8"))
        assert status["desktopRunning"] is True
        assert status["snapshot"]["petId"] == "kitsune"
        assert status["snapshot"]["state"] == "coding"
        assert status["snapshot"]["agentBusy"] is True

        req2 = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/launch",
            data=b"{}",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {_sidecar_token(srv)}",
            },
            method="POST",
        )
        with urllib.request.urlopen(req2, timeout=2) as resp:
            launch_payload2 = json.loads(resp.read().decode("utf-8"))
        assert launch_payload2 == {"ok": True, "alreadyRunning": True}
        assert len(launched) == 1
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)
        foreign.shutdown()
        foreign.server_close()
        foreign_thread.join(timeout=2)


def test_sidecar_resolve_port_rejects_invalid_explicit_ports():
    import pytest

    mod = _load_sidecar_module()
    assert mod._resolve_sidecar_port(0) == 0
    assert mod._resolve_sidecar_port(65535) == 65535

    for bad_port in (True, False, -1, 65536, "8080"):
        with pytest.raises(ValueError):
            mod._resolve_sidecar_port(bad_port)


def test_sidecar_create_server_and_main_handle_busy_port_and_missing_index(
    tmp_path: Path, monkeypatch, capsys
):
    import pytest

    mod = _load_sidecar_module()
    pets_dir = Path(__file__).resolve().parents[1] / "pets"

    # 1) Busy sidecar port raises contextual OSError in create_server and exits 1 in main
    occupant = mod.create_server(
        host="127.0.0.1",
        port=0,
        state_file=tmp_path / "state.json",
        bridge_port=1,
        pets_dir=pets_dir,
    )
    busy_port = occupant.server_address[1]
    try:
        with pytest.raises(OSError, match=f"127\\.0\\.0\\.1:{busy_port}"):
            mod.create_server(
                host="127.0.0.1",
                port=busy_port,
                state_file=tmp_path / "state.json",
                bridge_port=1,
                pets_dir=pets_dir,
            )

        monkeypatch.setenv("ANTIGRAVITY_SIDECAR_WEB_PORT", str(busy_port))
        with pytest.raises(SystemExit) as exc_info:
            mod.main()
        assert exc_info.value.code == 1
        err = capsys.readouterr().err
        assert "deskpet sidecar: failed to start:" in err
        assert str(busy_port) in err
    finally:
        occupant.server_close()

    # 2) Missing index.html raises contextual OSError in create_server and exits 1 in main
    monkeypatch.delenv("ANTIGRAVITY_SIDECAR_WEB_PORT", raising=False)
    monkeypatch.setattr(mod, "SIDECAR_DIR", tmp_path)
    with pytest.raises(OSError, match="index\\.html"):
        mod.create_server(
            host="127.0.0.1",
            port=0,
            state_file=tmp_path / "state.json",
            bridge_port=1,
            pets_dir=pets_dir,
        )

    with pytest.raises(SystemExit) as exc_info:
        mod.main()
    assert exc_info.value.code == 1
    err = capsys.readouterr().err
    assert "deskpet sidecar: failed to start:" in err
    assert "index.html" in err


def test_sidecar_custom_state_file_authenticates_all_bridge_mutations(tmp_path: Path, monkeypatch):
    from deskpet.bridge import BridgeCallbacks, BridgeServer
    from deskpet.hooks import default_bridge_token_file
    from deskpet.models import PetState

    # Point DESKPET_DATA_DIR elsewhere to prove sidecar uses state_file-adjacent bridge.token.
    monkeypatch.setenv("DESKPET_DATA_DIR", str(tmp_path / "unused_env_dir"))
    custom_dir = tmp_path / "custom_data"
    state_file = custom_dir / "state.json"
    token_file = default_bridge_token_file(state_file)

    events: list[tuple[PetState, str, bool]] = []
    characters: list[str] = []
    quits: list[bool] = []

    cb = BridgeCallbacks(
        on_event=lambda st, msg, busy: events.append((st, msg, busy)),
        on_character=lambda pid: characters.append(pid) or True,
        get_status=lambda: {"ok": True, "state": "idle", "petId": "amber", "agentBusy": False},
        on_quit=lambda: quits.append(True),
    )
    bridge = BridgeServer(cb, port=0, token_file=token_file)
    assert bridge.start() is True

    mod = _load_sidecar_module()
    srv = mod.create_server(
        host="127.0.0.1",
        port=0,
        state_file=state_file,
        bridge_port=bridge.port,
        pets_dir=Path(__file__).resolve().parents[1] / "pets",
    )
    port = srv.server_address[1]
    thread = mod.start_in_thread(srv)
    try:
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {_sidecar_token(srv)}",
        }
        for endpoint, payload in (
            ("/api/character", {"petId": "kitsune"}),
            ("/api/state", {"state": "review", "message": "Ship it"}),
            ("/api/recall", {}),
        ):
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}{endpoint}",
                data=json.dumps(payload).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                assert resp.status == 200
                body = json.loads(resp.read().decode("utf-8"))
                assert body["ok"] is True
                if endpoint == "/api/recall":
                    assert body["recalled"] is True

        assert characters == ["kitsune"]
        assert events == [(PetState.REVIEW, "Ship it", False)]
        assert quits == [True]
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)
        bridge.stop()


def test_sidecar_launch_propagates_deskpet_data_dir_env(tmp_path: Path, monkeypatch):
    mod = _load_sidecar_module()
    custom_dir = tmp_path / "custom_state_dir"
    state_file = custom_dir / "state.json"

    captured_kwargs: list[dict] = []
    monkeypatch.setattr(mod, "probe_bridge", lambda _port: None)
    monkeypatch.setattr(
        mod.subprocess,
        "Popen",
        lambda _cmd, **kwargs: captured_kwargs.append(kwargs) or object(),
    )

    srv = mod.create_server(
        host="127.0.0.1",
        port=0,
        state_file=state_file,
        bridge_port=47890,
        pets_dir=Path(__file__).resolve().parents[1] / "pets",
    )
    port = srv.server_address[1]
    thread = mod.start_in_thread(srv)
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/launch",
            data=b"{}",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {_sidecar_token(srv)}",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=2) as resp:
            assert resp.status == 200
            assert json.loads(resp.read().decode("utf-8"))["launched"] is True

        assert len(captured_kwargs) == 1
        child_env = captured_kwargs[0].get("env")
        assert isinstance(child_env, dict)
        assert child_env.get("DESKPET_DATA_DIR") == str(custom_dir)
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)


def test_sidecar_recall_returns_502_when_bridge_reachable_but_shutdown_rejected(tmp_path: Path):
    from deskpet.bridge import BridgeCallbacks, BridgeServer

    bridge_token_file = tmp_path / "bridge_dir" / "bridge.token"
    sidecar_state_file = tmp_path / "sidecar_dir" / "state.json"
    sidecar_state_file.parent.mkdir(parents=True)
    (sidecar_state_file.parent / "bridge.token").write_text("wrong-token", encoding="utf-8")

    cb = BridgeCallbacks(
        on_event=lambda *_: None,
        on_character=lambda _: False,
        get_status=lambda: {"ok": True, "state": "idle", "petId": "amber", "agentBusy": False},
        on_quit=lambda: None,
    )
    bridge = BridgeServer(cb, port=0, token_file=bridge_token_file)
    assert bridge.start() is True

    mod = _load_sidecar_module()
    srv = mod.create_server(
        host="127.0.0.1",
        port=0,
        state_file=sidecar_state_file,
        bridge_port=bridge.port,
        pets_dir=Path(__file__).resolve().parents[1] / "pets",
    )
    port = srv.server_address[1]
    thread = mod.start_in_thread(srv)
    try:
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {_sidecar_token(srv)}",
        }
        recall_req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/recall",
            data=b"{}",
            headers=headers,
            method="POST",
        )
        try:
            urllib.request.urlopen(recall_req, timeout=2)
            raise AssertionError("expected 502 when bridge is reachable but rejects /shutdown")
        except urllib.error.HTTPError as exc:
            assert exc.code == 502
            body = json.loads(exc.read().decode("utf-8"))
            assert body == {
                "ok": False,
                "recalled": False,
                "stopped": False,
                "error": "Failed to recall desktop pet",
            }

        # Once the bridge is unreachable, /api/recall returns HTTP 200 with recalled: False.
        bridge.stop()
        recall_offline_req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/recall",
            data=b"{}",
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(recall_offline_req, timeout=2) as resp:
            assert resp.status == 200
            assert json.loads(resp.read().decode("utf-8")) == {
                "ok": True,
                "recalled": False,
                "stopped": True,
            }
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)
        bridge.stop()


def test_sidecar_post_returns_503_within_budget_under_held_state_lock(tmp_path: Path, capsys):
    import multiprocessing
    import time

    from deskpet.hooks import STATE_LOCK_FILENAME

    mod = _load_sidecar_module()
    state_file = tmp_path / "secret_dir" / "state.json"
    lock_path = state_file.parent / STATE_LOCK_FILENAME
    srv = mod.create_server(
        host="127.0.0.1",
        port=0,
        state_file=state_file,
        bridge_port=1,
        pets_dir=Path(__file__).resolve().parents[1] / "pets",
    )
    port = srv.server_address[1]
    thread = mod.start_in_thread(srv)

    ctx = multiprocessing.get_context("spawn")
    ready = ctx.Event()
    release = ctx.Event()
    holder = ctx.Process(target=_hold_sidecar_lock_worker, args=(str(lock_path), ready, release))
    holder.start()
    try:
        assert ready.wait(timeout=5.0)
        auth_headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {_sidecar_token(srv)}",
        }
        for endpoint, payload in (
            ("/api/character", {"petId": "kitsune"}),
            ("/api/state", {"state": "coding", "message": "Working..."}),
        ):
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}{endpoint}",
                data=json.dumps(payload).encode("utf-8"),
                headers=auth_headers,
                method="POST",
            )
            start = time.monotonic()
            try:
                urllib.request.urlopen(req, timeout=2)
                raise AssertionError(f"expected 503 on {endpoint}")
            except urllib.error.HTTPError as exc:
                elapsed = time.monotonic() - start
                assert exc.code == 503
                assert elapsed < 1.5
                body = exc.read().decode("utf-8")
                assert "secret_dir" not in body
                parsed = json.loads(body)
                assert "busy" in parsed["error"].lower()
                assert "retry" in parsed["error"].lower()

        stderr = capsys.readouterr().err
        assert "state lock busy" in stderr
    finally:
        release.set()
        holder.join(timeout=5.0)
        assert holder.exitcode == 0
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)


def test_sidecar_launch_window_tracks_desktop_launching_and_clears_on_bridge(
    tmp_path: Path, monkeypatch
):
    mod = _load_sidecar_module()
    pets_dir = tmp_path / "pets"
    amber = pets_dir / "amber"
    amber.mkdir(parents=True)
    (amber / "pet.json").write_text(
        json.dumps(
            {
                "id": "amber",
                "displayName": "Amber",
                "description": "test",
                "spriteVersionNumber": 2,
                "spritesheetPath": "spritesheet.webp",
            }
        ),
        encoding="utf-8",
    )
    Image.new("RGBA", (1536, 2288), (0, 0, 0, 0)).save(amber / "spritesheet.webp", format="WEBP")

    clock = {"now": 100.0}
    bridge_health: dict[str, dict | None] = {"value": None}
    spawned: list[list[str]] = []

    monkeypatch.setattr(mod.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(mod, "probe_bridge", lambda _port: bridge_health["value"])
    monkeypatch.setattr(mod.subprocess, "Popen", lambda cmd, **_kw: spawned.append(cmd) or object())

    srv = mod.create_server(
        host="127.0.0.1",
        port=0,
        state_file=tmp_path / "state.json",
        bridge_port=47890,
        pets_dir=pets_dir,
    )
    port = srv.server_address[1]
    thread = mod.start_in_thread(srv)
    try:
        auth_headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {_sidecar_token(srv)}",
        }

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=2) as resp:
            status0 = json.loads(resp.read().decode("utf-8"))
        assert status0["desktopRunning"] is False
        assert status0["desktopLaunching"] is False

        req1 = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/launch",
            data=b"{}",
            headers=auth_headers,
            method="POST",
        )
        with urllib.request.urlopen(req1, timeout=2) as resp:
            assert json.loads(resp.read().decode("utf-8"))["launched"] is True
        assert len(spawned) == 1

        # Past the old 3.0s cooldown, still within the bounded startup window (12-15s).
        clock["now"] = 108.0
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=2) as resp:
            status1 = json.loads(resp.read().decode("utf-8"))
        assert status1["desktopRunning"] is False
        assert status1["desktopLaunching"] is True

        req2 = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/launch",
            data=b"{}",
            headers=auth_headers,
            method="POST",
        )
        with urllib.request.urlopen(req2, timeout=2) as resp:
            assert json.loads(resp.read().decode("utf-8")) == {"ok": True, "launching": True}
        assert len(spawned) == 1

        # Once the desktop bridge responds, desktopLaunching clears immediately.
        bridge_health["value"] = {"ok": True, "petId": "amber", "state": "idle", "agentBusy": False}
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=2) as resp:
            status2 = json.loads(resp.read().decode("utf-8"))
        assert status2["desktopRunning"] is True
        assert status2["desktopLaunching"] is False

        # If the bridge later closes before the original deadline, desktopLaunching stays False.
        bridge_health["value"] = None
        clock["now"] = 110.0
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=2) as resp:
            status3 = json.loads(resp.read().decode("utf-8"))
        assert status3["desktopRunning"] is False
        assert status3["desktopLaunching"] is False

        # Launch again, then expire the window without the bridge ever coming up.
        req3 = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/launch",
            data=b"{}",
            headers=auth_headers,
            method="POST",
        )
        with urllib.request.urlopen(req3, timeout=2) as resp:
            assert json.loads(resp.read().decode("utf-8"))["launched"] is True
        assert len(spawned) == 2

        clock["now"] = 110.0 + mod.LAUNCH_WINDOW_S + 0.1
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=2) as resp:
            status4 = json.loads(resp.read().decode("utf-8"))
        assert status4["desktopRunning"] is False
        assert status4["desktopLaunching"] is False
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)


def test_sidecar_recall_waits_for_bridge_shutdown_and_reports_stopped(tmp_path: Path, monkeypatch):
    mod = _load_sidecar_module()
    monkeypatch.setattr(mod, "RECALL_WAIT_TIMEOUT_S", 0.25)
    monkeypatch.setattr(mod, "RECALL_POLL_INTERVAL_S", 0.02)

    probe_calls = {"count": 0}
    probes_until_stop = {"remaining": 3}

    def fake_probe(_port: int):
        probe_calls["count"] += 1
        if probes_until_stop["remaining"] > 0:
            probes_until_stop["remaining"] -= 1
            return {"ok": True, "petId": "amber", "state": "idle", "agentBusy": False}
        return None

    monkeypatch.setattr(mod, "probe_bridge", fake_probe)
    monkeypatch.setattr(mod, "post_bridge", lambda _port, _path, _payload, **_kw: True)

    srv = mod.create_server(
        host="127.0.0.1",
        port=0,
        state_file=tmp_path / "state.json",
        bridge_port=47890,
        pets_dir=Path(__file__).resolve().parents[1] / "pets",
    )
    port = srv.server_address[1]
    thread = mod.start_in_thread(srv)
    try:
        auth_headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {_sidecar_token(srv)}",
        }
        req1 = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/recall",
            data=b"{}",
            headers=auth_headers,
            method="POST",
        )
        with urllib.request.urlopen(req1, timeout=2) as resp:
            payload1 = json.loads(resp.read().decode("utf-8"))
        assert payload1 == {"ok": True, "recalled": True, "stopped": True}
        assert probe_calls["count"] == 4

        # Subsequent status poll immediately sees desktopRunning: False.
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=2) as resp:
            status_after = json.loads(resp.read().decode("utf-8"))
        assert status_after["desktopRunning"] is False

        # When the bridge never stops before the bounded deadline, stopped is False.
        monkeypatch.setattr(
            mod,
            "probe_bridge",
            lambda _port: {"ok": True, "petId": "amber", "state": "idle", "agentBusy": False},
        )
        req2 = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/recall",
            data=b"{}",
            headers=auth_headers,
            method="POST",
        )
        with urllib.request.urlopen(req2, timeout=2) as resp:
            payload2 = json.loads(resp.read().decode("utf-8"))
        assert payload2 == {"ok": True, "recalled": True, "stopped": False}
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)


def test_sidecar_index_contains_transitional_launch_recall_controls(tmp_path: Path):
    mod = _load_sidecar_module()
    srv = mod.create_server(
        host="127.0.0.1",
        port=0,
        state_file=tmp_path / "state.json",
        bridge_port=1,
        pets_dir=Path(__file__).resolve().parents[1] / "pets",
    )
    port = srv.server_address[1]
    thread = mod.start_in_thread(srv)
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=2) as resp:
            html = resp.read().decode("utf-8")
        for marker in (
            "desktopLaunching",
            "Launching...",
            "Recalling...",
            "function syncDesktopControls()",
            "async function triggerDesktopTransition(",
            "button.primary:disabled",
        ):
            assert marker in html
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)


def test_sidecar_sprite_and_variant_http_caching_and_revalidation(tmp_path: Path):
    import os

    import pytest

    mod = _load_sidecar_module()
    pets_dir = tmp_path / "pets"
    amber = pets_dir / "amber"
    (amber / "variants").mkdir(parents=True)
    sprite_path = amber / "spritesheet.webp"
    variant_path = amber / "variants" / "coding_v2.webp"
    Image.new("RGBA", (1536, 2288), (0, 0, 0, 0)).save(sprite_path, format="WEBP")
    Image.new("RGBA", (1152, 208), (10, 20, 30, 255)).save(variant_path, format="WEBP")
    (amber / "pet.json").write_text(
        json.dumps(
            {
                "id": "amber",
                "displayName": "Amber",
                "description": "test",
                "spriteVersionNumber": 2,
                "spritesheetPath": "spritesheet.webp",
                "variants": {
                    "coding": [
                        {
                            "id": "v2",
                            "path": "variants/coding_v2.webp",
                            "frames": 6,
                            "triggers": ["PreToolUse:run_command"],
                        }
                    ]
                },
            }
        ),
        encoding="utf-8",
    )

    srv = mod.create_server(
        host="127.0.0.1",
        port=0,
        state_file=tmp_path / "state.json",
        bridge_port=1,
        pets_dir=pets_dir,
    )
    port = srv.server_address[1]
    thread = mod.start_in_thread(srv)
    try:
        for route, file_path, updated_img in (
            ("/api/sprite/amber", sprite_path, Image.new("RGBA", (1536, 2288), (5, 10, 15, 255))),
            (
                "/api/variant/amber/coding/v2",
                variant_path,
                Image.new("RGBA", (1152, 208), (40, 50, 60, 255)),
            ),
        ):
            url = f"http://127.0.0.1:{port}{route}"
            with urllib.request.urlopen(url, timeout=2) as resp:
                assert resp.status == 200
                assert resp.headers["Content-Type"] == "image/webp"
                assert resp.headers["Cache-Control"] == "private, max-age=300"
                etag = resp.headers["ETag"]
                assert etag and etag.startswith('W/"') and etag.endswith('"')
                body = resp.read()
                assert len(body) > 0

            # Matching weak ETag, strong tag form, and multi-tag list all yield 304.
            for inm in (etag, etag.removeprefix("W/"), f'W/"other", {etag}'):
                req = urllib.request.Request(url, headers={"If-None-Match": inm})
                with pytest.raises(urllib.error.HTTPError) as exc_info:
                    urllib.request.urlopen(req, timeout=2)
                assert exc_info.value.code == 304
                assert exc_info.value.headers["Cache-Control"] == "private, max-age=300"
                assert exc_info.value.headers["ETag"] == etag
                assert exc_info.value.read() == b""

            # Non-matching If-None-Match returns 200 with full body.
            req = urllib.request.Request(url, headers={"If-None-Match": 'W/"stale-etag"'})
            with urllib.request.urlopen(req, timeout=2) as resp:
                assert resp.status == 200
                assert resp.headers["ETag"] == etag
                assert resp.read() == body

            # Updating the file changes the ETag and invalidates the old If-None-Match.
            updated_img.save(file_path, format="WEBP")
            st = file_path.stat()
            os.utime(file_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
            req = urllib.request.Request(url, headers={"If-None-Match": etag})
            with urllib.request.urlopen(req, timeout=2) as resp:
                assert resp.status == 200
                assert resp.headers["Cache-Control"] == "private, max-age=300"
                new_etag = resp.headers["ETag"]
                assert new_etag != etag
                assert len(resp.read()) > 0

        # JSON and HTML routes must retain Cache-Control: no-store and omit ETag.
        for path in ("/", "/api/config", "/api/status"):
            with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=2) as resp:
                assert resp.status == 200
                assert resp.headers["Cache-Control"] == "no-store"
                assert "ETag" not in resp.headers
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)


def test_sidecar_variant_cache_lru_and_companion_switch(tmp_path: Path):
    import re
    import shutil
    import subprocess

    index_path = (
        Path(__file__).resolve().parents[1] / "plugin" / "sidecars" / "deskpet" / "index.html"
    )
    html = index_path.read_text(encoding="utf-8")
    script_match = re.search(r"<script>(.*)</script>", html, re.DOTALL)
    assert script_match is not None
    script = script_match.group(1)

    assert "const MAX_VARIANT_CACHE = 4;" in script
    assert "function clearVariantCache()" in script
    assert "clearVariantCache();" in script

    node = shutil.which("node")
    if not node:
        return

    syntax_file = tmp_path / "sidecar_syntax.js"
    syntax_file.write_text(script, encoding="utf-8")
    syntax_proc = subprocess.run(  # noqa: S603 - fixed node syntax check on temp file
        [node, "--check", str(syntax_file)],
        capture_output=True,
        text=True,
    )
    assert syntax_proc.returncode == 0, f"Sidecar JS syntax error: {syntax_proc.stderr}"

    # Extract clearVariantCache, setSprite, and selectVariantForState to verify LRU & cleanup logic.
    fn_clear = re.search(r"function clearVariantCache\(\)\s*\{.*?\n\}", script, re.DOTALL)
    fn_set_sprite = re.search(r"function setSprite\(petId\)\s*\{.*?\n\}", script, re.DOTALL)
    fn_select = re.search(
        r"function selectVariantForState\(petId, stateKey, trigger\)\s*\{.*?\n\}",
        script,
        re.DOTALL,
    )
    assert fn_clear and fn_set_sprite and fn_select

    harness = f"""
const assert = require('assert');
class FakeImage {{
  constructor() {{
    this.src = '';
    this.onerror = null;
  }}
}}
global.Image = FakeImage;
const MAX_VARIANT_CACHE = 4;
const variantCache = new Map();
const variantCursor = new Map();
let activeVariant = null;
let loadedPetId = '';
let loaded = false;
let prevCell = null;
const sheet = new FakeImage();
function applyStageUI() {{}}
const petsById = new Map([
  ['amber', {{
    id: 'amber',
    variants: {{
      coding: [
        {{id: 'v1', frames: 6, triggers: ['t1']}},
        {{id: 'v2', frames: 6, triggers: ['t2']}},
        {{id: 'v3', frames: 6, triggers: ['t3']}},
        {{id: 'v4', frames: 6, triggers: ['t4']}},
        {{id: 'v5', frames: 6, triggers: ['t5']}},
      ],
    }},
  }}],
  ['kitsune', {{id: 'kitsune', variants: {{}}}}],
]);

{fn_clear.group(0)}
{fn_set_sprite.group(0)}
{fn_select.group(0)}

setSprite('amber');
const r1 = selectVariantForState('amber', 'coding', 't1');
const r2 = selectVariantForState('amber', 'coding', 't2');
const r3 = selectVariantForState('amber', 'coding', 't3');
const r4 = selectVariantForState('amber', 'coding', 't4');
assert.strictEqual(variantCache.size, 4);

// Keep r1 active even though it is the oldest entry; adding r5 must evict r2 instead of r1.
activeVariant = r1;
const r5 = selectVariantForState('amber', 'coding', 't5');
assert.strictEqual(variantCache.size, 4);
assert.strictEqual(variantCache.has('amber/coding/v1'), true);
assert.strictEqual(variantCache.has('amber/coding/v2'), false);
assert.strictEqual(r2.img.src, '');
assert.strictEqual(r2.img.onerror, null);

// Accessing r3 refreshes its recency so r4 becomes the oldest non-active entry.
activeVariant = null;
selectVariantForState('amber', 'coding', 't3');
const r2Again = selectVariantForState('amber', 'coding', 't2');
assert.strictEqual(variantCache.size, 4);
assert.strictEqual(variantCache.has('amber/coding/v1'), false);
assert.strictEqual(r1.img.src, '');
assert.strictEqual(variantCache.has('amber/coding/v3'), true);

// onerror removes failed entry and clears activeVariant if it matches.
activeVariant = r2Again;
r2Again.img.onerror();
assert.strictEqual(variantCache.has('amber/coding/v2'), false);
assert.strictEqual(activeVariant, null);

// Switching companions clears all cached variant bitmaps and resets activeVariant.
activeVariant = r5;
const cachedBeforeSwitch = Array.from(variantCache.values());
assert.ok(cachedBeforeSwitch.length > 0);
setSprite('kitsune');
assert.strictEqual(variantCache.size, 0);
assert.strictEqual(activeVariant, null);
for (const img of cachedBeforeSwitch) {{
  assert.strictEqual(img.src, '');
  assert.strictEqual(img.onerror, null);
}}
"""
    harness_file = tmp_path / "variant_cache_test.js"
    harness_file.write_text(harness, encoding="utf-8")
    proc = subprocess.run(  # noqa: S603 - fixed node test harness on temp file
        [node, str(harness_file)],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, f"Variant cache JS test failed:\n{proc.stderr}"


def test_sidecar_pack_discovery_cache_hits_and_invalidates_on_disk_changes(
    tmp_path: Path, monkeypatch
):
    import os

    mod = _load_sidecar_module()
    pets_dir = tmp_path / "pets"
    amber = pets_dir / "amber"
    amber.mkdir(parents=True)
    manifest_path = amber / "pet.json"
    manifest_path.write_text(
        json.dumps(
            {
                "id": "amber",
                "displayName": "Amber",
                "description": "v1",
                "spriteVersionNumber": 2,
                "spritesheetPath": "spritesheet.webp",
            }
        ),
        encoding="utf-8",
    )
    Image.new("RGBA", (1536, 2288), (0, 0, 0, 0)).save(amber / "spritesheet.webp", format="WEBP")

    calls = {"count": 0}
    real_discover = mod.discover_pets_with_errors

    def counting_discover(path: Path):
        calls["count"] += 1
        return real_discover(path)

    monkeypatch.setattr(mod, "discover_pets_with_errors", counting_discover)
    monkeypatch.setattr(mod, "probe_bridge", lambda _port: None)

    srv = mod.create_server(
        host="127.0.0.1",
        port=0,
        state_file=tmp_path / "state.json",
        bridge_port=1,
        pets_dir=pets_dir,
    )
    port = srv.server_address[1]
    thread = mod.start_in_thread(srv)
    try:
        for _ in range(3):
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=2) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                assert data["pets"][0]["displayName"] == "Amber"
        assert calls["count"] == 1

        manifest_path.write_text(
            json.dumps(
                {
                    "id": "amber",
                    "displayName": "Amber Updated",
                    "description": "v2",
                    "spriteVersionNumber": 2,
                    "spritesheetPath": "spritesheet.webp",
                }
            ),
            encoding="utf-8",
        )
        st = manifest_path.stat()
        os.utime(manifest_path, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=2) as resp:
            data2 = json.loads(resp.read().decode("utf-8"))
            assert data2["pets"][0]["displayName"] == "Amber Updated"
        assert calls["count"] == 2
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)


def test_sidecar_bridge_probe_ttl_and_mutation_invalidation(tmp_path: Path, monkeypatch):
    mod = _load_sidecar_module()
    clock = {"now": 500.0}
    probe_calls = {"count": 0}
    health_val: dict[str, dict | None] = {"value": None}

    def counting_probe(_port: int):
        probe_calls["count"] += 1
        return health_val["value"]

    monkeypatch.setattr(mod.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(mod, "probe_bridge", counting_probe)
    monkeypatch.setattr(mod, "post_bridge", lambda *_a, **_kw: True)

    srv = mod.create_server(
        host="127.0.0.1",
        port=0,
        state_file=tmp_path / "state.json",
        bridge_port=47890,
        pets_dir=Path(__file__).resolve().parents[1] / "pets",
    )
    port = srv.server_address[1]
    thread = mod.start_in_thread(srv)
    try:
        for _ in range(3):
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=2) as resp:
                assert json.loads(resp.read().decode("utf-8"))["desktopRunning"] is False
        assert probe_calls["count"] == 1

        # Advancing past TTL triggers a fresh probe.
        clock["now"] += mod.DEFAULT_BRIDGE_PROBE_TTL_S + 0.1
        health_val["value"] = {"ok": True, "service": "deskpet", "petId": "amber", "state": "idle"}
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=2) as resp:
            assert json.loads(resp.read().decode("utf-8"))["desktopRunning"] is True
        assert probe_calls["count"] == 2

        # Mutation invalidates cached probe immediately without waiting for TTL.
        auth_headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {_sidecar_token(srv)}",
        }
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/state",
            data=json.dumps({"state": "coding", "message": "Hi"}).encode("utf-8"),
            headers=auth_headers,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=2) as resp:
            assert resp.status == 200
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=2) as resp:
            assert resp.status == 200
        assert probe_calls["count"] == 3
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)


def test_sidecar_index_uses_visibility_aware_adaptive_polling(tmp_path: Path):
    mod = _load_sidecar_module()
    srv = mod.create_server(
        host="127.0.0.1",
        port=0,
        state_file=tmp_path / "state.json",
        bridge_port=1,
        pets_dir=Path(__file__).resolve().parents[1] / "pets",
    )
    port = srv.server_address[1]
    thread = mod.start_in_thread(srv)
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=2) as resp:
            html = resp.read().decode("utf-8")
        assert "setInterval(() => pollStatus(false)" not in html
        assert "function computePollDelayMs(ok)" in html
        assert "function stopStatusPolling()" in html
        assert "POLL_UNCHANGED_MS" in html
        assert "POLL_DESKTOP_MS" in html
        assert "document.hidden" in html
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)


def test_sidecar_status_merges_live_bridge_health_and_default_snapshot(tmp_path: Path, monkeypatch):
    mod = _load_sidecar_module()
    monkeypatch.setattr(
        mod,
        "probe_bridge",
        lambda _port: {"petId": "kitsune", "state": "coding", "agentBusy": True},
    )
    srv = mod.create_server(
        host="127.0.0.1",
        port=0,
        state_file=tmp_path / "missing_state.json",
        bridge_port=47890,
        pets_dir=Path(__file__).resolve().parents[1] / "pets",
    )
    port = srv.server_address[1]
    thread = mod.start_in_thread(srv)
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=2) as resp:
            assert resp.status == 200
            payload = json.loads(resp.read().decode("utf-8"))
        assert payload["desktopRunning"] is True
        assert payload["snapshot"]["petId"] == "kitsune"
        assert payload["snapshot"]["state"] == "coding"
        assert payload["snapshot"]["agentBusy"] is True
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)


def test_sidecar_sprite_and_variant_read_and_error_paths(tmp_path: Path, monkeypatch, capsys):
    import errno

    import pytest

    mod = _load_sidecar_module()
    pets_dir = tmp_path / "pets"
    amber = pets_dir / "amber"
    (amber / "variants").mkdir(parents=True)
    sprite_path = amber / "spritesheet.webp"
    Image.new("RGBA", (1536, 2288), (1, 2, 3, 255)).save(sprite_path, format="WEBP")
    Image.new("RGBA", (1152, 208), (4, 5, 6, 255)).save(
        amber / "variants" / "coding_v2.webp", format="WEBP"
    )
    (amber / "pet.json").write_text(
        json.dumps(
            {
                "id": "amber",
                "displayName": "Amber",
                "description": "test",
                "spriteVersionNumber": 2,
                "spritesheetPath": "spritesheet.webp",
                "variants": {
                    "coding": [{"id": "v2", "path": "variants/coding_v2.webp", "frames": 6}]
                },
            }
        ),
        encoding="utf-8",
    )

    # Unexpected OSError in _read_bounded_regular_file is re-raised directly
    monkeypatch.setattr(
        mod,
        "read_regular_file_bytes",
        lambda _p, max_bytes: (_ for _ in ()).throw(OSError(errno.EIO, "io failure")),
    )
    with pytest.raises(OSError) as io_exc:
        mod._read_bounded_regular_file(sprite_path, max_bytes=1024)
    assert io_exc.value.errno == errno.EIO
    monkeypatch.undo()

    srv = mod.create_server(
        host="127.0.0.1",
        port=0,
        state_file=tmp_path / "state.json",
        bridge_port=1,
        pets_dir=pets_dir,
    )
    port = srv.server_address[1]
    thread = mod.start_in_thread(srv)
    try:
        # Happy path for /api/sprite/<pet_id>
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/sprite/amber", timeout=2) as resp:
            assert resp.status == 200
            assert resp.headers["Content-Type"] == "image/webp"
            assert resp.read() == sprite_path.read_bytes()

        # Unknown GET route, malformed variant path, unknown variant pack
        for bad_url in (
            f"http://127.0.0.1:{port}/api/unknown",
            f"http://127.0.0.1:{port}/api/variant/amber/coding",
            f"http://127.0.0.1:{port}/api/variant/amber//v2",
            f"http://127.0.0.1:{port}/api/variant/missing-pet/coding/v2",
        ):
            with pytest.raises(urllib.error.HTTPError) as exc_info:
                urllib.request.urlopen(bad_url, timeout=2)
            assert exc_info.value.code == 404

        # Variant file flagged as symlink/junction
        variant_file = (amber / "variants" / "coding_v2.webp").resolve()
        monkeypatch.setattr(
            mod,
            "is_symlink_or_junction",
            lambda p: p.resolve() == variant_file,
        )
        with pytest.raises(urllib.error.HTTPError) as sym_exc:
            urllib.request.urlopen(
                f"http://127.0.0.1:{port}/api/variant/amber/coding/v2", timeout=2
            )
        assert sym_exc.value.code == 404
        monkeypatch.undo()

        # Error mapping for both /api/sprite and /api/variant: 413, 404, 500
        for error_obj, expected_code in (
            (mod._AssetTooLargeError("too large"), 413),
            (ValueError("not regular"), 404),
            (OSError(errno.EIO, "disk read failed"), 500),
        ):
            monkeypatch.setattr(
                mod,
                "_read_bounded_regular_file_with_stat",
                lambda _p, _max, err=error_obj: (_ for _ in ()).throw(err),
            )
            for url in (
                f"http://127.0.0.1:{port}/api/sprite/amber",
                f"http://127.0.0.1:{port}/api/variant/amber/coding/v2",
            ):
                with pytest.raises(urllib.error.HTTPError) as exc_info:
                    urllib.request.urlopen(url, timeout=2)
                assert exc_info.value.code == expected_code
        stderr = capsys.readouterr().err
        assert "failed to read sprite" in stderr
        assert "failed to read variant" in stderr
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)


def test_sidecar_character_state_and_unknown_post_validation_errors(
    tmp_path: Path, monkeypatch, capsys
):
    import pytest

    mod = _load_sidecar_module()
    srv = mod.create_server(
        host="127.0.0.1",
        port=0,
        state_file=tmp_path / "state.json",
        bridge_port=1,
        pets_dir=Path(__file__).resolve().parents[1] / "pets",
    )
    port = srv.server_address[1]
    thread = mod.start_in_thread(srv)
    try:
        auth_headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {_sidecar_token(srv)}",
        }
        # Missing/blank petId -> 400
        for body in ({}, {"petId": "   "}, {"petId": 123}):
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/character",
                data=json.dumps(body).encode("utf-8"),
                headers=auth_headers,
                method="POST",
            )
            with pytest.raises(urllib.error.HTTPError) as exc_info:
                urllib.request.urlopen(req, timeout=2)
            assert exc_info.value.code == 400

        # Invalid state -> 400
        bad_state = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/state",
            data=json.dumps({"state": "not-a-valid-state"}).encode("utf-8"),
            headers=auth_headers,
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as state_exc:
            urllib.request.urlopen(bad_state, timeout=2)
        assert state_exc.value.code == 400

        # Unknown POST endpoint -> 404
        unknown_post = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/unknown",
            data=b"{}",
            headers=auth_headers,
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as post_exc:
            urllib.request.urlopen(unknown_post, timeout=2)
        assert post_exc.value.code == 404

        # Persistence OSError on /api/character -> 500 + stderr log
        monkeypatch.setattr(
            mod,
            "update_state_snapshot",
            lambda *_a, **_kw: (_ for _ in ()).throw(OSError("disk full")),
        )
        char_req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/character",
            data=json.dumps({"petId": "amber"}).encode("utf-8"),
            headers=auth_headers,
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as persist_exc:
            urllib.request.urlopen(char_req, timeout=2)
        assert persist_exc.value.code == 500
        assert "failed to persist state" in capsys.readouterr().err
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)


def test_sidecar_launch_already_running_empty_packs_and_oserror(
    tmp_path: Path, monkeypatch, capsys
):
    import pytest

    mod = _load_sidecar_module()
    pets_dir = tmp_path / "pets"
    amber = pets_dir / "amber"
    amber.mkdir(parents=True)
    (amber / "pet.json").write_text(
        json.dumps(
            {
                "id": "amber",
                "displayName": "Amber",
                "description": "test",
                "spriteVersionNumber": 2,
                "spritesheetPath": "spritesheet.webp",
            }
        ),
        encoding="utf-8",
    )
    Image.new("RGBA", (1536, 2288), (0, 0, 0, 0)).save(amber / "spritesheet.webp", format="WEBP")

    srv = mod.create_server(
        host="127.0.0.1",
        port=0,
        state_file=tmp_path / "state.json",
        bridge_port=47890,
        pets_dir=pets_dir,
    )
    port = srv.server_address[1]
    thread = mod.start_in_thread(srv)
    try:
        auth_headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {_sidecar_token(srv)}",
        }

        def post_launch():
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/launch",
                data=b"{}",
                headers=auth_headers,
                method="POST",
            )
            return urllib.request.urlopen(req, timeout=2)

        # 1. alreadyRunning inside launch lock
        monkeypatch.setattr(mod, "probe_bridge", lambda _p: {"ok": True})
        with post_launch() as resp:
            assert json.loads(resp.read().decode("utf-8")) == {"ok": True, "alreadyRunning": True}

        # 2. subprocess.Popen OSError -> 500 + stderr log
        monkeypatch.setattr(mod, "probe_bridge", lambda _p: None)
        monkeypatch.setattr(
            mod.subprocess,
            "Popen",
            lambda *_a, **_kw: (_ for _ in ()).throw(OSError("spawn failed")),
        )
        with pytest.raises(urllib.error.HTTPError) as spawn_exc:
            post_launch()
        assert spawn_exc.value.code == 500
        assert json.loads(spawn_exc.value.read().decode("utf-8")) == {
            "error": "Failed to launch deskpet"
        }
        assert "failed to launch deskpet" in capsys.readouterr().err

        # 4. Empty valid pets directory -> 500
        empty_pets = tmp_path / "empty_pets"
        empty_pets.mkdir()
        srv.RequestHandlerClass.ctx.pets_dir = empty_pets
        with pytest.raises(urllib.error.HTTPError) as empty_exc:
            post_launch()
        assert empty_exc.value.code == 500
        assert json.loads(empty_exc.value.read().decode("utf-8")) == {
            "error": "No valid pet packs available"
        }
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)


def test_sidecar_resolve_port_default_and_boot_index_invalid_theme(tmp_path: Path, monkeypatch):
    from types import SimpleNamespace

    mod = _load_sidecar_module()
    monkeypatch.setenv("ANTIGRAVITY_SIDECAR_WEB_PORT", "not-a-number")
    monkeypatch.setenv("PORT", "99999")
    assert mod._resolve_sidecar_port(None) == mod.DEFAULT_SIDECAR_PORT

    monkeypatch.setattr(
        mod,
        "load_ide_theme",
        lambda _path: SimpleNamespace(
            to_dict=lambda: {"background": "bad", "foreground": "#ffffff", "accent": "#000000"}
        ),
    )
    srv = mod.create_server(
        host="127.0.0.1",
        port=0,
        state_file=tmp_path / "state.json",
        bridge_port=1,
        pets_dir=Path(__file__).resolve().parents[1] / "pets",
    )
    port = srv.server_address[1]
    thread = mod.start_in_thread(srv)
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=2) as resp:
            assert resp.status == 200
            html = resp.read().decode("utf-8")
        assert "/*__BOOT_CSS__*/" in html
        assert "/*__BOOT_TOKEN__*/" not in html
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)


def test_sidecar_launch_probes_bridge_once_per_launch(tmp_path: Path, monkeypatch):
    mod = _load_sidecar_module()
    srv = mod.create_server(
        host="127.0.0.1",
        port=0,
        state_file=tmp_path / "state.json",
        bridge_port=47891,
        pets_dir=Path(__file__).resolve().parents[1] / "pets",
    )
    port = srv.server_address[1]
    thread = mod.start_in_thread(srv)
    probe_calls: list[int] = []
    popen_calls: list[list[str]] = []
    try:
        monkeypatch.setattr(mod, "probe_bridge", lambda p: probe_calls.append(p) or None)
        monkeypatch.setattr(mod.subprocess, "Popen", lambda cmd, **_kw: popen_calls.append(cmd))

        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/launch",
            data=b"{}",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {_sidecar_token(srv)}",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=2) as resp:
            assert resp.status == 200
            assert json.loads(resp.read().decode("utf-8")) == {"ok": True, "launched": True}

        assert len(probe_calls) == 1
        assert len(popen_calls) == 1
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)


def test_sidecar_thumb_bundled_pets_dimensions_headers_etag_and_transfer_budget(tmp_path: Path):
    import io

    mod = _load_sidecar_module()
    pets_dir = Path(__file__).resolve().parents[1] / "pets"
    srv = mod.create_server(
        host="127.0.0.1",
        port=0,
        state_file=tmp_path / "state.json",
        bridge_port=1,
        pets_dir=pets_dir,
    )
    port = srv.server_address[1]
    thread = mod.start_in_thread(srv)
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=2) as sresp:
            pet_ids = [p["id"] for p in json.loads(sresp.read().decode("utf-8"))["pets"]]
        assert len(pet_ids) >= 5

        total_bytes = 0
        for pet_id in pet_ids:
            url = f"http://127.0.0.1:{port}/api/thumb/{pet_id}"
            with urllib.request.urlopen(url, timeout=2) as resp:
                assert resp.status == 200
                assert resp.headers["Content-Type"] == "image/webp"
                assert resp.headers["Cache-Control"] == "private, max-age=300"
                etag = resp.headers["ETag"]
                assert etag and etag.startswith('W/"')
                payload = resp.read()
                total_bytes += len(payload)

            with Image.open(io.BytesIO(payload), formats=["WEBP"]) as thumb:
                assert thumb.size == (88, 88)

            cond_req = urllib.request.Request(url, headers={"If-None-Match": etag})
            try:
                urllib.request.urlopen(cond_req, timeout=2)
                raise AssertionError("expected 304")
            except urllib.error.HTTPError as exc:
                assert exc.code == 304
                assert exc.headers["ETag"] == etag
                assert exc.headers["Cache-Control"] == "private, max-age=300"

        assert total_bytes < 30 * 1024
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)


def test_sidecar_thumb_lru_cache_hit_invalidation_and_eviction(tmp_path: Path, monkeypatch):
    import io
    import os

    mod = _load_sidecar_module()
    pets_dir = tmp_path / "pets"
    amber = pets_dir / "amber"
    amber.mkdir(parents=True)
    (amber / "pet.json").write_text(
        json.dumps(
            {
                "id": "amber",
                "displayName": "Amber",
                "description": "test",
                "spriteVersionNumber": 2,
                "spritesheetPath": "spritesheet.webp",
            }
        ),
        encoding="utf-8",
    )
    sprite_path = amber / "spritesheet.webp"
    Image.new("RGBA", (1536, 2288), (220, 40, 40, 255)).save(sprite_path, format="WEBP")

    read_calls = 0
    gen_calls = 0
    real_read = mod._read_bounded_regular_file_with_stat
    real_gen = mod._generate_thumbnail_webp

    def counted_read(path: Path, max_bytes: int = mod.MAX_SPRITE_BYTES):
        nonlocal read_calls
        read_calls += 1
        return real_read(path, max_bytes)

    def counted_gen(sprite_bytes: bytes) -> bytes:
        nonlocal gen_calls
        gen_calls += 1
        return real_gen(sprite_bytes)

    monkeypatch.setattr(mod, "_read_bounded_regular_file_with_stat", counted_read)
    monkeypatch.setattr(mod, "_generate_thumbnail_webp", counted_gen)

    srv = mod.create_server(
        host="127.0.0.1",
        port=0,
        state_file=tmp_path / "state.json",
        bridge_port=1,
        pets_dir=pets_dir,
    )
    port = srv.server_address[1]
    thread = mod.start_in_thread(srv)
    try:
        url = f"http://127.0.0.1:{port}/api/thumb/amber"
        with urllib.request.urlopen(url, timeout=2) as r1:
            body1 = r1.read()
            etag1 = r1.headers["ETag"]
        assert read_calls == 1
        assert gen_calls == 1

        # Second request must hit LRU cache without re-reading or re-decoding the atlas
        with urllib.request.urlopen(url, timeout=2) as r2:
            body2 = r2.read()
            etag2 = r2.headers["ETag"]
        assert body2 == body1
        assert etag2 == etag1
        assert read_calls == 1
        assert gen_calls == 1

        # Modifying spritesheet on disk invalidates cache automatically
        Image.new("RGBA", (1536, 2288), (30, 80, 230, 255)).save(sprite_path, format="WEBP")
        st = sprite_path.stat()
        os.utime(sprite_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))

        with urllib.request.urlopen(url, timeout=2) as r3:
            body3 = r3.read()
            etag3 = r3.headers["ETag"]
        assert etag3 != etag1
        assert read_calls == 2
        assert gen_calls == 2
        with Image.open(io.BytesIO(body3), formats=["WEBP"]) as img3:
            assert img3.size == (88, 88)
            r_px, _g_px, b_px, _a_px = img3.convert("RGBA").getpixel((44, 44))
            assert b_px > r_px

        # Verify LRU eviction cap on _SidecarContext
        ctx = srv.RequestHandlerClass.ctx
        ctx.max_thumb_cache_entries = 2
        ctx._thumb_cache.clear()
        ctx.put_cached_thumb(("p1", 1, 10), b"one")
        ctx.put_cached_thumb(("p2", 2, 20), b"two")
        assert ctx.get_cached_thumb(("p1", 1, 10)) == b"one"  # p1 is now MRU
        ctx.put_cached_thumb(("p3", 3, 30), b"three")
        assert ctx.get_cached_thumb(("p2", 2, 20)) is None  # p2 evicted
        assert ctx.get_cached_thumb(("p1", 1, 10)) == b"one"
        assert ctx.get_cached_thumb(("p3", 3, 30)) == b"three"
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)


def test_sidecar_thumb_serves_pregenerated_thumb_and_rejects_unsafe_thumb(
    tmp_path: Path, monkeypatch
):
    import io

    import pytest

    from deskpet.models import MAX_SPRITE_BYTES

    mod = _load_sidecar_module()
    pets_dir = tmp_path / "pets"
    amber = pets_dir / "amber"
    amber.mkdir(parents=True)
    (amber / "pet.json").write_text(
        json.dumps(
            {
                "id": "amber",
                "displayName": "Amber",
                "description": "test",
                "spriteVersionNumber": 2,
                "spritesheetPath": "spritesheet.webp",
            }
        ),
        encoding="utf-8",
    )
    Image.new("RGBA", (1536, 2288), (0, 0, 0, 0)).save(amber / "spritesheet.webp", format="WEBP")
    thumb_path = amber / "thumb.webp"
    Image.new("RGBA", (88, 88), (20, 200, 60, 255)).save(thumb_path, format="WEBP")
    expected_bytes = thumb_path.read_bytes()

    monkeypatch.setattr(
        mod,
        "_generate_thumbnail_webp",
        lambda _b: (_ for _ in ()).throw(AssertionError("should not decode spritesheet")),
    )

    srv = mod.create_server(
        host="127.0.0.1",
        port=0,
        state_file=tmp_path / "state.json",
        bridge_port=1,
        pets_dir=pets_dir,
    )
    port = srv.server_address[1]
    thread = mod.start_in_thread(srv)
    try:
        url = f"http://127.0.0.1:{port}/api/thumb/amber"
        with urllib.request.urlopen(url, timeout=2) as resp:
            assert resp.status == 200
            assert resp.headers["Content-Type"] == "image/webp"
            assert resp.headers["Cache-Control"] == "private, max-age=300"
            etag = resp.headers["ETag"]
            assert resp.read() == expected_bytes

        cond_req = urllib.request.Request(url, headers={"If-None-Match": etag})
        with pytest.raises(urllib.error.HTTPError) as not_mod:
            urllib.request.urlopen(cond_req, timeout=2)
        assert not_mod.value.code == 304

        # Oversized thumb.webp -> 413
        with thumb_path.open("wb") as fh:
            fh.truncate(MAX_SPRITE_BYTES + 1)
        with pytest.raises(urllib.error.HTTPError) as too_big:
            urllib.request.urlopen(url, timeout=2)
        assert too_big.value.code == 413

        # Empty thumb.webp -> 404
        thumb_path.write_bytes(b"")
        with pytest.raises(urllib.error.HTTPError) as empty_exc:
            urllib.request.urlopen(url, timeout=2)
        assert empty_exc.value.code == 404

        # Symlinked thumb.webp -> 404
        outside = tmp_path / "outside.webp"
        Image.new("RGBA", (88, 88), (1, 2, 3, 255)).save(outside, format="WEBP")
        thumb_path.unlink()
        try:
            thumb_path.symlink_to(outside)
        except OSError:
            pytest.skip("symlinks unavailable on this platform")
        with pytest.raises(urllib.error.HTTPError) as sym_exc:
            urllib.request.urlopen(url, timeout=2)
        assert sym_exc.value.code == 404

        # Directory named thumb.webp -> 404
        thumb_path.unlink()
        thumb_path.mkdir()
        with pytest.raises(urllib.error.HTTPError) as dir_exc:
            urllib.request.urlopen(url, timeout=2)
        assert dir_exc.value.code == 404
        assert isinstance(io.BytesIO(expected_bytes), io.BytesIO)
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)


def test_sidecar_thumb_security_traversal_symlink_oversized_and_pixel_bomb(
    tmp_path: Path, monkeypatch
):
    import pytest

    from deskpet.models import MAX_SPRITE_BYTES

    mod = _load_sidecar_module()
    secret = tmp_path / "secret.webp"
    Image.new("RGBA", (192, 208), (255, 0, 0, 255)).save(secret, format="WEBP")

    pets_dir = tmp_path / "pets"
    evil = pets_dir / "evil"
    evil.mkdir(parents=True)
    (evil / "pet.json").write_text(
        json.dumps(
            {
                "id": "evil",
                "displayName": "Evil",
                "description": "traversal",
                "spriteVersionNumber": 2,
                "spritesheetPath": "../../secret.webp",
            }
        ),
        encoding="utf-8",
    )

    big = pets_dir / "big"
    big.mkdir(parents=True)
    (big / "pet.json").write_text(
        json.dumps(
            {
                "id": "big",
                "displayName": "Big",
                "description": "oversized",
                "spriteVersionNumber": 2,
                "spritesheetPath": "spritesheet.webp",
            }
        ),
        encoding="utf-8",
    )
    with (big / "spritesheet.webp").open("wb") as fh:
        fh.truncate(MAX_SPRITE_BYTES + 1)

    valid = pets_dir / "amber"
    valid.mkdir(parents=True)
    (valid / "pet.json").write_text(
        json.dumps(
            {
                "id": "amber",
                "displayName": "Amber",
                "description": "valid",
                "spriteVersionNumber": 2,
                "spritesheetPath": "spritesheet.webp",
            }
        ),
        encoding="utf-8",
    )
    Image.new("RGBA", (192, 208), (50, 100, 150, 255)).save(
        valid / "spritesheet.webp", format="WEBP"
    )

    corrupt = pets_dir / "corrupt"
    corrupt.mkdir(parents=True)
    (corrupt / "pet.json").write_text(
        json.dumps(
            {
                "id": "corrupt",
                "displayName": "Corrupt",
                "description": "bad webp",
                "spriteVersionNumber": 2,
                "spritesheetPath": "spritesheet.webp",
            }
        ),
        encoding="utf-8",
    )
    (corrupt / "spritesheet.webp").write_bytes(b"not-a-valid-webp")

    srv = mod.create_server(
        host="127.0.0.1",
        port=0,
        state_file=tmp_path / "state.json",
        bridge_port=1,
        pets_dir=pets_dir,
    )
    port = srv.server_address[1]
    thread = mod.start_in_thread(srv)
    try:
        for bad_id in ("missing", "evil", "big"):
            with pytest.raises(urllib.error.HTTPError) as exc_info:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/api/thumb/{bad_id}", timeout=2)
            assert exc_info.value.code == 404

        # Corrupt spritesheet -> 500
        with pytest.raises(urllib.error.HTTPError) as corrupt_exc:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/api/thumb/corrupt", timeout=2)
        assert corrupt_exc.value.code == 500

        # Decompression bomb guard (MAX_PACK_IMAGE_PIXELS) -> 413 for Pillow
        monkeypatch.setattr(mod, "MAX_PACK_IMAGE_PIXELS", 1000)
        with pytest.raises(urllib.error.HTTPError) as bomb_pil:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/api/thumb/amber", timeout=2)
        assert bomb_pil.value.code == 413
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)


def test_sidecar_thumb_pyside6_fallback_real(tmp_path: Path, monkeypatch):
    import io

    import pytest

    pytest.importorskip("PySide6.QtGui", exc_type=ImportError)

    mod = _load_sidecar_module()
    pets_dir = tmp_path / "pets"
    amber = pets_dir / "amber"
    amber.mkdir(parents=True)
    (amber / "pet.json").write_text(
        json.dumps(
            {
                "id": "amber",
                "displayName": "Amber",
                "description": "test",
                "spriteVersionNumber": 2,
                "spritesheetPath": "spritesheet.webp",
            }
        ),
        encoding="utf-8",
    )
    Image.new("RGBA", (384, 416), (20, 160, 220, 255)).save(
        amber / "spritesheet.webp", format="WEBP"
    )

    monkeypatch.setattr(
        mod,
        "_generate_thumbnail_pillow",
        lambda _b: (_ for _ in ()).throw(ImportError("pillow not installed")),
    )

    srv = mod.create_server(
        host="127.0.0.1",
        port=0,
        state_file=tmp_path / "state.json",
        bridge_port=1,
        pets_dir=pets_dir,
    )
    port = srv.server_address[1]
    thread = mod.start_in_thread(srv)
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/thumb/amber", timeout=2) as resp:
            assert resp.status == 200
            assert resp.headers["Content-Type"] == "image/webp"
            qt_thumb = resp.read()
        with Image.open(io.BytesIO(qt_thumb), formats=["WEBP"]) as img:
            assert img.size == (88, 88)

        # Decompression bomb guard (MAX_PACK_IMAGE_PIXELS) -> 413 for PySide6
        srv.RequestHandlerClass.ctx._thumb_cache.clear()
        monkeypatch.setattr(mod, "MAX_PACK_IMAGE_PIXELS", 1000)
        with pytest.raises(urllib.error.HTTPError) as bomb_qt:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/api/thumb/amber", timeout=2)
        assert bomb_qt.value.code == 413
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)


def test_sidecar_thumb_pyside6_fallback_headless_stub_and_unavailable(tmp_path: Path, monkeypatch):
    import sys
    import types

    import pytest

    mod = _load_sidecar_module()
    pets_dir = tmp_path / "pets"
    amber = pets_dir / "amber"
    amber.mkdir(parents=True)
    (amber / "pet.json").write_text(
        json.dumps(
            {
                "id": "amber",
                "displayName": "Amber",
                "description": "test",
                "spriteVersionNumber": 2,
                "spritesheetPath": "spritesheet.webp",
            }
        ),
        encoding="utf-8",
    )
    Image.new("RGBA", (384, 416), (20, 160, 220, 255)).save(
        amber / "spritesheet.webp", format="WEBP"
    )

    monkeypatch.setattr(
        mod,
        "_generate_thumbnail_pillow",
        lambda _b: (_ for _ in ()).throw(ImportError("pillow not installed")),
    )

    stub_state = {"save_ok": True, "header_dims": (384, 416), "crop": None, "scaled": None}

    class FakeQByteArray:
        def __init__(self, data: bytes = b""):
            self._data = bytearray(data)

        def __bytes__(self) -> bytes:
            return bytes(self._data)

    class FakeQIODevice:
        class OpenModeFlag:
            ReadOnly = 1
            WriteOnly = 2

    class FakeQBuffer:
        def __init__(self, byte_array: FakeQByteArray):
            self.byte_array = byte_array

        def open(self, _mode: int) -> bool:
            return True

    class FakeQt:
        class AspectRatioMode:
            IgnoreAspectRatio = 0

        class TransformationMode:
            SmoothTransformation = 1

    class FakeQSize:
        def __init__(self, w: int, h: int):
            self._w = w
            self._h = h

        def isValid(self) -> bool:
            return True

        def width(self) -> int:
            return self._w

        def height(self) -> int:
            return self._h

    class FakeQImage:
        def __init__(self, w: int, h: int, *, null: bool = False):
            self._w = w
            self._h = h
            self._null = null

        def isNull(self) -> bool:
            return self._null

        def width(self) -> int:
            return self._w

        def height(self) -> int:
            return self._h

        def copy(self, x: int, y: int, w: int, h: int):
            stub_state["crop"] = (x, y, w, h)
            return FakeQImage(w, h)

        def scaled(self, w: int, h: int, _aspect: int, _mode: int):
            stub_state["scaled"] = (w, h)
            return FakeQImage(w, h)

        def save(self, out_buf: FakeQBuffer, fmt: str, _quality: int) -> bool:
            if not stub_state["save_ok"] or fmt != "WEBP":
                return False
            out_buf.byte_array._data.extend(b"RIFF\x10\x00\x00\x00WEBPfake")
            return True

    class FakeQImageReader:
        def __init__(self, _buf: FakeQBuffer, _fmt: bytes):
            pass

        def size(self) -> FakeQSize:
            w, h = stub_state["header_dims"]
            return FakeQSize(w, h)

        def read(self) -> FakeQImage:
            w, h = stub_state["header_dims"]
            return FakeQImage(w, h)

        def errorString(self) -> str:
            return "decode error"

    fake_qtcore = types.ModuleType("PySide6.QtCore")
    fake_qtcore.QBuffer = FakeQBuffer
    fake_qtcore.QByteArray = FakeQByteArray
    fake_qtcore.QIODevice = FakeQIODevice
    fake_qtcore.Qt = FakeQt

    fake_qtgui = types.ModuleType("PySide6.QtGui")
    fake_qtgui.QImageReader = FakeQImageReader

    fake_pyside6 = types.ModuleType("PySide6")
    fake_pyside6.QtCore = fake_qtcore
    fake_pyside6.QtGui = fake_qtgui

    monkeypatch.setitem(sys.modules, "PySide6", fake_pyside6)
    monkeypatch.setitem(sys.modules, "PySide6.QtCore", fake_qtcore)
    monkeypatch.setitem(sys.modules, "PySide6.QtGui", fake_qtgui)

    srv = mod.create_server(
        host="127.0.0.1",
        port=0,
        state_file=tmp_path / "state.json",
        bridge_port=1,
        pets_dir=pets_dir,
    )
    port = srv.server_address[1]
    thread = mod.start_in_thread(srv)
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/thumb/amber", timeout=2) as resp:
            assert resp.status == 200
            assert resp.headers["Content-Type"] == "image/webp"
            assert resp.read().startswith(b"RIFF")
        assert stub_state["crop"] == (0, 0, 192, 177)
        assert stub_state["scaled"] == (88, 88)

        # Pixel bomb guard via PySide6 header size -> 413
        srv.RequestHandlerClass.ctx._thumb_cache.clear()
        stub_state["header_dims"] = (5000, 5000)
        with pytest.raises(urllib.error.HTTPError) as bomb_qt:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/api/thumb/amber", timeout=2)
        assert bomb_qt.value.code == 413

        # Failed WebP encode in PySide6 -> 503
        stub_state["header_dims"] = (384, 416)
        stub_state["save_ok"] = False
        with pytest.raises(urllib.error.HTTPError) as save_fail:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/api/thumb/amber", timeout=2)
        assert save_fail.value.code == 503

        # Neither Pillow nor PySide6 available -> 503
        monkeypatch.setattr(
            mod,
            "_generate_thumbnail_pyside6",
            lambda _b: (_ for _ in ()).throw(ImportError("pyside6 not installed")),
        )
        with pytest.raises(urllib.error.HTTPError) as unavail:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/api/thumb/amber", timeout=2)
        assert unavail.value.code == 503
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)


def test_sidecar_index_uses_thumb_endpoint_and_releases_image_refs(tmp_path: Path):
    mod = _load_sidecar_module()
    srv = mod.create_server(
        host="127.0.0.1",
        port=0,
        state_file=tmp_path / "state.json",
        bridge_port=1,
        pets_dir=Path(__file__).resolve().parents[1] / "pets",
    )
    port = srv.server_address[1]
    thread = mod.start_in_thread(srv)
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=2) as resp:
            html = resp.read().decode("utf-8")
        assert "thumbCache" not in html
        assert "/api/thumb/${encodedId}" in html
        assert "/api/sprite/${encodedId}" in html
        assert "img.src = '';" in html
        assert "sheet.src = `/api/sprite/${encodeURIComponent(petId)}`;" in html
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)
