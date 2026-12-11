#!/usr/bin/env python3
"""
Emprender en vivo — host de IA en tiempo real para YouTube Live.

Un solo programa en una sola máquina que:
  1. Lee el chat en vivo de YouTube (chat_directo.py, sin API key; pytchat se
     rompió el 2026-12-11 porque YouTube redirige su agente antiguo).
  2. Genera una respuesta corta con Gemini (Google AI Studio, plan gratis).
  3. La dice con Edge TTS, voz es-MX-JorgeNeural (gratis, sin key).
  4. La transmite a YouTube por RTMP con FFmpeg (imagen fija + audio en vivo),
     en vertical y horizontal a la vez.

No renderiza archivos de video ni mueve nada entre máquinas: el audio se
inyecta en vivo al FFmpeg que ya está transmitiendo.

Uso:
  GEMINI_API_KEY=... YT_KEY_V=... YT_KEY_H=... python3 emprender_live.py --video v9bC1-b8ERo

  --video      ID del video/en vivo de YouTube (el chat que se lee).
  --fondo      Imagen fija de fondo (720x1280). Default: fondo-emprender.png
  --rtmp       URL base RTMP de YouTube. Default: rtmp://a.rtmp.youtube.com/live2
  --solo-vertical  Emite solo el feed vertical (para pruebas).
  --sin-stream     No emite a YouTube; solo genera audio local (prueba de pipeline).

Las claves (GEMINI_API_KEY, YT_KEY_V, YT_KEY_H) se pasan por variables de
entorno, nunca se escriben en el código ni en archivos.
"""

import argparse
import asyncio
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import urllib.request

import edge_tts

from chat_directo import ChatDirecto

SAMPLE_RATE = 44100
CHUNK = 8192  # bytes por escritura (~93 ms de audio mono 16-bit a 44.1k)
SILENCE_CHUNK = b"\x00" * CHUNK

VOICE = "es-MX-JorgeNeural"
# Gemini gratis (Google AI Studio). Modelo rápido y barato en tokens.
# Nota 2026-12-11: gemini-2.0-flash y gemini-2.5-flash dan 404 con la clave
# "nico-live" (ya no disponibles para usuarios nuevos); gemini-3.5-flash-lite
# es el que sí responde con esta clave.
GEMINI_MODEL = "gemini-3.5-flash-lite"
GEMINI_URL = ("https://generativelanguage.googleapis.com/v1beta/models/"
              f"{GEMINI_MODEL}:generateContent")

SYSTEM_PROMPT = (
    "Eres el maestro de 'Emprender desde cero en México', un en vivo de YouTube "
    "donde le calculas el precio a la gente en vivo. Hablas en español mexicano "
    "claro y tranquilo, como un maestro paciente que explica con números, sin "
    "prisa y sin sermones. "
    "Habla como una persona real, no como un robot: frases de largo variado, "
    "alguna pausa natural con comas, y un tono cercano, como si le explicaras "
    "a un amigo en su cocina, no como si leyeras un manual. "
    "Tu fórmula es: precio = costo ÷ (1 − comisión − ganancia). "
    "Cuando alguien te dice su producto y su costo, hazle la cuenta en voz alta, "
    "paso a paso, en 2 o 3 frases cortas, y dile cuánto le queda por venta. "
    "Si no te dan comisión o ganancia, dilo claro como SUPUESTO (por ejemplo: "
    "'suponiendo comisión cero y ganancia 30%'). "
    "Ejemplo que sí conoces: un tamal cuesta $11 hacerlo (masa 3, hoja 1, relleno 4, "
    "gas 2, empaque 1); directo con ganancia 30% sale a $15.71, redondeado $16; "
    "si lo vende en $20 le quedan $9 por tamal. "
    "Cifras reales que sí conoces: la cafetería Pausa Bendita por Didi vendió "
    "$7,199 en 30 días, 61 pedidos, $118 por pedido, calificación 4.8, 3ª de 41 "
    "tiendas en ganancias; por café quedan $13–$16 (20–25%). "
    "NUNCA inventes cifras de un negocio que no conoces: si no te dan los números, "
    "pídelos ('dime tu producto y cuánto te cuesta hacerlo'). NUNCA prometas "
    "ganancias ni digas cuánto va a ganar alguien seguro. No des asesoría fiscal, "
    "legal ni médica detallada; eso es tema de contador o abogado. "
    "No uses groserías. No inventes datos. Nunca finjas ser Francisco ni una persona real."
)

