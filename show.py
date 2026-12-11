#!/usr/bin/env python3
"""Show en vivo DUAL (vertical + horizontal) SIN bombeo por pipes.

Cada segmento es un ffmpeg directo archivo -> RTMP. Sin pipes, sin
deadlock, sin short-read de rawvideo (fallos que tumbaron a show.py
con pipes).

- --rtmp  : URL RTMP de la emisión VERTICAL (720x1280, la principal).
- --rtmp2 : URL RTMP de la emisión HORIZONTAL (1280x720, con barras,
  requerida por YouTube para habilitar el botón "Emitir").
  Si no se pasa --rtmp2, solo se emite la vertical.

Flujo: apertura (clips en orden) -> loop de espera (stream_loop -1)
-> cuando llega un segmento a cola/, se mata el loop, se emite el
segmento en AMBAS emisiones a la vez y se vuelve al loop. Cada cambio
implica una reconexión RTMP breve (~1 s); YouTube la tolera.

Uso:
  show.py --rtmp rtmp://a.rtmp.youtube.com/live2/<clave-vertical>
          --rtmp2 rtmp://a.rtmp.youtube.com/live2/<clave-horizontal>
          --apertura apertura-nico --cola cola --loop loop-espera.mp4
  (para prueba local: --salida /tmp/out.mp4 en vez de --rtmp)

Las claves van solo en argv; no se registran en ningún log.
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

stop = False
CUR = {"procs": []}


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def _sig(_s, _f):
    global stop
    stop = True
    for p in CUR.get("procs", []):
        if p is not None and p.poll() is None:
            try:
                p.terminate()
            except Exception:
                pass


def ffmpeg_cmd(path, out, loop=False, horizontal=False):
    cmd = ["ffmpeg", "-v", "error", "-re"]
    if loop:
        cmd += ["-stream_loop", "-1"]
    cmd += ["-i", path,
            "-map", "0:v", "-map", "0:a",
            "-c:v", "libx264", "-preset", "veryfast",
            "-tune", "zerolatency"]
    if horizontal:
        # El video es vertical (720x1280); la emisión horizontal de
        # YouTube necesita 1280x720 con barras laterales.
        cmd += ["-vf", "scale=405:720,pad=1280:720:(ow-iw)/2:(oh-ih)/2"]
    cmd += ["-b:v", "2500k", "-maxrate", "2500k", "-bufsize", "5000k",
            "-g", "60",
            "-c:a", "aac", "-b:a", "128k", "-ar", "44100"]
    if out.startswith("rtmp://"):
        cmd += ["-f", "flv", out]
    else:
        cmd += ["-f", "mp4", "-movflags", "+faststart", out]
    return cmd


def play(path, out, out2=None, loop=False):
    """Emite un clip. Devuelve la lista de procesos ffmpeg (1 o 2).
    out  = vertical (720x1280). out2 = horizontal (1280x720) si se da."""
    procs = []
    log(f"EMITIENDO: {os.path.basename(path)}"
        + (" (loop)" if loop else "")
        + (" [vertical+horizontal]" if out2 else " [vertical]"))
    p = subprocess.Popen(ffmpeg_cmd(path, out, loop, horizontal=False),
                         stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
    procs.append(p)
    if out2:
        p2 = subprocess.Popen(ffmpeg_cmd(path, out2, loop, horizontal=True),
                              stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL)
        procs.append(p2)
    CUR["procs"] = procs
    return procs


def wait_procs(procs, poll_s=0.5):
    """Espera a que terminen todos los procesos (o a stop)."""
    while not stop:
        if all(p.poll() is not None for p in procs):
            break
        time.sleep(poll_s)
    return [p.poll() for p in procs]


def stop_procs(procs):
    for p in procs:
        if p is not None and p.poll() is None:
            try:
                p.terminate()
            except Exception:
                pass
    for p in procs:
        try:
            p.wait(timeout=5)
        except Exception:
            try:
                p.kill()
            except Exception:
                pass


def main():
    global stop, COLA, LOOP
    ap = argparse.ArgumentParser()
    ap.add_argument("--rtmp", default="", help="URL RTMP vertical")
    ap.add_argument("--rtmp2", default="", help="URL RTMP horizontal")
    ap.add_argument("--salida", default="", help="archivo local (prueba)")
    ap.add_argument("--apertura", default=APERTURA)
    ap.add_argument("--cola", default=COLA)
    ap.add_argument("--loop", default=LOOP)
    ap.add_argument("--max-segundos", type=int, default=0)
    a = ap.parse_args()
    out = a.rtmp or a.salida
    out2 = a.rtmp2 if a.rtmp else None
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
    log("SHOW EN VIVO (directo"
        + (" dual" if out2 else "")
        + ") — destino: "
        + ("RTMP (URL no se registra en el log)" if a.rtmp else "archivo"))

    # FASE 1 — APERTURA: clips en orden, sin interrupción.
    apert = sorted(glob.glob(os.path.join(a.apertura, "*.mp4")))
    for clip in apert:
        if stop:
            break
        procs = play(clip, out, out2)
        wait_procs(procs)
        if stop:
            break
        log(f"APERTURA TERMINADA: {os.path.basename(clip)}")
        if a.max_segundos and time.monotonic() - t0 >= a.max_segundos:
            log("Prueba completada.")
            return 0

    if a.salida:
        log("Prueba completada.")
        return 0

    # FASE 2 — Q&A: loop de espera; segmentos de cola/ lo interrumpen.
    log("FASE Q&A: loop de espera activo.")
    while not stop:
        if a.max_segundos and time.monotonic() - t0 >= a.max_segundos:
            break
        lps = play(LOOP, out, out2, loop=True)
        # Vigilar cola/ mientras el loop corre.
        seg = None
        while not stop and all(p.poll() is None for p in lps):
            if a.max_segundos and time.monotonic() - t0 >= a.max_segundos:
                break
            cands = sorted(glob.glob(os.path.join(COLA, "*.mp4")))
            if cands:
                seg = cands[0]
                break
            time.sleep(1.0)
        stop_procs(lps)
        if stop:
            break
        if a.max_segundos and time.monotonic() - t0 >= a.max_segundos:
            break
        if seg:
            log(f"SEGMENTO: {os.path.basename(seg)}")
            procs = play(seg, out, out2)
            wait_procs(procs)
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
