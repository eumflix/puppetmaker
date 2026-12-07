#!/usr/bin/env python3
"""
PuppetMaker Local & Git Cloud Sync Studio Server (tools/studio_server.py)
=========================================================================
브라우저에서 `http://localhost:8765`로 인형 공방 / 무대 감독을 열면:
- 관절 수정, 캐릭터 프리셋, 자세(Pose), 행동(Action), 표정(Face), 입모양(Mouth), 부품(Part)을 저장할 때마다
  즉시 `library/shared-library.json` 및 `characters/<id>.json`에 기록하고,
- `--git-push` 옵션 활성화 시 자동으로 GitHub(`eumflix/puppetmaker`)에 커밋·푸시하여
  다른 PC에서도 100% 동일한 관절·행동 데이터가 동기화되도록 지원합니다.
"""

from __future__ import annotations

import argparse
import datetime as dt
import http.server
import json
import os
import re
import subprocess
import threading
from pathlib import Path
from urllib.parse import unquote, urlparse

REPO_ROOT = Path(__file__).resolve().parent.parent
LIB_FILE = REPO_ROOT / "library" / "shared-library.json"
CHAR_DIR = REPO_ROOT / "characters"


def ensure_dirs() -> None:
    LIB_FILE.parent.mkdir(parents=True, exist_ok=True)
    CHAR_DIR.mkdir(parents=True, exist_ok=True)
    if not LIB_FILE.exists():
        LIB_FILE.write_text(
            json.dumps(
                {
                    "format": "puppetmaker-cloud-library",
                    "version": 2,
                    "updatedAt": dt.datetime.now(dt.timezone.utc).isoformat(),
                    "poses": [],
                    "actions": [],
                    "faces": [],
                    "mouths": [],
                    "parts": [],
                    "jointPriors": {"sampleCount": 0, "roles": {}, "drawOrder": []},
                    "styleMemory": {"anticipation": 0.12, "overshoot": 0.08, "followLag": 0.055, "notes": [], "exemplars": []},
                    "characters": [],
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )


def merge_by_name(existing: list, incoming: list, key_field: str = "name") -> list:
    by_k = {}
    for item in existing or []:
        if isinstance(item, dict) and item.get(key_field):
            by_k[item[key_field]] = item
    for item in incoming or []:
        if not isinstance(item, dict) or not item.get(key_field):
            continue
        k = item[key_field]
        if item.get("_deleted"):
            by_k.pop(k, None)
            continue
        old = by_k.get(k)
        if not old or (item.get("t", 0) >= old.get("t", 0)):
            by_k[k] = item
    return list(by_k.values())


def merge_libraries(base: dict, patch: dict) -> dict:
    out = dict(base)
    out["format"] = "puppetmaker-cloud-library"
    out["version"] = 2
    out["updatedAt"] = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    for kind in ("poses", "actions", "faces", "mouths"):
        if kind in patch:
            out[kind] = merge_by_name(base.get(kind, []), patch.get(kind, []), "name")
    if "parts" in patch:
        out["parts"] = merge_by_name(base.get("parts", []), patch.get("parts", []), "id")
    if "characters" in patch:
        out["characters"] = merge_by_name(base.get("characters", []), patch.get("characters", []), "id")
    if isinstance(patch.get("jointPriors"), dict):
        jp_old = base.get("jointPriors") or {}
        jp_new = patch["jointPriors"]
        if (jp_new.get("sampleCount") or 0) >= (jp_old.get("sampleCount") or 0):
            out["jointPriors"] = jp_new
    if isinstance(patch.get("styleMemory"), dict):
        sm = dict(base.get("styleMemory") or {})
        sm.update(patch["styleMemory"])
        out["styleMemory"] = sm
    return out


_git_lock = threading.Lock()
_file_lock = threading.Lock()


def atomic_write_text(target: Path, content: str) -> None:
    tmp = target.with_suffix(target.suffix + f".tmp.{os.getpid()}.{threading.get_ident()}")
    tmp.write_text(content, encoding="utf-8")
    tmp.replace(target)


def background_git_sync(msg: str) -> None:
    def _run():
        with _git_lock:
            subprocess.run(["git", "-C", str(REPO_ROOT), "add", "library/", "characters/"], check=False)
            diff = subprocess.run(["git", "-C", str(REPO_ROOT), "diff", "--cached", "--quiet"], check=False)
            if diff.returncode != 0:
                subprocess.run(["git", "-C", str(REPO_ROOT), "commit", "-m", msg], check=False)
                subprocess.run(["git", "-C", str(REPO_ROOT), "push"], check=False)

    threading.Thread(target=_run, daemon=True).start()


def make_handler(auto_git_push: bool):
    class StudioHandler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(REPO_ROOT), **kwargs)

        def end_headers(self):
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
            self.send_header("Cache-Control", "no-store")
            super().end_headers()

        def do_OPTIONS(self):
            self.send_response(204)
            self.end_headers()

        def _json(self, status: int, payload: dict):
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            parsed = urlparse(self.path)
            if parsed.path == "/api/library":
                with _file_lock:
                    ensure_dirs()
                    data = json.loads(LIB_FILE.read_text(encoding="utf-8"))
                self._json(200, {"ok": True, "source": "local-studio-server", "library": data})
                return
            if parsed.path.startswith("/api/character/"):
                raw_cid = unquote(parsed.path.split("/")[-1])
                cid = re.sub(r"[^a-zA-Z0-9가-힣_-]", "", raw_cid)
                cfile = CHAR_DIR / f"{cid}.json"
                if not cfile.exists():
                    self._json(404, {"ok": False, "error": "not_found"})
                    return
                with _file_lock:
                    cdata = json.loads(cfile.read_text(encoding="utf-8"))
                self._json(200, {"ok": True, "character": cdata})
                return
            super().do_GET()

        def do_POST(self):
            parsed = urlparse(self.path)
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")

            if parsed.path == "/api/library":
                with _file_lock:
                    ensure_dirs()
                    cur = json.loads(LIB_FILE.read_text(encoding="utf-8"))
                    merged = merge_libraries(cur, body.get("library", body))
                    atomic_write_text(LIB_FILE, json.dumps(merged, ensure_ascii=False, indent=2) + "\n")
                if auto_git_push:
                    background_git_sync("sync(library): update shared poses/actions/joints")
                self._json(200, {"ok": True, "updatedAt": merged["updatedAt"], "library": merged})
                return

            if parsed.path == "/api/character":
                cid = re.sub(r"[^a-zA-Z0-9가-힣_-]", "_", str(body.get("id") or body.get("name") or "character")).strip("_")
                name = str(body.get("name") or cid)
                rig = body.get("rig")
                if not isinstance(rig, dict):
                    self._json(400, {"ok": False, "error": "missing_rig"})
                    return
                cfile = CHAR_DIR / f"{cid}.json"
                now_ms = int(dt.datetime.now(dt.timezone.utc).timestamp() * 1000)
                rec = {"id": cid, "name": name, "updatedAt": now_ms, "rig": rig}
                meta = {"id": cid, "name": name, "path": f"characters/{cid}.json", "t": now_ms}
                with _file_lock:
                    ensure_dirs()
                    atomic_write_text(cfile, json.dumps(rec, ensure_ascii=False) + "\n")
                    cur = json.loads(LIB_FILE.read_text(encoding="utf-8"))
                    merged = merge_libraries(cur, {"characters": [meta]})
                    atomic_write_text(LIB_FILE, json.dumps(merged, ensure_ascii=False, indent=2) + "\n")
                if auto_git_push:
                    background_git_sync(f"sync(character): save {name} ({cid})")
                self._json(200, {"ok": True, "character": meta, "library": merged})
                return

            self._json(404, {"ok": False, "error": "unknown_endpoint"})

    return StudioHandler


def main() -> None:
    p = argparse.ArgumentParser(description="PuppetMaker 로컬/GitHub 동기화 스튜디오 서버")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--git-push", action="store_true", help="저장 시 자동으로 git commit & push 실행")
    args = p.parse_args()

    ensure_dirs()
    srv = http.server.ThreadingHTTPServer(("0.0.0.0", args.port), make_handler(args.git_push))
    print(f"🎭 PuppetMaker Studio Server running at http://localhost:{args.port}")
    print(f"   - 인형 공방: http://localhost:{args.port}/인형%20공방.html")
    print(f"   - 무대 감독: http://localhost:{args.port}/무대%20감독.html")
    srv.serve_forever()


if __name__ == "__main__":
    main()
