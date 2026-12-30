#!/usr/bin/env python3
# barehands: move things on your screen with your bare hands.
# Copyright (C) 2026 Jared Rhodenizer
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program. If not, see <https://www.gnu.org/licenses/>.
#
# SPDX-License-Identifier: AGPL-3.0-or-later
"""barehands server — serves the hand-tracked air-board on localhost.

localhost = a secure context, which is what lets the browser open your
camera for the tracker page. Nothing here ever leaves your machine.

Endpoints:
  GET  /stage.html, /media/*   the pages + the media airlock
  POST /state                  tracker's ~45Hz scene heartbeat; the response
                               carries queued commands (the command channel)
  GET  /state                  the render page mirrors the scene from here
  POST /cmd                    board commands (your AI -> the board)
  GET  /config                 the barehands.json config (name + orbs)
  GET  /tree?orb=N             a notes orb's folder tree — read-only, JAILED
  GET  /note?f=N/<rel>         one note's text — read-only, JAILED
  GET  /props                  the media airlock as a browsable tree
  GET  /orb                    your assistant's live state (the ring reads it)

Config lives in barehands.json next to this file:
  { "name": "Assistant", "port": 8794,
    "orbs": [ { "title": "Notes", "path": "sample-notes", "kind": "notes" },
              { "title": "Props", "path": "media",        "kind": "media" } ] }

"notes" orbs may point at ANY folder of markdown (an Obsidian vault is
just a folder of markdown). The "media" orb may point anywhere too, so
your props can stay where they already live; a relative path resolves
against the repo. Wherever it points is the airlock: the only place
images and models ever stage from.

Your AI drives the ring by writing tiny files into ./state/ :
  state/state      one word: idle | listening | thinking | speaking
  state/mood.json  {"mood": "green"|"amber"|"red", "ts": <unix time>}
  state/wave.json  {"samples": [0..1 x 64], "ts": <unix time>}
Missing files are fine — the ring just idles.
"""
import atexit
import base64
import json
import os
import platform
import shutil
import subprocess
import time
import urllib.parse
import urllib.request
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
START_TIME = time.time()
_LOGS = []
_WEATHER_CACHE = {"ts": 0.0, "data": None}


def add_log(kind, msg):
    """Append an entry to the rolling in-memory server/gesture log."""
    _LOGS.append({"ts": round(time.time(), 2), "kind": str(kind), "msg": str(msg)})
    if len(_LOGS) > 200:
        del _LOGS[:-200]


DEFAULT_SETTINGS = {
    "sound": False,
    "volume": 0.7,
    "autoContrast": True,
    "theme": "dark",
    "fontSize": 15,
    "handedness": "both",
    "oneHandMode": False,
    "dwellClick": False,
    "dwellMs": 1000,
    "reducedMotion": False,
    "camRes": "auto",
    "sensitivity": 1.0,
    "orbLayout": "ring",
    "faceKeepOut": False,
    "adaptiveQuality": True,
    "gestureModules": {
        "swipe": True,
        "fistHold": True,
        "palmUp": True,
        "laserPoint": True,
        "pinchZoom": True,
    },
}


def load_config():
    cfg = {"name": "Assistant", "port": 8794, "orbs": [],
           # Seconds before a non-idle ring state is treated as stale and
           # shown as idle. Only ever rescues a writer that died without
           # saying goodbye; see the note in /orb.
           "state_timeout_s": 600}
    try:
        cfg.update(json.loads((HERE / "barehands.json").read_text()))
    except Exception:
        pass
    if not cfg.get("orbs"):
        cfg["orbs"] = [
            {"title": "Notes", "path": "sample-notes", "kind": "notes"},
            {"title": "Props", "path": "media", "kind": "media"},
        ]
    for orb in cfg["orbs"]:
        orb["path"] = str(Path(str(orb.get("path", ""))).expanduser())
    return cfg