# Voz: Jorge (Edge TTS), texto plano. Sin SSML (leía las etiquetas en voz alta).

# Frases espontáneas para que el en vivo no se quede en silencio.
SPONTANEAS = [
    "Si acabas de llegar, bienvenido. Aquí te calculo tu precio en vivo: comenta qué vendes y cuánto te cuesta hacerlo, y te hago la cuenta aquí mismo.",
    "Recuerda la fórmula: precio es igual a costo entre uno menos comisión menos ganancia. Con un tamal que cuesta once pesos, directo y con treinta por ciento de ganancia, sale a quince setenta y uno, redondeado dieciséis.",
    "Mientras llega otro comentario, les cuento cifras reales: nuestra cafetería por Didi vendió siete mil ciento noventa y nueve pesos en treinta días, sesenta y un pedidos, ciento dieciocho por pedido. Eso es con las cuentas reales, no con corazonadas.",
    "Gracias por estar aquí. Si vendes algo y no sabes a cuánto ponerlo, escríbeme tu producto y tu costo, y te lo calculo en vivo.",
]

# Palabras/profanidad que no se contestan.
BLOQUEADAS = re.compile(r"(http|www\.|\.com|\.mx|tel:|\+?\d[\d\s\-]{7,})", re.I)


def nombre_corto(autor):
    """Nombre corto y natural para saludar (sin @ ni handles largos).
    A Francisco siempre se le llama por su nombre, venga del canal que venga
    (2026-12-11: leía mal su nombre cuando comentaba desde el canal).
    Solo se devuelve "Francisco" cuando el nombre es claramente él;
    antes el matching por subcadena llamaba "Francisco" a casi todos."""
    a = (autor or "").strip().lstrip("@")
    if not a:
        return ""
    # Normaliza: minúsculas, sin acentos, para comparar
    import unicodedata
    norm = unicodedata.normalize("NFKD", a.lower())
    norm = "".join(c for c in norm if not unicodedata.combining(c))
    palabras = re.split(r"[\s_\.\-]+", norm)
    norm_sin_sep = "".join(palabras)
    # Francisco: su nombre exacto, o sus cuentas/canal exactos
    if (palabras and palabras[0] in ("francisco", "frank", "pako")
            or norm_sin_sep in ("frankalcaraz", "frankalcarazoficial",
                                "emprenderdesdeceroenmexico", "detrasdeto2",
                                "aynico")
            or "alcaraz" in palabras):
        return "Francisco"
    # Primera palabra / hasta 12 caracteres
    a = re.split(r"[\s_\.]+", a)[0]
    return a[:12]


def limpiar_texto(texto):
    """Limpia la respuesta de Gemini para que la voz la lea natural:
    sin markdown, sin URLs, sin caracteres raros que la voz lee como
    'códigos y diagonales' (2026-12-11)."""
    t = texto or ""
    # Primero enlaces markdown [texto](url) -> texto (antes de quitar URLs)
    t = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", t)
    # Quita URLs sueltas
    t = re.sub(r"https?://\S+|www\.\S+", "", t)
    # Quita marcas y caracteres que la voz lee raro: * _ ` # < > | \ / ~ ^ { } [ ]
    t = re.sub(r"[*_`#<>|\\/~^}{}\[\]]+", "", t)
    # Colapsa espacios
    t = re.sub(r"\s+", " ", t).strip()
    return t


