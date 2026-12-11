#!/usr/bin/env python3
"""Controlador del show en vivo (el "detrás de cámaras").

Estructura del live (decidida por Francisco 2026-12-10):
  1. APERTURA: clips de ejemplos de negocios reales en apertura/ (2-3,
     elegidos por el operador copiándolos desde banco/). Se emiten
     completos, sin interrupción: es el gancho mientras se junta la gente.
  2. Q&A EN VIVO: loop de espera + segmentos de respuesta que aparecen en
     cola/ (render_respuesta.py), en orden. Sin comentarios, el loop sigue.
  3. CIERRE: el operador copia cierre.mp4 a cola/zz-cierre.mp4; se emite
     al final de la cola y luego se para el show con Ctrl+C.

Un solo proceso ffmpeg codifica hacia RTMP (o a archivo local para
pruebas). El video y el audio se bombean por pipes SEPARADOS con hilos
separados: con un solo hilo el flujo se bloqueaba (el encoder esperaba
audio mientras el bombeo esperaba a que leyera video). Cada hilo sigue
el mismo reloj (30 fps), así que audio y video van sincronizados.

Uso:
  ./transmitir.sh --rtmp rtmp://a.rtmp.youtube.com/live2 --key XXXX
  ./transmitir.sh --probar 30        # prueba local de 30 s a prueba-local.mp4
  python3 show.py --salida x.mp4 --max-segundos 30 --apertura /tmp/vacia
  python3 show.py --relay https://relay/live --relay-token T
       --apertura apertura-nico      # vía relay HLS (red bloquea RTMP)

Parámetros: 720x1280, 30 fps, H.264 2500k + AAC 128k.
"""
import argparse, glob, os, signal, subprocess, sys, threading, time

BASE = os.path.dirname(os.path.abspath(__file__))
COLA = os.path.join(BASE, "cola")
APERTURA = os.path.join(BASE, "apertura")
LOOP = os.path.join(BASE, "loop-espera.mp4")
W, H, FPS = 720, 1280, 30
FRAME_BYTES = W * H * 3 // 2
AUDIO_PER_FRAME = 44100 // FPS * 2 * 2  # 1470 muestras estéreo s16le
SILENCE = b"\x00" * AUDIO_PER_FRAME
APERTURA_HECHOS = set()

stop = False


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def read_exact(fd, n):
    buf = b""
    while len(buf) < n:
        try:
            chunk = os.read(fd, n - len(buf))
        except OSError:
            return None
        if not chunk:
            return buf if buf else None
        buf += chunk
    return buf


class Source:
    """Fuente actual de video+audio (un decoder ffmpeg). El hilo de video
    es el dueño de los cambios; el hilo de audio sigue la generación."""

    def __init__(self):
        self.lock = threading.Lock()
        self.gen = 0
        self.proc = None
        self.v_r = None
        self.a_r = None
        self.nombre = "ninguna"

    def set(self, proc, v_r, a_r, nombre):
        with self.lock:
            self.proc, self.v_r, self.a_r, self.nombre = proc, v_r, a_r, nombre
            self.gen += 1
            return self.gen

    def get(self):
        with self.lock:
            return self.gen, self.proc, self.v_r, self.a_r, self.nombre


SRC = Source()


def start_decoder(path, loop):
    v_r, v_w = os.pipe()
    a_r, a_w = os.pipe()
    cmd = ["ffmpeg", "-v", "error"]
    if loop:
        cmd += ["-stream_loop", "-1"]
    cmd += ["-i", path,
            "-map", "0:v", "-f", "rawvideo", "-pix_fmt", "yuv420p",
            "-r", str(FPS), f"pipe:{v_w}",
            "-map", "0:a", "-f", "s16le", "-ar", "44100", "-ac", "2",
            f"pipe:{a_w}"]
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                            stderr=open(os.path.join(BASE, "decoder-ffmpeg.log"),
                                        "ab"),
                            pass_fds=(v_w, a_w))
    os.close(v_w)
    os.close(a_w)
    return proc, v_r, a_r


def stop_decoder(proc, v_r, a_r):
    try:
        proc.terminate()
        proc.wait(timeout=3)
    except Exception:
        try:
            proc.kill()
            proc.wait(timeout=3)
        except Exception:
            pass
    for fd in (v_r, a_r):
        try:
            os.close(fd)
        except OSError:
            pass


