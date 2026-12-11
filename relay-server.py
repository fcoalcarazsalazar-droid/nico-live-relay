#!/usr/bin/env python3
"""Relay HLS -> RTMP para el live de Nico (corre en el Codespace).

La VM de Muse no puede emitir RTMP a YouTube (su proxy MITM corta los
bytes RTMP). La VM emite HLS por HTTP PUT a este servidor (eso sí pasa
el proxy) y este servidor reenvía a YouTube por RTMP (aquí la salida
es directa, sin proxy).

Uso:
    python3 relay-server.py [--port 8000] [--dir live] [--token TOKEN]
    # en otra terminal (o en background):
    STREAM_KEY=<clave-vertical> ./relay-ffmpeg.sh
    # o directo:
    ffmpeg -re -i http://127.0.0.1:8000/live/stream.m3u8 \\
           -c copy -f flv rtmp://a.rtmp.youtube.com/live2/$STREAM_KEY

Endpoints:
    PUT /live/<archivo>   (header X-Relay-Token, guarda el segmento o
                           la playlist; borra segmentos viejos de HLS)
    GET /live/<archivo>   sirve playlist y segmentos (para el ffmpeg
                           local y para depurar)
    POST /live/start      (header X-Relay-Token, body JSON
                           {"stream_key": "...", "rtmp_url": "..."}:
                           arranca el ffmpeg que reenvía a YouTube)
    POST /live/stop       (header X-Relay-Token: para el reenvío)
    GET /live/status      (header X-Relay-Token: estado del reenvío y
                           nº de segmentos recibidos)
    POST /show/start      (header X-Relay-Token, body JSON
                           {"stream_key": "...", "rtmp_url": "...",
                            "apertura": "apertura-nico", "cola": "cola",
                            "loop": "loop-espera.mp4"}:
                           arranca show.py EN el Codespace, que emite
                           RTMP directo a YouTube)
    POST /show/stop       (header X-Relay-Token: para el show)
    GET /show/status      (header X-Relay-Token: estado del show y
                           últimas líneas de su log)

La clave de YouTube NUNCA se escribe en un archivo: llega por el
POST /live/start o /show/start (HTTPS) y solo vive en el argv del
proceso que emite.
"""
import argparse
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlparse

TOKEN = os.environ.get("RELAY_TOKEN", "")
PORT = 8000
FORWARD = {"proc": None, "key": "", "rtmp_url": ""}
# Show completo corriendo EN el Codespace (opción 1): show.py emite
# RTMP directo a YouTube (aquí la salida es directa, sin proxy).
# La clave llega por POST /show/start y solo vive en el argv del show.
SHOW = {"proc": None}
SHOW_DIR = os.path.dirname(os.path.abspath(__file__))


def forward_status():
    p = FORWARD["proc"]
    if p is None:
        return "stopped"
    return "running" if p.poll() is None else "exited"


def start_forward(rtmp_url, stream_key):
    """Arranca ffmpeg: lee la playlist HLS local y la reenvía por RTMP
    a YouTube. La clave va solo en el argv del proceso (no se registra
    en ningún log ni archivo)."""
    if FORWARD["proc"] is not None and FORWARD["proc"].poll() is None:
        return False
    url = rtmp_url.rstrip("/") + "/" + stream_key
    cmd = ["ffmpeg", "-v", "error", "-re",
           "-i", "http://127.0.0.1:%d/live/stream.m3u8" % PORT,
           "-c", "copy", "-f", "flv", url]
    FORWARD["proc"] = subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL)
    FORWARD["rtmp_url"] = rtmp_url
    return True


def stop_forward():
    p = FORWARD["proc"]
    if p is None:
        return False
    try:
        p.terminate()
        p.wait(timeout=5)
    except Exception:
        try:
            p.kill()
        except Exception:
            pass
    FORWARD["proc"] = None
    return True


def show_status():
    p = SHOW["proc"]
    if p is None:
        return "stopped"
    return "running" if p.poll() is None else "exited"


def show_log_tail(n=15):
    try:
        with open(os.path.join(SHOW_DIR, "show.log")) as f:
            lines = f.read().splitlines()
        return lines[-n:]
    except Exception:
        return []


def start_show(rtmp_url, stream_key, apertura="apertura-nico",
               cola="cola", loop="loop-espera.mp4", stream_key_h=None):
    """Arranca show.py en el Codespace: emite RTMP directo a YouTube.
    La clave va solo en el argv (show.py no la registra en su log).
    El show es reutilizable: cambia apertura/cola/loop por show
    (Nico vs Emprender) y rtmp_url/key por destino (YouTube vs TikTok
    cuando cumpla requisitos). stream_key_h (opcional) es la clave
    HORIZONTAL (Default): YouTube exige datos en la emisión horizontal
    para habilitar "Emitir"; la vertical sola no basta."""
    if SHOW["proc"] is not None and SHOW["proc"].poll() is None:
        return False
    url = rtmp_url.rstrip("/") + "/" + stream_key
    ap = apertura if os.path.isabs(apertura) else os.path.join(SHOW_DIR, apertura)
    co = cola if os.path.isabs(cola) else os.path.join(SHOW_DIR, cola)
    lo = loop if os.path.isabs(loop) else os.path.join(SHOW_DIR, loop)
    logf = open(os.path.join(SHOW_DIR, "show.log"), "ab")
    cmd = ["python3", os.path.join(SHOW_DIR, "show.py"),
           "--rtmp", url, "--apertura", ap, "--cola", co, "--loop", lo]
    if stream_key_h:
        url2 = rtmp_url.rstrip("/") + "/" + stream_key_h
        cmd += ["--rtmp2", url2]
    SHOW["proc"] = subprocess.Popen(cmd, stdout=logf, stderr=logf,
                                    cwd=SHOW_DIR)
    return True


