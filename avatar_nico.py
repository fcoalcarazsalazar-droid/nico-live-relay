#!/usr/bin/env python3
"""
Avatar Nico — boca animada por amplitud de audio, en tiempo real y solo CPU.

Por qué este enfoque (evaluación 2026-12-11, Codespace de 2 núcleos, sin GPU):
  - Wav2Lip / SadTalker / LivePortrait son redes neuronales que en CPU dan
    ~0.5-2 fps y trabajan por clips, no en streaming; necesitan GPU para
    tiempo real. Además regeneran toda la cara y pueden deformar la cara
    B.1 de Nico (regla de la serie: las caras no cambian).
  - Animación de boca por amplitud (estilo VTuber barato): se mide la energía
    del audio por cuadro y se abre/cierra la boca con un sprite pre-renderizado.
    Es puro numpy/PIL, cuesta milisegundos por cuadro, y cuando no hay voz la
    cara queda 100% intacta (no se dibuja nada sobre la boca cerrada).
  La boca se dibuja anclada a la línea de la sonrisa original y crece hacia
  abajo (como cae la mandíbula), así que no hay que borrar ni retocar la boca
  original.

Uso como filtro (prueba offline):
  ffmpeg -v error -i prueba-voz.mp3 -f s16le -ar 44100 -ac 1 - \\
    | python3 avatar_nico.py --salida avatar-prueba.mp4 --duracion 5.8
  Genera un mp4 720x1280 15fps con la boca moviéndose al ritmo de la voz.

Uso en vivo (integración con nico_live.py, ver avatar-nico-reporte.md):
  avatar_nico.py lee PCM s16le 44.1k mono por stdin y escribe video crudo
  (bgr24, 720x1280, 15 fps) por stdout; FFmpeg lo toma como entrada de video
  con -f rawvideo -pix_fmt bgr24 -s 720x1280 -r 15 -i pipe:3.

Geometría (medida 2026-12-11 sobre videos-nico/episodio-46/imagen-muestra.jpg,
756x1344; cara Nico x 94-344, y 417-692; boca x 180-246, y 621-649):
  - Recorte cara (cabeza-hombros): (60, 380)-(390, 730) -> 330x350.
  - En el canvas 720x1280 la cara se pega a 480 px de ancho en (120, 470).
  - Boca en el canvas: centro (342, 841), semiancho ~48 px.
  Si cambia la imagen de la cara, ajustar CARA_CROP, CARA_ANCHO, CARA_POS y
  BOCA_* (todo está en constantes arriba, no regado por el código).
"""

import argparse
import math
import subprocess
import sys
import time

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

SAMPLE_RATE = 44100
FPS = 15
MUESTRAS_POR_CUADRO = SAMPLE_RATE // FPS  # 2940 muestras = 66.7 ms

# --- Geometría del avatar (canvas 720x1280) ---
CANVAS = (720, 1280)
CARA_CROP = (85, 405, 355, 715)      # solo cabeza+hombros, sin techo del coche
CARA_ANCHO = 470                     # ancho de la cara pegada en el canvas
CARA_POS = (125, 415)                # esquina superior izquierda de la cara
# Boca medida en la muestra, convertida a coords del canvas:
#   boca en muestra: centro (213, 635), semiancho 33
#   escala = CARA_ANCHO / 270 = 1.74
BOCA_CENTRO = (348, 815)             # (x, y) centro de la línea de la sonrisa
BOCA_SEMIANCHO = 58                  # semiancho de la boca en el canvas (ancha, como la real)
BOCA_ALTO_MAX = 26                   # semialto máximo de la boca abierta (más baja que ancha)
BOCA_COLOR = (96, 38, 28)            # interior de la boca (rojo oscuro cálido, menos negro)
BOCA_BORDE = (70, 26, 20)
LENGUA_COLOR = (165, 95, 75)         # lengua, solo cuando abre mucho
DIENTE_COLOR = (240, 232, 215)       # dientes superiores, color plastilina

N_SPRITES = 9  # estados de boca pre-renderizados (0.0 cerrado .. 1.0 abierto)