def start_encoder(rtmp=None, outfile=None, relay=None, relay_token="",
                  hls_dir=None):
    a_r, a_w = os.pipe()
    # OJO: el hijo LEE audio del extremo de LECTURA (a_r); el padre
    # escribe en a_w.
    cmd = ["ffmpeg", "-v", "error",
           "-f", "rawvideo", "-pix_fmt", "yuv420p", "-s", f"{W}x{H}",
           "-r", str(FPS), "-i", "pipe:0",
           "-f", "s16le", "-ar", "44100", "-ac", "2", "-i", f"pipe:{a_r}",
           "-map", "0:v", "-map", "1:a",
           "-c:v", "libx264", "-preset", "veryfast", "-tune", "zerolatency",
           "-b:v", "2500k", "-maxrate", "2500k", "-bufsize", "5000k",
           "-g", "60", "-c:a", "aac", "-b:a", "128k", "-ar", "44100"]
    if hls_dir:
        # HLS a archivos LOCALES (sin red): un subidor aparte (upload-hls.py,
        # con urllib/curl, que sí pasan el proxy) los manda al relay.
        # Se usa cuando el PUT HTTP directo de ffmpeg se cuelga o va
        # lentísimo por el proxy MITM (visto 2026-12-11: 29 segmentos en
        # 13 min). delete_segments limpia los viejos en local.
        os.makedirs(hls_dir, exist_ok=True)
        cmd += ["-f", "hls", "-hls_time", "2", "-hls_list_size", "8",
                "-hls_flags", "delete_segments",
                os.path.join(hls_dir, "stream.m3u8")]
    elif relay:
        # HLS por HTTP PUT al relay (pasa el proxy: es HTTP plano).
        # Segmentos de 2 s; el relay lee stream.m3u8 y reenvía a YouTube.
        cmd += ["-f", "hls", "-hls_time", "2", "-hls_list_size", "8",
                "-hls_flags", "delete_segments",
                "-method", "PUT"]
        if relay_token:
            cmd += ["-headers", f"X-Relay-Token: {relay_token}\r\n"]
        cmd += [relay.rstrip("/") + "/stream.m3u8"]
    elif rtmp:
        cmd += ["-f", "flv", rtmp]
    else:
        cmd += ["-f", "mp4", "-movflags", "+faststart", outfile]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                            stdout=subprocess.DEVNULL,
                            stderr=open(os.path.join(BASE, "encoder-ffmpeg.log"),
                                        "ab"),
                            pass_fds=(a_r,))
    os.close(a_r)
    return proc, a_w


def pick_segment():
    """Primer archivo de cola/ (render_respuesta.py lo deposita con
    rename atómico, así que lo que aparece ya está completo)."""
    cands = sorted(glob.glob(os.path.join(COLA, "*.mp4")))
    return cands[0] if cands else None


def play_file(path, loop, nombre, t0, frame_counter, enc_proc, enc_audio_w,
              max_frames):
    """Reproduce un archivo completo como fuente actual. Lo usa el hilo
    de video; el hilo de audio sigue la generación. Devuelve True si se
    reprodujo entero, False si hubo que parar (stop / max_frames /
    encoder muerto)."""
    proc, v_r, a_r = start_decoder(path, loop)
    SRC.set(proc, v_r, a_r, nombre)
    ok = True
    try:
        while not stop:
            if max_frames and frame_counter[0] >= max_frames:
                ok = False
                break
            fb = read_exact(v_r, FRAME_BYTES)
            if fb is None:
                break
            try:
                enc_proc.stdin.write(fb)
            except (BrokenPipeError, OSError):
                return False
            frame_counter[0] += 1
            target = t0 + frame_counter[0] / FPS
            dt = target - time.monotonic()
            if dt > 0:
                time.sleep(dt)
    finally:
        stop_decoder(proc, v_r, a_r)
    return ok