CONFIG = load_config()
try:
    STATE_TIMEOUT = float(CONFIG.get("state_timeout_s", 600))
except (TypeError, ValueError):
    STATE_TIMEOUT = 600.0


def media_root():
    """The Props orb's folder, resolved. Defaults to the repo's own ./media.

    A notes orb could always point at any folder on disk while the media orb
    was pinned to ./media, and that asymmetry cost real users something: with
    an existing library of props you had to COPY it into the repo to use it.
    Two copies of your own files, and the second one sitting inside a git
    working tree where a single `git add -A` publishes them.

    The Props orb's `path` is honoured the same way a notes orb's is now.
    Point this at the folder you already have; your files stay yours and stay
    out of the repo. A relative path still resolves against the repo, so the
    shipped default is unchanged and an existing config keeps working.
    """
    for orb in CONFIG.get("orbs", []):
        if orb.get("kind") == "media":
            q = Path(str(orb.get("path") or "media")).expanduser()
            return (q if q.is_absolute() else HERE / q).resolve()
    return (HERE / "media").resolve()


def orb_root(i):
    """Resolve a notes orb's jail root, or None."""
    try:
        orb = CONFIG["orbs"][int(i)]
        assert orb.get("kind") == "notes"
        p = Path(orb["path"])
        if not p.is_absolute():
            p = HERE / p
        return p.resolve()
    except Exception:
        return None


_STATE = b"{}"          # latest scene state: tracker POSTs, render GETs
_CMDS = []              # queued board commands (your AI -> tracker)
_ALLOWED = ("add_img", "add_card", "clear", "reset", "hand", "give",
            "yank", "hover", "scroll_note", "widget", "explode", "assemble",
            "present", "pin_card", "unpin_card", "dismiss", "prev_page",
            "next_page", "save_workspace", "load_workspace", "markdown",
            "todo", "whiteboard", "compare", "video", "pdf", "iframe",
            "media_ctrl", "logs_card", "youtube")


def resolve_media_src(src):
    """Resolve a media path inside the configured Props airlock, or raise ValueError."""
    rel = str(src or "").lstrip("/")
    if rel.startswith("media/"):
        rel = rel[6:]
    media = media_root()
    target = (media / rel).resolve()
    if media not in target.parents or not target.is_file():
        name = Path(rel).name.lower()
        hits = [p for p in media.rglob("*")
                if p.is_file() and p.name.lower() == name] if name else []
        if len(hits) != 1:
            raise ValueError("not in the media airlock")
        target = hits[0]
    return "/media/" + target.relative_to(media).as_posix()


def save_settings(patch):
    """Validate and persist known setting keys into barehands.json."""
    if not isinstance(patch, dict):
        raise ValueError("settings payload must be an object")
    raw = {}
    cfg_path = HERE / "barehands.json"
    if cfg_path.is_file():
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    cur = dict(DEFAULT_SETTINGS)
    cur.update(raw.get("settings") or {})
    for k, v in patch.items():
        if k not in DEFAULT_SETTINGS:
            continue
        if k in ("sound", "autoContrast", "oneHandMode", "dwellClick",
                 "reducedMotion", "faceKeepOut", "adaptiveQuality"):
            cur[k] = bool(v)
        elif k == "volume":
            cur[k] = max(0.0, min(1.0, float(v)))
        elif k == "sensitivity":
            cur[k] = max(0.5, min(1.5, float(v)))
        elif k == "fontSize":
            cur[k] = max(12, min(24, int(v)))
        elif k == "dwellMs":
            cur[k] = max(400, min(2500, int(v)))
        elif k == "theme" and v in ("dark", "light"):
            cur[k] = v
        elif k == "handedness" and v in ("both", "right", "left"):
            cur[k] = v
        elif k == "camRes" and v in ("auto", "1280x720", "1920x1080", "3840x2160"):
            cur[k] = v
        elif k == "orbLayout" and v in ("ring", "arc", "grid", "bottom"):
            cur[k] = v
        elif k == "gestureModules" and isinstance(v, dict):
            gm = dict(cur["gestureModules"])
            for mk in gm:
                if mk in v:
                    gm[mk] = bool(v[mk])
            cur["gestureModules"] = gm
    raw["settings"] = cur
    cfg_path.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")
    CONFIG["settings"] = cur
    return cur