def stop_show():
    p = SHOW["proc"]
    if p is None:
        return False
    try:
        p.terminate()
        p.wait(timeout=10)
    except Exception:
        try:
            p.kill()
        except Exception:
            pass
    SHOW["proc"] = None
    return True


class Relay(BaseHTTPRequestHandler):
    base_dir = "live"
    protocol_version = "HTTP/1.1"  # keep-alive: ffmpeg reusa la conexión

    def log_message(self, fmt, *args):  # log corto a stderr
        sys.stderr.write("[relay] " + fmt % args + "\n")

    def _read_body(self):
        """Lee el cuerpo: Content-Length o chunked (ffmpeg HLS por PUT
        manda los segmentos en chunked porque no conoce el tamaño)."""
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in te:
            body = b""
            while True:
                line = self.rfile.readline(65536).strip()
                try:
                    n = int(line.split(b";")[0], 16)
                except ValueError:
                    break
                if n == 0:
                    while True:
                        t = self.rfile.readline(65536)
                        if t in (b"\r\n", b"\n", b""):
                            break
                    break
                body += self.rfile.read(n)
                self.rfile.read(2)  # CRLF tras el chunk
            return body
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length else b""

    def _path(self):
        p = unquote(urlparse(self.path).path)
        if not p.startswith("/live/"):
            return None
        name = os.path.basename(p)
        if not name or name in (".", "..") or "/" in name:
            return None
        return os.path.join(self.base_dir, name)

    def _check_token(self):
        if not TOKEN:
            return True
        return self.headers.get("X-Relay-Token") == TOKEN

    def do_PUT(self):
        path = self._path()
        if path is None:
            self.send_response(404)
            self.end_headers()
            return
        if not self._check_token():
            self.send_response(403)
            self.end_headers()
            return
        os.makedirs(self.base_dir, exist_ok=True)
        data = self._read_body()
        tmp = path + ".tmp"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
        self.send_response(200)
        self.end_headers()

    def _json(self, code, obj):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        p = unquote(urlparse(self.path).path)
        if p not in ("/live/start", "/live/stop",
                     "/show/start", "/show/stop"):
            self.send_response(404)
            self.end_headers()
            return
        if not self._check_token():
            self.send_response(403)
            self.end_headers()
            return
        if p == "/live/stop":
            self._json(200, {"stopped": stop_forward(),
                             "forward": forward_status()})
            return
        if p == "/show/stop":
            self._json(200, {"stopped": stop_show(),
                             "show": show_status()})
            return
        try:
            body = json.loads(self._read_body() or b"{}")
        except Exception:
            self._json(400, {"error": "json inválido"})
            return
        key = (body.get("stream_key") or "").strip()
        rtmp_url = (body.get("rtmp_url") or
                    "rtmp://a.rtmp.youtube.com/live2").strip()
        if not key:
            self._json(400, {"error": "falta stream_key"})
            return
        if p == "/show/start":
            ap = (body.get("apertura") or "apertura-nico").strip()
            co = (body.get("cola") or "cola").strip()
            lo = (body.get("loop") or "loop-espera.mp4").strip()
            key_h = (body.get("stream_key_h") or "").strip() or None
            ok = start_show(rtmp_url, key, ap, co, lo, key_h)
            self._json(200, {"started": ok, "show": show_status(),
                             "log": show_log_tail(5)})
            return
        ok = start_forward(rtmp_url, key)
        self._json(200, {"started": ok, "forward": forward_status()})

    def do_GET(self):
        p = unquote(urlparse(self.path).path)
        if p == "/live/status":
            if not self._check_token():
                self.send_response(403)
                self.end_headers()
                return
            n = len([f for f in os.listdir(self.base_dir)
                     if f.endswith(".ts")]) if os.path.isdir(self.base_dir) \
                else 0
            self._json(200, {"forward": forward_status(),
                             "segments": n})
            return
        if p == "/show/status":
            if not self._check_token():
                self.send_response(403)
                self.end_headers()
                return
            self._json(200, {"show": show_status(),
                             "log": show_log_tail(15)})
            return
        path = self._path()
        if path is None or not os.path.isfile(path):
            self.send_response(404)
            self.end_headers()
            return
        ctype = "application/vnd.apple.mpegurl" if path.endswith(".m3u8") \
            else "video/MP2T"
        with open(path, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--dir", default="live")
    ap.add_argument("--token", default="")
    args = ap.parse_args()
    global TOKEN, PORT
    TOKEN = args.token or TOKEN
    PORT = args.port
    Relay.base_dir = args.dir
    os.makedirs(args.dir, exist_ok=True)
    srv = ThreadingHTTPServer(("0.0.0.0", args.port), Relay)
    print(f"[relay] escuchando en :{args.port}, dir={args.dir}, "
          f"token={'sí' if TOKEN else 'NO (abierto)'}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
