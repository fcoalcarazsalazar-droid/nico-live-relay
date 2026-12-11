#!/usr/bin/env python3
"""Show en vivo SIN bombeo por pipes: cada segmento es un ffmpeg
directo archivo -> RTMP. Robusto contra el deadlock y el short-read
de rawvideo que tumbó a show.py (pipe_write/pipe_read, 0% CPU,
"Invalid buffer size, packet size 65536").

Flujo: apertura (clips en orden) -> loop de espera (stream_loop -1)
-> cuando llega un segmento a cola/, se mata el loop, se emite el
segmento y se vuelve al loop. Cada cambio implica una reconexión
RTMP breve (~1 s); YouTube la tolera y el live sigue.

Uso:
  show_direct.py --rtmp rtmp://a.rtmp.youtube.com/live2/<clave>
                 --apertura apertura-nico --cola cola
                 --loop loop-espera.mp4
  (para prueba local: --salida /tmp/out.mp4 en vez de --rtmp)

La clave va solo en argv; no se registra en ningún log.
"""
import argparse
import glob
import os
import signal
import subprocess
import sys
import time

BASE = os.path.dirname(os.path.abspath(__file__))
COLA = os.path.join(BASE, "cola")
APERTURA = os.path.join(BASE, "apertura-nico")
LOOP = os.path.join(BASE, "loop-espera.mp4")
W, H, FPS = 720, 1280, 30

stop = False
CUR = {"proc": None}


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def _sig(_s, _f):
    global stop
    stop = True
    p = CUR.get("proc")
    if p is not None and p.poll() is None:
        try:
            p.terminate()
        except Exception:
            pass


def ffmpeg_cmd(path, out, loop=False):
    cmd = ["ffmpeg", "-v", "error", "-re"]
    if loop:
        cmd += ["-stream_loop", "-1"]
    cmd += ["-i", path,
            "-map", "0:v", "-map", "0:a",
            "-c:v", "libx264", "-preset", "veryfast",
            "-tune", "zerolatency",
            "-b:v", "2500k", "-maxrate", "2500k", "-bufsize", "5000k",
            "-g", "60",
            "-c:a", "aac", "-b:a", "128k", "-ar", "44100"]
    if out.startswith("rtmp://"):
        cmd += ["-f", "flv", out]
    else:
        cmd += ["-f", "mp4", "-movflags", "+faststart", out]
    return cmd


def play(path, out, loop=False):
    """Corre un ffmpeg directo archivo -> RTMP (o archivo). Devuelve
    el proceso (para el loop, que corre en fondo) o None si terminó."""
    cmd = ffmpeg_cmd(path, out, loop)
    log(f"EMITIENDO: {os.path.basename(path)}"
        + (" (loop)" if loop else ""))
    p = subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
    CUR["proc"] = p
    return p


def wait_proc(p, poll_s=0.5):
    while not stop and p.poll() is None:
        time.sleep(poll_s)
    return p.poll()


def main():
    global stop, COLA, LOOP
    ap = argparse.ArgumentParser()
    ap.add_argument("--rtmp", default="", help="URL RTMP completa")
    ap.add_argument("--salida", default="", help="archivo local (prueba)")
    ap.add_argument("--apertura", default=APERTURA)
    ap.add_argument("--cola", default=COLA)
    ap.add_argument("--loop", default=LOOP)
    ap.add_argument("--max-segundos", type=int, default=0)
    a = ap.parse_args()
    out = a.rtmp or a.salida
    if not out:
        print("ERROR: falta --rtmp o --salida", file=sys.stderr)
        sys.exit(2)
    if a.cola:
        COLA = a.cola if os.path.isabs(a.cola) else os.path.join(BASE, a.cola)
    if a.loop:
        LOOP = a.loop if os.path.isabs(a.loop) else os.path.join(BASE, a.loop)
    signal.signal(signal.SIGTERM, _sig)
    signal.signal(signal.SIGINT, _sig)
    t0 = time.monotonic()
    log("SHOW EN VIVO (directo) — destino: "
        + ("RTMP (URL no se registra en el log)" if a.rtmp else "archivo"))

    # FASE 1 — APERTURA: clips en orden, sin interrupción.
    apert = sorted(glob.glob(os.path.join(a.apertura, "*.mp4")))
    for clip in apert:
        if stop:
            break
        p = play(clip, out)
        rc = wait_proc(p)
        if stop:
            break
        if rc not in (0, None):
            log(f"AVISO: {os.path.basename(clip)} terminó con rc={rc}")
        log(f"APERTURA TERMINADA: {os.path.basename(clip)}")
        if a.max_segundos and time.monotonic() - t0 >= a.max_segundos:
            log("Prueba completada.")
            return 0

    if a.salida:
        # Prueba local: con la apertura basta.
        log("Prueba completada.")
        return 0

    # FASE 2 — Q&A: loop de espera; segmentos de cola/ lo interrumpen.
    log("FASE Q&A: loop de espera activo.")
    while not stop:
        if a.max_segundos and time.monotonic() - t0 >= a.max_segundos:
            break
        lp = play(LOOP, out, loop=True)
        # Vigilar cola/ mientras el loop corre.
        seg = None
        while not stop and lp.poll() is None:
            if a.max_segundos and time.monotonic() - t0 >= a.max_segundos:
                break
            cands = sorted(glob.glob(os.path.join(COLA, "*.mp4")))
            if cands:
                seg = cands[0]
                break
            time.sleep(1.0)
        try:
            lp.terminate()
            lp.wait(timeout=5)
        except Exception:
            try:
                lp.kill()
            except Exception:
                pass
        if stop:
            break
        if a.max_segundos and time.monotonic() - t0 >= a.max_segundos:
            break
        if seg:
            log(f"SEGMENTO: {os.path.basename(seg)}")
            p = play(seg, out)
            wait_proc(p)
            if stop:
                break
            try:
                os.makedirs(os.path.join(COLA, "hecho"), exist_ok=True)
                os.rename(seg, os.path.join(COLA, "hecho",
                                            os.path.basename(seg)))
            except OSError:
                pass
            log(f"SEGMENTO TERMINADO: {os.path.basename(seg)}")
    log("Show terminado.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
