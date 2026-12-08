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
        assert any(p["id"] == "kitsune" for p in data["pets"])

        char_req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/character",
            data=json.dumps({"petId": "kitsune"}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(char_req, timeout=2) as r_char:
            assert r_char.status == 200

        state_req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/state",
            data=json.dumps({"state": "review", "message": "Done"}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(state_req, timeout=2) as r_state:
            assert r_state.status == 200

        bad_json = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/state",
            data=b"{bad",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            urllib.request.urlopen(bad_json, timeout=2)
            raise AssertionError("expected 400")
        except urllib.error.HTTPError as exc:
            assert exc.code == 400
            body = json.loads(exc.read().decode("utf-8"))
            assert "error" in body

        launch_no_ct = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/launch",
            data=b"",
            method="POST",
        )
        try:
            urllib.request.urlopen(launch_no_ct, timeout=2)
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
    monkeypatch.setattr(mod.os, "name", "nt")
    monkeypatch.setattr(mod.subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    monkeypatch.setattr(mod.subprocess, "DETACHED_PROCESS", 0x00000008, raising=False)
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
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/launch",
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=2) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        assert payload["ok"] is True
        assert captured["kwargs"]["creationflags"] == (0x08000000 | 0x00000008)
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