class Handler(SimpleHTTPRequestHandler):
    extensions_map = {
        **SimpleHTTPRequestHandler.extensions_map,
        ".mjs": "application/javascript",
        ".js": "application/javascript",
        ".wasm": "application/wasm",
        ".task": "application/octet-stream",
        ".glb": "model/gltf-binary",
        ".gltf": "model/gltf+json",
    }
    def translate_path(self, path):
        """Serve /media/* from the configured Props folder, not blindly from ./media.

        THE THIRD PLACE, and the one that would have made this a half-fix. The
        airlock check and the props tree both honour media_root(), but static
        serving resolved against the repo because the base handler is built with
        directory=HERE. Left alone, the tree would have listed a viewer's real
        props and every one of them would have 404'd.
        """
        clean = path.split("?", 1)[0].split("#", 1)[0]
        if clean.startswith("/media/"):
            root = media_root()
            rel = urllib.parse.unquote(clean[len("/media/"):]).lstrip("/")
            target = (root / rel).resolve()
            # Same containment rule as the airlock: resolve first, then prove
            # the result is inside. A prefix comparison on strings is not it.
            if root == target or root in target.parents:
                return str(target)
            return str(root)
        return super().translate_path(path)

    def end_headers(self):
        # no-store on the page itself so a plain reload always serves
        # current code (Chrome happily caches through reloads otherwise)
        if self.path.split("?")[0].endswith("stage.html"):
            self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def __init__(self, *a, **k):
        super().__init__(*a, directory=str(HERE), **k)

    def log_message(self, *a):
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        global _STATE
        n = int(self.headers.get("Content-Length", 0) or 0)
        body = self.rfile.read(n) if 0 < n < 262144 else b"{}"
        if self.path == "/state":
            # the tracker's heartbeat doubles as the command channel
            _STATE = body
            out = json.dumps(_CMDS[:8]).encode()
            del _CMDS[:8]
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
            return
        if self.path == "/cmd":
            try:
                cmd = json.loads(body)
                assert isinstance(cmd, dict) and cmd.get("a") in _ALLOWED
                if cmd["a"] in ("add_img", "hand", "give", "present",
                                "video", "pdf", "compare") and cmd.get("src"):
                    cmd["src"] = resolve_media_src(cmd["src"])
                if cmd["a"] == "compare" and cmd.get("src2"):
                    cmd["src2"] = resolve_media_src(cmd["src2"])
                if cmd["a"] == "iframe":
                    url = str(cmd.get("url", ""))
                    allowed = CONFIG.get("allowed_urls") or []
                    if not any(url.startswith(p) for p in allowed):
                        raise ValueError("URL not in allowed_urls")
                _CMDS.append(cmd)
                self.send_response(204)
            except Exception as e:
                add_log("cmd_err", str(e))
                self.send_response(400)
            self.end_headers()
            return
        if self.path == "/settings":
            try:
                saved = save_settings(json.loads(body))
                self._json(saved)
            except Exception as e:
                self._json({"error": str(e)}, 400)
            return
        if self.path == "/profile":
            try:
                prof = json.loads(body)
                assert isinstance(prof, dict)
                (HERE / "state").mkdir(exist_ok=True)
                (HERE / "state" / "profile.json").write_text(
                    json.dumps(prof, indent=2) + "\n", encoding="utf-8")
                add_log("profile", "Saved calibrated gesture profile")
                self._json({"ok": True})
            except Exception as e:
                self._json({"error": str(e)}, 400)
            return
        if self.path == "/workspaces":
            try:
                ws = json.loads(body)
                assert isinstance(ws, dict) and ws.get("name")
                ws_file = HERE / "state" / "workspaces.json"
                all_ws = json.loads(ws_file.read_text(encoding="utf-8")) if ws_file.is_file() else {}
                all_ws[str(ws["name"])[:48]] = ws.get("items") or []
                (HERE / "state").mkdir(exist_ok=True)
                ws_file.write_text(json.dumps(all_ws, indent=2) + "\n", encoding="utf-8")
                self._json({"ok": True, "names": list(all_ws.keys())})
            except Exception as e:
                self._json({"error": str(e)}, 400)
            return
        if self.path == "/logs":
            try:
                entry = json.loads(body)
                add_log(entry.get("kind", "client"), entry.get("msg", ""))
                self.send_response(204)
            except Exception:
                self.send_response(400)
            self.end_headers()
            return
        if self.path == "/run":
            try:
                if not CONFIG.get("allow_run"):
                    raise PermissionError("allow_run is disabled in barehands.json")
                req = json.loads(body)
                cmd_str = str(req.get("command", ""))
                allowed = CONFIG.get("allowed_commands") or []
                if cmd_str not in allowed:
                    raise PermissionError("command not in allowed_commands")
                if cmd_str.startswith(("http://", "https://")):
                    urllib.request.urlopen(cmd_str, timeout=5).read()
                else:
                    subprocess.Popen(cmd_str, shell=True, cwd=str(HERE))
                add_log("run", f"Executed: {cmd_str}")
                self._json({"ok": True})
            except Exception as e:
                add_log("run_err", str(e))
                self._json({"error": str(e)}, 403)
            return
        if self.path == "/save_drawing":
            try:
                req = json.loads(body)
                data_url = str(req.get("dataUrl", ""))
                if not data_url.startswith("data:image/png;base64,"):
                    raise ValueError("expected PNG data URL")
                raw_png = base64.b64decode(data_url.split(",", 1)[1])
                misc_dir = (media_root() / "misc").resolve()
                misc_dir.mkdir(parents=True, exist_ok=True)
                fname = f"drawing-{int(time.time())}.png"
                (misc_dir / fname).write_bytes(raw_png)
                self._json({"ok": True, "src": f"/media/misc/{fname}"})
            except Exception as e:
                self._json({"error": str(e)}, 400)
            return
        if self.path == "/wave":
            try:
                w = json.loads(body)
                samples = [max(0.0, min(1.0, float(x))) for x in (w.get("samples") or [])[:64]]
                s_dir = HERE / "state"
                s_dir.mkdir(exist_ok=True)
                (s_dir / "state").write_text("speaking\n" if samples else "idle\n", encoding="utf-8")
                if samples:
                    (s_dir / "wave.json").write_text(
                        json.dumps({"samples": samples, "ts": time.time()}), encoding="utf-8")
                self.send_response(204)
            except Exception:
                self.send_response(400)
            self.end_headers()
            return
        if self.path == "/media_key":
            try:
                req = json.loads(body)
                key = str(req.get("key", ""))
                vk_map = {"play_pause": 0xB3, "next": 0xB0, "prev": 0xB1, "vol_up": 0xAF, "vol_down": 0xAE}
                if key not in vk_map:
                    raise ValueError("unknown media key")
                if os.name == "nt":
                    vk = vk_map[key]
                    ps = (
                        "Add-Type -TypeDefinition 'using System;using System.Runtime.InteropServices;"
                        "public class K{[DllImport(\"user32.dll\")]public static extern void keybd_event(byte b,byte s,int f,int e);}';"
                        f"[K]::keybd_event({vk},0,0,0);[K]::keybd_event({vk},0,2,0)"
                    )
                    subprocess.Popen(["powershell", "-NoProfile", "-Command", ps],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                self._json({"ok": True, "key": key})
            except Exception as e:
                self._json({"error": str(e)}, 400)
            return
        if self.path in ("/jarvis/ask", "/jarvis/stop"):
            sub = self.path[len("/jarvis"):]
            try:
                req = urllib.request.Request(
                    f"http://127.0.0.1:8795{sub}",
                    data=body,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=10) as r:
                    out = r.read()
                    self.send_response(r.status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(out)))
                    self.end_headers()
                    self.wfile.write(out)
            except Exception as e:
                self._json({"error": f"jarvis bridge unreachable: {e}"}, 502)
            return
        if self.path == "/todo":
            try:
                req = json.loads(body)
                rel = str(req.get("file", ""))
                idx, _, sub = rel.partition("/")
                root = orb_root(idx)
                target = (root / sub).resolve() if root else None
                if not root or root not in target.parents or target.suffix not in (".md", ".json"):
                    raise ValueError("invalid todo file path")
                target.write_text(str(req.get("content", "")), encoding="utf-8")
                self._json({"ok": True})
            except Exception as e:
                self._json({"error": str(e)}, 400)
            return
        self.send_response(404)
        self.end_headers()

    def do_GET(self):
        if self.path == "/stream":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            try:
                last_sent = None
                for _ in range(300):
                    if _STATE != last_sent:
                        last_sent = _STATE
                        self.wfile.write(b"data: " + _STATE + b"\n\n")
                        self.wfile.flush()
                    time.sleep(0.03)
            except Exception:
                pass
            return
        if self.path == "/jarvis/status":
            try:
                with urllib.request.urlopen("http://127.0.0.1:8795/status", timeout=3) as r:
                    out = r.read()
                    self.send_response(r.status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(out)))
                    self.end_headers()
                    self.wfile.write(out)
            except Exception as e:
                self._json({"ready": False, "error": str(e)})
            return
        if self.path == "/config":
            # the page builds its ring name + orb bloom from this
            s = dict(DEFAULT_SETTINGS)
            s.update(CONFIG.get("settings") or {})
            self._json({"name": CONFIG.get("name", "Assistant"),
                        "orbs": [{"title": o.get("title", "?"),
                                  "kind": o.get("kind", "notes")}
                                 for o in CONFIG["orbs"]],
                        "settings": s,
                        "gestures": CONFIG.get("gestures") or {},
                        "allow_run": bool(CONFIG.get("allow_run", False)),
                        "allowed_urls": CONFIG.get("allowed_urls") or []})
            return
        if self.path == "/profile":
            pf = HERE / "state" / "profile.json"
            if pf.is_file():
                try:
                    self._json(json.loads(pf.read_text(encoding="utf-8")))
                    return
                except Exception:
                    pass
            self._json({})
            return
        if self.path == "/workspaces":
            wsf = HERE / "state" / "workspaces.json"
            if wsf.is_file():
                try:
                    self._json(json.loads(wsf.read_text(encoding="utf-8")))
                    return
                except Exception:
                    pass
            self._json({})
            return
        if self.path == "/logs":
            self._json({"logs": _LOGS[-100:]})
            return
        if self.path == "/sys":
            du = shutil.disk_usage(HERE)
            self._json({
                "platform": platform.system() + " " + platform.release(),
                "python": platform.python_version(),
                "cpus": os.cpu_count() or 1,
                "disk_free_gb": round(du.free / (1024 ** 3), 1),
                "disk_total_gb": round(du.total / (1024 ** 3), 1),
                "uptime_s": int(time.time() - START_TIME),
            })
            return
        if self.path == "/weather":
            wurl = CONFIG.get("weather_url")
            if not wurl:
                self._json({"error": "weather_url not configured in barehands.json"}, 400)
                return
            if time.time() - _WEATHER_CACHE["ts"] > 600 or _WEATHER_CACHE["data"] is None:
                try:
                    with urllib.request.urlopen(str(wurl), timeout=5) as r:
                        _WEATHER_CACHE["data"] = r.read().decode("utf-8", errors="replace")[:4096]
                        _WEATHER_CACHE["ts"] = time.time()
                except Exception as e:
                    self._json({"error": str(e)}, 502)
                    return
            self._json({"ok": True, "raw": _WEATHER_CACHE["data"]})
            return
        if self.path.startswith("/tree"):
            # a notes orb's folder tree. Jailed to that orb's configured
            # folder, .md only, CLAUDE.md (AI config, not a note) excluded.
            q = urllib.parse.parse_qs(
                urllib.parse.urlparse(self.path).query)
            idx = (q.get("orb") or ["0"])[0]
            root = orb_root(idx)
            if root is None or not root.is_dir():
                self._json({"name": "?", "notes": [], "dirs": []}, 404)
                return

            def walk(d):
                out = {"name": d.name, "notes": [], "dirs": []}
                for p in sorted(d.iterdir()):
                    if p.name.startswith("."):
                        continue
                    if p.is_dir():
                        sub = walk(p)
                        if sub["notes"] or sub["dirs"]:
                            out["dirs"].append(sub)
                    elif p.suffix == ".md" and p.name != "CLAUDE.md":
                        # note files travel as "<orb>/<relpath>" so /note
                        # knows which jail to resolve them against
                        out["notes"].append(
                            {"title": p.stem,
                             "file": f"{int(idx)}/{p.relative_to(root).as_posix()}"})
                return out
            try:
                tree = walk(root)
                tree["name"] = CONFIG["orbs"][int(idx)].get("title", tree["name"])
                self._json(tree)
            except Exception:
                self._json({"name": "?", "notes": [], "dirs": []}, 500)
            return
        if self.path == "/props":
            # the media airlock as a browsable tree — live filesystem
            # read: drop a file in media/, reopen the orb, it's there
            EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".webm",
                    ".mp4", ".pdf", ".glb", ".gltf"}
            mroot = media_root()

            def walkm(d):
                out = {"name": d.name, "items": [], "dirs": []}
                for p in sorted(d.iterdir()):
                    if p.name.startswith("."):
                        continue
                    if p.is_dir():
                        sub = walkm(p)
                        # A folder carrying a README was made on purpose, so
                        # it stays listed even while empty. holo/ and models/
                        # ship exactly that way -- nothing in them but a
                        # README saying what to drop in -- and hiding every
                        # folder with no stageable file made them invisible
                        # until you had already found them. This board is HOW
                        # you discover a folder, so the one that teaches you
                        # the hologram cannot be the one you must know about
                        # first. Arbitrary empty folders still stay hidden.
                        documented = (p / "README.md").is_file()
                        if sub["items"] or sub["dirs"] or documented:
                            out["dirs"].append(sub)
                    elif p.suffix.lower() in EXTS:
                        # as_posix, because THE FOLDER IS THE RENDER LAW and
                        # the law is read client-side with forward slashes.
                        # str() of a path yields BACKSLASHES on Windows, so
                        # "fx\fireball.png" never matched /\/fx\// in
                        # stage.html: props in fx/ silently kept their card
                        # frame and models in holo/ silently rendered solid
                        # instead of as the blue wire. These strings become
                        # URL fragments in the browser, where a backslash is
                        # not a separator at all, so POSIX is the only
                        # correct wire format here regardless of platform.
                        out["items"].append(p.relative_to(mroot).as_posix())
                return out
            try:
                tree = walkm(mroot)
                tree["name"] = "Props"
                self._json(tree)
            except Exception:
                self._json({"name": "Props", "items": [], "dirs": []}, 500)
            return
        if self.path == "/orb":
            # the ring's heartbeat: your assistant's live state, read from
            # tiny files in ./state/. Every read fails soft — no files,
            # no assistant, no problem: the ring just breathes.
            s_dir = HERE / "state"
            out = {"state": "idle", "mood": "green", "wave": None}
            try:
                f = s_dir / "state"
                s = f.read_text().strip().lower()
                if s in ("idle", "listening", "thinking", "speaking"):
                    # A STALE non-idle state DECAYS to idle, because the
                    # only thing that ever writes "idle" is the writer
                    # finishing. A writer that is killed, crashes, or is
                    # force-quit mid-turn never writes it -- so the ring
                    # sat on "thinking" forever, with no timeout, nothing
                    # to reset it, and no way for anyone to guess why.
                    #
                    # This is a safety net for a DEAD writer, not a
                    # liveness signal: a genuinely long turn will decay
                    # too, and showing idle during real work is a far
                    # smaller lie than claiming to think for eternity.
                    # Raise state_timeout_s if your turns run longer.
                    age = time.time() - f.stat().st_mtime
                    if s == "idle" or age < STATE_TIMEOUT:
                        out["state"] = s
            except Exception:
                pass
            try:
                m = json.loads((s_dir / "mood.json").read_text())
                if time.time() - float(m.get("ts", 0)) < 45.0:
                    out["mood"] = m.get("mood", "green")
            except Exception:
                pass
            if out["state"] == "speaking":
                try:
                    w = json.loads((s_dir / "wave.json").read_text())
                    if time.time() - float(w.get("ts", 0)) < 0.6:
                        out["wave"] = w.get("samples", [])[:64]
                except Exception:
                    pass
            self._json(out)
            return
        if self.path == "/state":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(_STATE)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(_STATE)
            return
        if not self.path.startswith("/note?"):
            return super().do_GET()
        # one note's text: f=<orb>/<relpath>, resolved against that orb's
        # jail. Inside the root, .md only, must exist — anything else 404s.
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        rel = (q.get("f") or [""])[0]
        idx, _, rel = rel.partition("/")
        root = orb_root(idx)
        if root is None:
            self.send_response(404)
            self.end_headers()
            return
        target = (root / rel).resolve()
        if (root not in target.parents) or target.suffix != ".md" \
                or not target.is_file():
            self.send_response(404)
            self.end_headers()
            return
        body = target.read_text(encoding="utf-8", errors="replace").encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


    def do_DELETE(self):
        if self.path == "/profile":
            pf = HERE / "state" / "profile.json"
            if pf.is_file():
                pf.unlink()
            add_log("profile", "Reset gesture profile to defaults")
            self._json({"ok": True})
            return
        if self.path.startswith("/workspaces"):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            name = (q.get("name") or [""])[0]
            wsf = HERE / "state" / "workspaces.json"
            if wsf.is_file() and name:
                all_ws = json.loads(wsf.read_text(encoding="utf-8"))
                all_ws.pop(name, None)
                wsf.write_text(json.dumps(all_ws, indent=2) + "\n", encoding="utf-8")
            self._json({"ok": True})
            return
        self.send_response(404)
        self.end_headers()


if __name__ == "__main__":
    (HERE / "state").mkdir(exist_ok=True)   # the ring's runtime files land here
    bridge_js = HERE / "jarvis_bridge.mjs"
    if bridge_js.is_file() and shutil.which("node"):
        try:
            _bridge = subprocess.Popen(
                ["node", str(bridge_js)],
                cwd=str(HERE),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            atexit.register(lambda: _bridge.terminate() if _bridge.poll() is None else None)
            print("jarvis bridge: http://127.0.0.1:8795", flush=True)
        except Exception as e:
            print(f"jarvis bridge skipped: {e}", flush=True)
    port = int(CONFIG.get("port", 8794))
    try:
        httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    except OSError as e:
        print(f"\nERROR: Could not bind to 127.0.0.1:{port} ({e}).")
        print('Another process is using that port. Change "port" in barehands.json and retry.\n')
        raise SystemExit(1)
    print(f"barehands up: http://127.0.0.1:{port}/stage.html", flush=True)
    print("  tracker (camera): open that URL in Chrome", flush=True)
    print("  render (overlay): same URL + ?role=render", flush=True)
    httpd.serve_forever()