def construir_cara(ruta_muestra, ruta_fondo):
    """Arma el canvas del avatar: del fondo del live se conservan la franja
    superior (badges + título, y 0-410) y la inferior (barra + 'Respondiendo
    en vivo...' + badge IA, y 950-1280); en medio va la cara de Nico grande.
    Las dos líneas de subtítulo del fondo original se quitan porque la cara
    las tapaba. Devuelve (base, cara, pos_cara)."""
    muestra = Image.open(ruta_muestra).convert("RGB")
    cara = muestra.crop(CARA_CROP)
    escala = CARA_ANCHO / cara.width
    cara = cara.resize((CARA_ANCHO, round(cara.height * escala)), Image.LANCZOS)
    fondo = Image.open(ruta_fondo).convert("RGB")
    if fondo.size != CANVAS:
        fondo = fondo.resize(CANVAS, Image.LANCZOS)
    # Color de fondo del hueco central (muestra de zona vacía del fondo).
    relleno = fondo.getpixel((360, 700))
    base = Image.new("RGB", CANVAS, relleno)
    base.paste(fondo.crop((0, 0, CANVAS[0], 410)), (0, 0))
    base.paste(fondo.crop((0, 950, CANVAS[0], CANVAS[1])), (0, 950))
    return base, cara, CARA_POS