def audio_thread(enc_audio_w, t0, max_frames):
    """Bombea el audio de la fuente actual, al mismo reloj que el video.

    NUNCA se bloquea esperando audio del decoder: si no hay datos
    listos en ~50 ms, manda silencio. Si se bloqueara, el encoder se
    queda esperando audio, deja de leer video, el hilo de video se
    bloquea escribiendo, el decoder se bloquea y todo se para
    (deadlock visto en el Codespace 11-dic 10:57: show.py en
    pipe_write, encoder en pipe_read, decoder en futex, 0% CPU)."""
    import select
    n = 0
    gen = -1
    a_r = None
    while not stop:
        if max_frames and n >= max_frames:
            return
        g, _proc, _v, cur_a, _nombre = SRC.get()
        if g != gen:
            gen, a_r = g, cur_a
        if a_r is None:
            time.sleep(0.05)
            continue
        r, _, _ = select.select([a_r], [], [], 0.05)
        if not r:
            # Sin audio listo (decoder atorado o cambio de fuente):
            # silencio para que el encoder no se pare esperando audio.
            try:
                os.write(enc_audio_w, SILENCE)
            except OSError:
                return
            n += 1
            target = t0 + n / FPS
            dt = target - time.monotonic()
            if dt > 0:
                time.sleep(dt)
            continue
        ab = read_exact(a_r, AUDIO_PER_FRAME)
        if ab is None:
            # fin de la fuente (cambio en curso): silencio hasta la nueva
            ab = SILENCE
            time.sleep(1 / FPS)
            n += 1
            continue
        ab = (ab + SILENCE)[:AUDIO_PER_FRAME]
        try:
            os.write(enc_audio_w, ab)
        except OSError:
            return
        n += 1
        target = t0 + n / FPS
        dt = target - time.monotonic()
        if dt > 0:
            time.sleep(dt)


def run_show(enc_proc, enc_audio_w, max_frames, apertura_dir):
    """Hilo principal = hilo de video. Devuelve nº de frames enviados."""
    t0 = time.monotonic()
    frame_counter = [0]
    at = threading.Thread(target=audio_thread,
                          args=(enc_audio_w, t0, max_frames), daemon=True)
    at.start()

    # FASE 1 — APERTURA: ejemplos de negocios, sin interrupción.
    # (Si el encoder se cae y se reconecta, no se repiten los ya emitidos.)
    apert = sorted(glob.glob(os.path.join(apertura_dir, "*.mp4")))
    for clip in apert:
        if stop or (max_frames and frame_counter[0] >= max_frames):
            break
        if clip in APERTURA_HECHOS:
            continue
        log(f"APERTURA: {os.path.basename(clip)}")
        if not play_file(clip, False, os.path.basename(clip), t0,
                         frame_counter, enc_proc, enc_audio_w, max_frames):
            return frame_counter[0]
        APERTURA_HECHOS.add(clip)
        log(f"APERTURA TERMINADA: {os.path.basename(clip)}")

    # FASE 2 — Q&A: loop de espera + respuestas de cola/ en orden.
    # El loop se lee aquí mismo (no vía play_file) para poder revisar
    # cola/ cada 15 frames e interrumpirlo con un segmento.
    log("FASE Q&A: loop de espera activo.")
    proc, v_r, a_r = start_decoder(LOOP, True)
    SRC.set(proc, v_r, a_r, "loop-espera")
    try:
        while not stop and (not max_frames or frame_counter[0] < max_frames):
            if frame_counter[0] % 15 == 0:
                seg = pick_segment()
                if seg:
                    stop_decoder(proc, v_r, a_r)
                    log(f"SEGMENTO: {os.path.basename(seg)}")
                    if not play_file(seg, False, os.path.basename(seg), t0,
                                     frame_counter, enc_proc, enc_audio_w,
                                     max_frames):
                        return frame_counter[0]
                    try:
                        os.makedirs(os.path.join(COLA, "hecho"), exist_ok=True)
                        os.rename(seg, os.path.join(COLA, "hecho",
                                                    os.path.basename(seg)))
                    except OSError:
                        pass
                    log(f"SEGMENTO TERMINADO: {os.path.basename(seg)}")
                    proc, v_r, a_r = start_decoder(LOOP, True)
                    SRC.set(proc, v_r, a_r, "loop-espera")
                    continue
            fb = read_exact(v_r, FRAME_BYTES)
            if fb is None:  # el loop no debería acabarse; reiniciarlo
                stop_decoder(proc, v_r, a_r)
                proc, v_r, a_r = start_decoder(LOOP, True)
                SRC.set(proc, v_r, a_r, "loop-espera")
                continue
            try:
                enc_proc.stdin.write(fb)
            except (BrokenPipeError, OSError):
                return frame_counter[0]
            frame_counter[0] += 1
            target = t0 + frame_counter[0] / FPS
            dt = target - time.monotonic()
            if dt > 0:
                time.sleep(dt)
    finally:
        stop_decoder(proc, v_r, a_r)
    return frame_counter[0]


