"""手机拍照智能识别服务(纯标准库 http.server, 2026-10-20)

部署形态: 与 visual_agent/(仅 perception+fingerprint) 及
product_fingerprints.json 同级/子目录; 端口默认 8200。
契约:
    POST /api/visual/search  {"image_b64": "..."}  -> 指纹库匹配 JSON
    GET  /healthz
红线: 上传图只进临时文件, 用后即删, 不落盘不留存(审计纪律)。
"""
from __future__ import annotations

import base64
import json
import os
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_HERE = os.path.dirname(os.path.abspath(__file__))
PKG_DIR = os.environ.get("VISUAL_PKG_DIR", _HERE)
sys.path.insert(0, PKG_DIR)

from visual_agent import fingerprint as fp  # noqa: E402

PORT = int(os.environ.get("VISUAL_PORT", "8200"))
MAX_BODY = 15 * 1024 * 1024

_LOCK = threading.Lock()
_DB: dict = {"db": None, "mtime": 0.0, "path": fp.DEFAULT_DB}


def _get_db():
    with _LOCK:
        try:
            m = os.path.getmtime(_DB["path"])
        except OSError:
            m = 0.0
        if _DB["db"] is None or m != _DB["mtime"]:
            db = fp.load_db()
            if db:
                _DB["db"], _DB["mtime"] = db, m
        return _DB["db"]


_MAGIC = ((b"\xff\xd8\xff", ".jpg"), (b"\x89PNG", ".png"),
          (b"RIFF", ".webp"))


def _sniff_ext(raw: bytes) -> str:
    for magic, ext in _MAGIC:
        if raw[:4].startswith(magic[:4]) or raw[:3] == magic[:3]:
            return ext
    return ".jpg"


class Handler(BaseHTTPRequestHandler):
    server_version = "VisualSearch/1.0"

    def _json(self, code: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        if self.path in ("/healthz", "/api/visual/healthz"):
            db = _get_db()
            self._json(200, {"ok": True,
                             "db_entries": len((db or {}).get("entries", []))})
        else:
            self._json(404, {"ok": False, "error": "not found"})

    def do_POST(self):  # noqa: N802
        if self.path != "/api/visual/search":
            self._json(404, {"ok": False, "error": "not found"})
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if not (0 < n <= MAX_BODY):
            self._json(413, {"ok": False, "error": "body 超限(<=15MB)"})
            return
        try:
            req = json.loads(self.rfile.read(n).decode("utf-8"))
            raw = base64.b64decode(req.get("image_b64", ""))
        except Exception:
            self._json(400, {"ok": False, "error": "请求体非法"})
            return
        if not raw:
            self._json(400, {"ok": False, "error": "image_b64 为空"})
            return
        db = _get_db()
        if db is None:
            self._json(503, {"ok": False, "error": "指纹库不可用"})
            return
        tmp = None
        try:
            with tempfile.NamedTemporaryFile(
                    suffix=_sniff_ext(raw), delete=False) as f:
                f.write(raw)
                tmp = f.name
            hits = fp.search(db, tmp, top_k=3)
        except Exception as e:  # fail-soft: 单请求失败不拖垮服务
            self._json(500, {"ok": False, "error": f"识别失败: {e}"})
            return
        finally:
            if tmp:
                try:
                    os.unlink(tmp)  # 红线: 临时图即删
                except OSError:
                    pass
        matches = [{k: h[k] for k in
                    ("file", "family", "distance", "color_distance",
                     "matched", "exact", "ambiguous", "twins")}
                   for h in hits]
        self._json(200, {"ok": True, "count": len(matches),
                         "matches": matches})

    def log_message(self, fmt, *args):  # 精简日志
        sys.stdout.write(f"[{time.strftime('%H:%M:%S')}] "
                         f"{self.client_address[0]} {fmt % args}\n")
        sys.stdout.flush()


def main():
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"visual-search listening :{PORT} pkg={PKG_DIR} "
          f"db={_DB['path']}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