def sprite_boca(apertura):
    """Un sprite RGBA de la boca abierta `apertura` (0..1).
    Copia la boca REAL de Nico en los episodios (ver cuadros ep46):
    cerrada es solo la sonrisita (no se dibuja nada); abierta es un
    óvalo ANCHO (más ancha que alta, ~2.3x), con dientes superiores
    y el interior oscuro. Estilo plastilina: degradado vertical
    (oscuro arriba, más cálido abajo), sombra suave alrededor y un
    leve brillo en el labio inferior, para que no se vea pegada.
    Anclado arriba (la línea de la sonrisa): crece hacia abajo."""
    # La boca real es ancha y se abre poco en alto: al abrir, el ancho
    # crece apenas y el alto es lo que cambia.
    w = int(BOCA_SEMIANCHO * 2 * (0.95 + 0.05 * apertura)) + 8
    h = int(2 + apertura * BOCA_ALTO_MAX) * 2 + 8
    # Dibujar al doble de tamaño y bajarlo para antialiasing.
    s = 2
    img = Image.new("RGBA", (w * s, h * s), (0, 0, 0, 0))
    cx, cy = w * s // 2, 6 * s  # ancla arriba
    hw = (w * s // 2) - 4 * s
    hh = max(2 * s, int((2 + apertura * BOCA_ALTO_MAX) * s))
    # 1) Sombra suave alrededor (la arcilla hundida): elipse más grande,
    #    muy difuminada, para que la boca no se vea recortada y pegada.
    sombra = Image.new("RGBA", (w * s, h * s), (0, 0, 0, 0))
    ds = ImageDraw.Draw(sombra)
    ds.ellipse([cx - hw - 3 * s, cy - 1 * s, cx + hw + 3 * s, cy + hh * 2 + 3 * s],
               fill=(50, 18, 14, 90))
    sombra = sombra.filter(ImageFilter.GaussianBlur(3 * s))
    img = Image.alpha_composite(img, sombra)
    # 2) Interior con degradado vertical (plastilina con profundidad):
    #    oscuro arriba, más cálido abajo.
    grad = Image.new("RGBA", (w * s, h * s), (0, 0, 0, 0))
    dg = ImageDraw.Draw(grad)
    alto = hh * 2 + 2 * s
    for y in range(int(alto)):
        f = y / max(1, alto - 1)
        # De (70,24,18) arriba a (120,55,40) abajo.
        r = int(70 + (120 - 70) * f)
        g = int(24 + (55 - 24) * f)
        b = int(18 + (40 - 18) * f)
        dg.line([cx - hw, cy + y, cx + hw, cy + y], fill=(r, g, b, 255))
    # Máscara de elipse para el degradado.
    masc = Image.new("L", (w * s, h * s), 0)
    dm = ImageDraw.Draw(masc)
    dm.ellipse([cx - hw, cy - 2 * s, cx + hw, cy + hh * 2], fill=255)
    grad.putalpha(Image.composite(grad.split()[3], Image.new("L", grad.size, 0), masc))
    img = Image.alpha_composite(img, grad)
    # 3) Dientes superiores (como en el episodio: se ven al abrir la boca).
    if apertura > 0.25:
        d = ImageDraw.Draw(img)
        th = max(3 * s, int(hh * 0.35))
        d.ellipse([cx - hw * 0.85, cy - 2 * s, cx + hw * 0.85, cy + th],
                  fill=DIENTE_COLOR + (235,))
    # 4) Lengua chica y baja, solo cuando abre mucho.
    if apertura > 0.6:
        th = int(hh * 0.6)
        d = ImageDraw.Draw(img)
        d.ellipse([cx - hw * 0.5, cy + hh * 2 - th, cx + hw * 0.5, cy + hh * 2],
                  fill=LENGUA_COLOR + (220,))
    # 5) Brillo sutil en el labio inferior (la plastilina brilla un poco).
    d = ImageDraw.Draw(img)
    d.arc([cx - hw * 0.7, cy + hh * 2 - 4 * s, cx + hw * 0.7, cy + hh * 2 + 2 * s],
          start=15, end=165, fill=(200, 140, 110, 90), width=2 * s)
    img = img.resize((w, h), Image.LANCZOS)
    # Blur final suave para fundir con la plastilina.
    img = img.filter(ImageFilter.GaussianBlur(1.2))
    return img


class AvatarNico:
    def __init__(self, ruta_muestra, ruta_fondo):
        self.base, self.cara, self.pos = construir_cara(ruta_muestra, ruta_fondo)
        self.sprites = [sprite_boca(i / (N_SPRITES - 1)) for i in range(N_SPRITES)]
        # Envolvente de amplitud: ataque rápido, caída lenta (sin jitter).
        self.env = 0.0
        self.cuadro = 0
        self.t0 = time.time()

    def _apertura(self, rms):
        """RMS (0..~0.5) -> apertura 0..1, con puerta de ruido y suavizado."""
        # Puerta de ruido: por debajo de 0.012 es silencio (música bajita / ruido).
        objetivo = 0.0
        if rms > 0.012:
            objetivo = min(1.0, math.sqrt((rms - 0.012) / 0.18))
        # Ataque rápido (0.35), caída lenta (0.12) por cuadro (66 ms).
        a = 0.35 if objetivo > self.env else 0.12
        self.env += (objetivo - self.env) * a
        return self.env

    def cuadro_video(self, pcm):
        """Un cuadro BGR24 (bytes) a partir de las muestras PCM de 1/15 s."""
        muestras = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
        rms = float(np.sqrt(np.mean(muestras ** 2))) if len(muestras) else 0.0
        apertura = self._apertura(rms)
        t = self.cuadro / FPS
        # Respiración lenta (±1.5 px, periodo 4 s) + cabeceo al hablar (±3 px).
        dy = round(1.5 * math.sin(2 * math.pi * t / 4.0) - 3.0 * apertura)
        frame = self.base.copy()
        frame.paste(self.cara, (self.pos[0], self.pos[1] + dy))
        if apertura > 0.03:
            spr = self.sprites[min(N_SPRITES - 1, int(apertura * N_SPRITES))]
            # La boca va anclada a la sonrisa: esquina sup. = centro - (w/2, 6).
            x = BOCA_CENTRO[0] - spr.width // 2
            y = BOCA_CENTRO[1] - 6 + dy
            frame.paste(spr, (x, y), spr)
        self.cuadro += 1
        return frame.convert("RGB").tobytes("raw", "BGR"), apertura, rms


def main():
    ap = argparse.ArgumentParser(description="Avatar Nico: boca por amplitud de audio.")
    ap.add_argument("--muestra", default="../../videos-nico/episodio-46/imagen-muestra.jpg",
                    help="Foto de Nico (se recorta la cara)")
    ap.add_argument("--fondo", default="fondo-respuesta-nico.png",
                    help="Fondo del live 720x1280")
    ap.add_argument("--audio", default="-",
                    help="Archivo de audio (mp3/wav) o '-' para PCM por stdin")
    ap.add_argument("--salida", default="avatar-work/avatar-prueba.mp4",
                    help="MP4 de salida (modo prueba offline)")
    ap.add_argument("--duracion", type=float, default=0,
                    help="Segundos a procesar (0 = todo el audio)")
    ap.add_argument("--marco", default="",
                    help="Si se da, guarda 3 cuadros PNG de muestra (prefijo)")
    ap.add_argument("--vivo", action="store_true",
                    help="Modo en vivo: lee PCM s16le 44.1k mono por stdin y "
                    "escribe video crudo bgr24 720x1280 15fps por stdout "
                    "(para que FFmpeg lo tome como entrada de video)")
    args = ap.parse_args()

    av = AvatarNico(args.muestra, args.fondo)

    if args.vivo:
        # Modo en vivo: sin mp4, solo cuadros crudos a stdout.
        out = sys.stdout.buffer
        bytes_cuadro = MUESTRAS_POR_CUADRO * 2
        t_ini = time.time()
        cuadros = 0
        while True:
            pcm = sys.stdin.buffer.read(bytes_cuadro)
            if len(pcm) < bytes_cuadro:
                break
            frame_bytes, _, _ = av.cuadro_video(pcm)
            out.write(frame_bytes)
            out.flush()
            cuadros += 1
        dt = time.time() - t_ini
        print(f"Vivo: {cuadros} cuadros en {dt:.2f}s -> "
              f"{cuadros / dt:.1f} fps", file=sys.stderr)
        return

    # Fuente de audio -> PCM s16le 44.1k mono por tubería.
    if args.audio == "-":
        pcm_in = sys.stdin.buffer
    else:
        dec = subprocess.Popen(
            ["ffmpeg", "-v", "error", "-i", args.audio, "-f", "s16le",
             "-ar", str(SAMPLE_RATE), "-ac", "1", "-"],
            stdout=subprocess.PIPE)
        pcm_in = dec.stdout

    # Entrada de audio para el mp4: el mismo archivo, o silencio si el PCM
    # viene por stdin (no se puede reutilizar stdin dos veces).
    if args.audio == "-":
        audio_in_cmd = ["-f", "lavfi", "-i", "anullsrc"]
    else:
        audio_in_cmd = ["-i", args.audio]
    enc = subprocess.Popen(
        ["ffmpeg", "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "bgr24",
         "-s", f"{CANVAS[0]}x{CANVAS[1]}", "-r", str(FPS), "-i", "-"]
        + audio_in_cmd +
        ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-b:a", "96k", "-shortest", args.salida],
        stdin=subprocess.PIPE)

    bytes_cuadro = MUESTRAS_POR_CUADRO * 2
    t_ini = time.time()
    cuadros = 0
    aperturas = []
    muestras_marco = {}
    while True:
        if args.duracion and cuadros >= args.duracion * FPS:
            break
        pcm = pcm_in.read(bytes_cuadro)
        if len(pcm) < bytes_cuadro:
            if len(pcm) == 0:
                break
            pcm = pcm + b"\x00" * (bytes_cuadro - len(pcm))
        frame_bytes, apertura, rms = av.cuadro_video(pcm)
        aperturas.append(apertura)
        if args.marco and cuadros in (0, 45, 75):
            muestras_marco[cuadros] = frame_bytes
        try:
            enc.stdin.write(frame_bytes)
        except BrokenPipeError:
            break
        cuadros += 1
    enc.stdin.close()
    enc.wait()
    dt = time.time() - t_ini
    fps_real = cuadros / dt if dt else 0
    ap_max = max(aperturas) if aperturas else 0
    ap_med = (sum(aperturas) / len(aperturas)) if aperturas else 0
    n_abierta = sum(1 for a in aperturas if a > 0.3)
    print(f"Cuadros: {cuadros} en {dt:.2f}s -> {fps_real:.1f} fps "
          f"(objetivo {FPS} fps en tiempo real)")
    print(f"Apertura: máx {ap_max:.2f}, media {ap_med:.2f}, "
          f"cuadros con boca abierta (>0.3): {n_abierta}/{cuadros}")
    print(f"Salida: {args.salida}")
    if args.marco:
        for n, fb in muestras_marco.items():
            img = Image.frombytes("RGB", CANVAS, fb, "raw", "BGR")
            p = f"{args.marco}-{n}.png"
            img.save(p)
            print(f"Marco {n}: {p}")


if __name__ == "__main__":
    main()