def main():
    global stop, COLA, LOOP
    ap = argparse.ArgumentParser()
    ap.add_argument("--rtmp-url", default="")
    ap.add_argument("--key", default="")
    ap.add_argument("--rtmp", default="", help="URL RTMP completa (con clave)")
    ap.add_argument("--relay", default="",
                    help="Base URL del relay HLS (ej. "
                    "https://codespace-8000.app.github.dev/live); "
                    "en vez de RTMP, el encoder emite HLS por HTTP PUT "
                    "al relay, que reenvía a YouTube por RTMP. Se usa "
                    "cuando la red local bloquea RTMP/RTMPS "
                    "(ver NOTA-RED-RTMP.md).")
    ap.add_argument("--relay-token", default="",
                    help="Token X-Relay-Token para el relay "
                    "(o variable de entorno RELAY_TOKEN)")
    ap.add_argument("--hls-dir", default="",
                    help="Directorio LOCAL donde el encoder escribe HLS "
                    "(stream.m3u8 + segmentos). Úsalo con upload-hls.py "
                    "para subir al relay; evita el PUT HTTP de ffmpeg, "
                    "que se cuelga por el proxy.")
    ap.add_argument("--loop", default="",
                    help="Loop de espera (mp4 vertical 720x1280). Por "
                    "defecto loop-espera.mp4. Cámbialo por show "
                    "(Nico: loop-espera.mp4, Emprender: "
                    "loop-espera-emprender.mp4) para reusar el mismo "
                    "show en varios canales.")
    ap.add_argument("--salida", default="", help="archivo local (prueba)")
    ap.add_argument("--max-segundos", type=int, default=0)
    ap.add_argument("--cola", default=COLA)
    ap.add_argument("--apertura", default=APERTURA)
    a = ap.parse_args()

    if a.hls_dir:
        target = a.hls_dir
        mode = "HLS_DIR"
    elif a.relay:
        target = a.relay
        mode = "RELAY"
    elif a.rtmp:
        target = a.rtmp
        mode = "RTMP"
    elif a.rtmp_url and a.key:
        target = a.rtmp_url.rstrip("/") + "/" + a.key
        mode = "RTMP"
    elif a.salida:
        target = a.salida
        mode = "ARCHIVO"
    else:
        print("ERROR: falta --relay (URL del relay) o --rtmp (URL "
              "completa) o --rtmp-url + --key, o --salida para prueba "
              "local", file=sys.stderr)
        sys.exit(2)

    if not os.path.exists(LOOP):
        print(f"ERROR: falta {LOOP} (corre build_visuales.py)",
              file=sys.stderr)
        sys.exit(2)
    if a.loop:
        LOOP = a.loop if os.path.isabs(a.loop) else os.path.join(BASE, a.loop)
        if not os.path.exists(LOOP):
            print(f"ERROR: falta el loop {LOOP}", file=sys.stderr)
            sys.exit(2)
    os.makedirs(a.cola, exist_ok=True)
    COLA = a.cola
    os.makedirs(a.apertura, exist_ok=True)
    max_frames = a.max_segundos * FPS if a.max_segundos else 0

    def on_signal(sig, frm):
        global stop
        stop = True
        log("Parando (señal recibida)...")
    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGTERM, on_signal)

    log(f"SHOW EN VIVO — destino: {mode} (URL no se registra en el log)")
    log("Apertura con ejemplos, luego Q&A con cálculos en vivo.")
    intentos = 0
    total = 0
    while not stop:
        enc, enc_audio_w = start_encoder(
            rtmp=target if mode == "RTMP" else None,
            outfile=target if mode == "ARCHIVO" else None,
            relay=target if mode == "RELAY" else None,
            relay_token=a.relay_token or os.environ.get("RELAY_TOKEN", ""),
            hls_dir=target if mode == "HLS_DIR" else None)
        log("Encoder arrancado.")
        try:
            n = run_show(enc, enc_audio_w,
                         max_frames - total if max_frames else 0, a.apertura)
        except Exception as e:
            log(f"ERROR en show: {e}")
            n = 0
        total += n
        try:
            enc.stdin.close()
        except Exception:
            pass
        try:
            os.close(enc_audio_w)
        except OSError:
            pass
        try:
            enc.wait(timeout=10)
        except Exception:
            enc.kill()
        if max_frames and total >= max_frames:
            log(f"Prueba completada: {total} frames ({total / FPS:.1f} s).")
            break
        if stop:
            break
        intentos += 1
        if intentos > 5:
            log("ERROR: el encoder murió 5 veces seguidas. Me rindo.")
            sys.exit(1)
        log(f"Encoder terminado (intento {intentos}/5). Reconectando en 3 s...")
        time.sleep(3)
    log("Show terminado.")


if __name__ == "__main__":
    main()