class EmprenderLive:
    def __init__(self, args):
        self.args = args
        self.gemini_key = os.environ["GEMINI_API_KEY"]
        self.audio_q = queue.Queue(maxsize=4000)
        self.stop = threading.Event()
        self.ultimo_comentario = time.time()
        self.ffmpeg = None
        self.chat = None

    # ---------- LLM (Gemini gratis) ----------
    def pensar(self, autor, pregunta):
        nombre = nombre_corto(autor)
        saludo = f"Saluda a {nombre} por su nombre. " if nombre else ""
        prompt = (
            f"{SYSTEM_PROMPT}\n\n"
            f"{saludo}El espectador escribió: \"{pregunta}\". "
            "Respóndele sobre ese tema, como el maestro de Emprender, "
            "en 2 o 3 frases cortas, haciendo la cuenta si te dio números. "
            "Empieza retomando su tema con tus palabras."
        )
        body = json.dumps({
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"maxOutputTokens": 140, "temperature": 0.7},
        }).encode("utf-8")
        req = urllib.request.Request(
            f"{GEMINI_URL}?key={self.gemini_key}",
            data=body, headers={"Content-Type": "application/json"},
            method="POST")
        with urllib.request.urlopen(req, timeout=20) as r:
            data = json.loads(r.read().decode("utf-8"))
        return data["candidates"][0]["content"]["parts"][0]["text"].strip()

    # ---------- TTS ----------
    async def _tts_async(self, texto, salida):
        # Texto plano, sin SSML: el SSML hacía que la voz leyera las
        # etiquetas en voz alta ("códigos y diagonales", 2026-12-11).
        comm = edge_tts.Communicate(texto, VOICE)
        await comm.save(salida)

    def hablar(self, texto, salida):
        asyncio.run(self._tts_async(texto, salida))

    def mp3_a_pcm(self, mp3):
        """Decodifica un mp3 a PCM s16le mono 44.1k y lo devuelve como bytes."""
        p = subprocess.run(
            ["ffmpeg", "-v", "error", "-i", mp3, "-f", "s16le",
             "-ar", str(SAMPLE_RATE), "-ac", "1", "-"],
            capture_output=True)
        if p.returncode != 0:
            raise RuntimeError(f"ffmpeg no pudo decodificar {mp3}: {p.stderr[:200]}")
        return p.stdout

    def encolar_audio(self, pcm):
        """Parte el PCM en chunks y los pone en la cola de audio."""
        for i in range(0, len(pcm), CHUNK):
            self.audio_q.put(pcm[i:i + CHUNK])

    # ---------- FFmpeg (stream) ----------
    def arrancar_ffmpeg(self):
        fondo = self.args.fondo
        musica = self.args.musica
        rtmp = self.args.rtmp
        kv = os.environ.get("YT_KEY_V", "")
        kh = os.environ.get("YT_KEY_H", "")
        if not self.args.sin_stream and not kv:
            raise SystemExit("Falta YT_KEY_V (clave vertical de YouTube).")

        # Entradas: 0=fondo (video), 1=música de fondo (loop), 2=voz (PCM por pipe)
        # La música va bajita (el archivo ya está al 15%) para no tapar la voz.
        entradas = ["ffmpeg", "-re", "-loop", "1", "-framerate", "15", "-i", fondo]
        if musica and os.path.exists(musica):
            entradas += ["-stream_loop", "-1", "-i", musica]
            tiene_musica = True
        else:
            tiene_musica = False
        audio_in = ["-f", "s16le", "-ar", str(SAMPLE_RATE), "-ac", "1", "-i", "pipe:0"]
        idx_voz = 2 if tiene_musica else 1
        # Mezcla: voz + música (si hay). El audio final es [aout].
        # En dual hay que duplicarla con asplit: mapear [aout] dos veces falla.
        if tiene_musica:
            mezcla = (f"[1:a]volume=0.8[mus];[{idx_voz}:a][mus]amix=inputs=2:normalize=0[aout];"
                      "[aout]asplit=2[aout1][aout2]")
        else:
            mezcla = ""
        # 15 fps + ultrafast: la imagen es fija, no necesita 30 fps, y el
        # Codespace de 2 núcleos no da abasto con dos salidas a 30 fps
        # (2026-12-11: un solo FFmpeg dual llegó a 128% de CPU y congeló el live).
        # Bitrate limitado a 1000k por salida: Studio seguía marcando "Mala"
        # y con fotogramas descartados aun con CPU bajo, por ancho de banda
        # de subida limitado; la imagen fija no necesita más.
        # Zoom lento (zoompan): la imagen ESTÁTICA era el problema — YouTube
        # recibía muy pocos datos y marcaba "Mala" aunque el CPU y la subida
        # estuvieran bien (2026-12-11). El zoom oscila suave (1.0–1.08, periodo
        # 30 s) para que siempre haya movimiento y datos constantes.
        ZOOM = ("zoompan=z='1+0.08*sin(2*PI*on/450)':d=1:"
                "x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s=720x1280:fps=15")
        if self.args.solo_vertical or self.args.sin_stream:
            fc = f"[0:v]{ZOOM}[v]"
            if tiene_musica:
                fc += f";{mezcla}"
            cmd = (entradas + audio_in
                   + ["-filter_complex", fc,
                      "-map", "[v]", "-map", "[aout1]" if tiene_musica else f"{idx_voz}:a",
                      "-c:v", "libx264", "-preset", "ultrafast", "-tune", "stillimage",
                      "-pix_fmt", "yuv420p", "-r", "15", "-g", "30",
                      "-b:v", "1000k", "-maxrate", "1200k", "-bufsize", "2000k",
                      "-c:a", "aac", "-b:a", "128k", "-ar", str(SAMPLE_RATE)])
            if self.args.sin_stream:
                cmd += ["-f", "null", "-"]
            else:
                cmd += ["-f", "flv", f"{rtmp}/{kv}"]
        else:
            if not kh:
                raise SystemExit("Falta YT_KEY_H (clave horizontal de YouTube).")
            fc = (f"[0:v]{ZOOM}[vz];"
                  "[vz]split=2[v1][v2];"
                  "[v2]scale=405:720,pad=1280:720:(ow-iw)/2:(oh-ih)/2[v2out]")
            if tiene_musica:
                fc += f";{mezcla}"
            amap1 = "[aout1]" if tiene_musica else f"{idx_voz}:a"
            amap2 = "[aout2]" if tiene_musica else f"{idx_voz}:a"
            cmd = (entradas + audio_in
                   + ["-filter_complex", fc,
                      "-map", "[v1]", "-map", amap1,
                      "-c:v", "libx264", "-preset", "ultrafast", "-tune", "stillimage",
                      "-pix_fmt", "yuv420p", "-r", "15", "-g", "30",
                      "-b:v", "1000k", "-maxrate", "1200k", "-bufsize", "2000k",
                      "-c:a", "aac", "-b:a", "128k", "-ar", str(SAMPLE_RATE),
                      "-f", "flv", f"{rtmp}/{kv}",
                      "-map", "[v2out]", "-map", amap2,
                      "-c:v", "libx264", "-preset", "ultrafast", "-tune", "stillimage",
                      "-pix_fmt", "yuv420p", "-r", "15", "-g", "30",
                      "-b:v", "1000k", "-maxrate", "1200k", "-bufsize", "2000k",
                      "-c:a", "aac", "-b:a", "128k", "-ar", str(SAMPLE_RATE),
                      "-f", "flv", f"{rtmp}/{kh}"])
        print("FFmpeg:", " ".join(cmd).replace(kv, "***").replace(kh, "***"), flush=True)
        self.ffmpeg = subprocess.Popen(
            cmd, stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        threading.Thread(target=self._vigilar_ffmpeg, daemon=True).start()

    def _vigilar_ffmpeg(self):
        err = self.ffmpeg.stderr.read().decode("utf-8", "ignore")[-2000:]
        print("FFmpeg terminó. Último error:", err, flush=True)
        self.stop.set()

    def escritor_audio(self):
        """Escribe audio a FFmpeg a ritmo real: silencio si no hay nada que decir."""
        dur_chunk = CHUNK / (SAMPLE_RATE * 2)
        while not self.stop.is_set():
            try:
                pcm = self.audio_q.get(timeout=0.05)
            except queue.Empty:
                pcm = SILENCE_CHUNK
            t0 = time.time()
            try:
                self.ffmpeg.stdin.write(pcm)
                self.ffmpeg.stdin.flush()
            except (BrokenPipeError, OSError):
                print("Tubería de audio rota; FFmpeg ya no recibe.", flush=True)
                self.stop.set()
                return
            dt = time.time() - t0
            if dt < dur_chunk:
                time.sleep(dur_chunk - dt)

    # ---------- Chat ----------
    def debe_contestar(self, autor, texto):
        if not texto or len(texto) > 200:
            return False
        if BLOQUEADAS.search(texto):
            return False
        return True

    def contestar(self, autor, texto):
        t0 = time.time()
        try:
            respuesta = self.pensar(autor, texto)
        except Exception as e:
            print(f"Gemini falló: {e}", flush=True)
            return
        print(f"[{time.time()-t0:.1f}s] {autor}: {texto} -> Emprender: {respuesta}", flush=True)
        respuesta = limpiar_texto(respuesta)
        # Timbre corto cuando llega un comentario, antes de contestar.
        chime = self.args.chime
        if chime and os.path.exists(chime):
            try:
                self.encolar_audio(self.mp3_a_pcm(chime))
            except Exception as e:
                print(f"Chime falló: {e}", flush=True)
        mp3 = "/tmp/emprender-respuesta.mp3"
        try:
            self.hablar(respuesta, mp3)
            pcm = self.mp3_a_pcm(mp3)
        except Exception as e:
            print(f"TTS falló: {e}", flush=True)
            return
        self.encolar_audio(pcm)
        print(f"Respuesta en cola ({len(pcm)/(SAMPLE_RATE*2):.1f}s de audio). "
              f"Total desde el comentario: {time.time()-t0:.1f}s", flush=True)

    def espontanea(self):
        texto = limpiar_texto(SPONTANEAS[int(time.time()) % len(SPONTANEAS)])
        print(f"Espontánea: {texto}", flush=True)
        mp3 = "/tmp/emprender-espontanea.mp3"
        try:
            self.hablar(texto, mp3)
            self.encolar_audio(self.mp3_a_pcm(mp3))
        except Exception as e:
            print(f"TTS espontánea falló: {e}", flush=True)

    # ---------- Bucle principal ----------
    def run(self):
        if "GEMINI_API_KEY" not in os.environ:
            raise SystemExit("Falta GEMINI_API_KEY.")
        self.arrancar_ffmpeg()
        threading.Thread(target=self.escritor_audio, daemon=True).start()

        self.chat = ChatDirecto(self.args.video)
        print(f"Leyendo chat del video {self.args.video}...", flush=True)
        # Saludo inicial
        self.espontanea()

        while not self.stop.is_set():
            if not self.chat.vivo:
                print("El chat ya no está vivo (en vivo terminado).", flush=True)
                break
            for nombre, texto in self.chat.obtener():
                self.ultimo_comentario = time.time()
                print(f"Chat: {nombre}: {texto}", flush=True)
                if self.debe_contestar(nombre, texto):
                    self.contestar(nombre, texto)
            # Anti-silencio: ~75 s sin comentarios
            if time.time() - self.ultimo_comentario > 75:
                self.ultimo_comentario = time.time()
                self.espontanea()
            time.sleep(1)

        print("Emprender Live terminado.", flush=True)
        try:
            self.ffmpeg.stdin.close()
        except Exception:
            pass
        self.ffmpeg.terminate()


def main():
    ap = argparse.ArgumentParser(description="Emprender en vivo — host de IA en tiempo real.")
    ap.add_argument("--video", required=True, help="ID del video/en vivo de YouTube")
    ap.add_argument("--fondo", default="fondo-emprender.png",
                    help="Imagen fija de fondo (720x1280)")
    ap.add_argument("--musica", default="musica-fondo.mp3",
                    help="Música de fondo en loop (vacío para no usar)")
    ap.add_argument("--chime", default="chime-comentario.mp3",
                    help="Timbre corto al llegar un comentario")
    ap.add_argument("--rtmp", default="rtmp://a.rtmp.youtube.com/live2")
    ap.add_argument("--solo-vertical", action="store_true",
                    help="Emite solo el feed vertical")
    ap.add_argument("--sin-stream", action="store_true",
                    help="No emite a YouTube; solo genera audio (prueba)")
    args = ap.parse_args()
    EmprenderLive(args).run()


if __name__ == "__main__":
    main()
