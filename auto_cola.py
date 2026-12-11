#!/usr/bin/env python3
"""Auto-cola para el live de Nico (corre en el Codespace, junto al show).

Cada 15 s hace `git pull` en el repo y mueve a cola/ cualquier clip de
respuesta o saludo nuevo que aparezca en la raíz (subido por el
navegador desde GitHub). Así el clip llega al en vivo sin esperar a
que alguien haga git pull y mv a mano en la terminal.

- Solo mueve archivos que NO estaban en la raíz cuando arrancó
  (los viejos, como una versión superseded, nunca se mueven).
- El estado de "vistos" vive en auto-cola-estado.json (sobrevive
  reinicios).
- No toca show.py ni el relay; el show toma los clips de cola/ solo.

Uso en el Codespace:
    nohup python3 auto_cola.py > auto-cola.log 2>&1 &
"""
import json
import os
import shutil
import subprocess
import sys
import time

BASE = os.path.dirname(os.path.abspath(__file__))
COLA = os.path.join(BASE, "cola")
ESTADO = os.path.join(BASE, "auto-cola-estado.json")
INTERVALO = 15


def es_clip(nombre):
    return (nombre.startswith("respuesta-nico-")
            or nombre.startswith("saludo-nico-")) and nombre.endswith(".mp4")


def cargar_vistos():
    try:
        with open(ESTADO) as f:
            return set(json.load(f).get("vistos", []))
    except Exception:
        return set()


def guardar_vistos(vistos):
    try:
        with open(ESTADO, "w") as f:
            json.dump({"vistos": sorted(vistos)}, f)
    except Exception as e:
        print(f"[auto-cola] no pude guardar estado: {e}", flush=True)


def main():
    os.makedirs(COLA, exist_ok=True)
    vistos = cargar_vistos()
    # Al arrancar, todo lo que ya está en la raíz se marca como visto
    # (no se mueve; solo se mueven las subidas nuevas).
    for nombre in os.listdir(BASE):
        if es_clip(nombre):
            vistos.add(nombre)
    guardar_vistos(vistos)
    print(f"[auto-cola] arrancó; vistos iniciales: {len(vistos)}",
          flush=True)
    while True:
        try:
            subprocess.run(["git", "pull", "--ff-only"],
                           cwd=BASE, capture_output=True, timeout=60)
        except Exception as e:
            print(f"[auto-cola] git pull falló: {e}", flush=True)
        for nombre in sorted(os.listdir(BASE)):
            if not es_clip(nombre) or nombre in vistos:
                continue
            origen = os.path.join(BASE, nombre)
            destino = os.path.join(COLA, nombre)
            try:
                shutil.move(origen, destino)
                vistos.add(nombre)
                guardar_vistos(vistos)
                print(f"[auto-cola] movió {nombre} a cola/ "
                      f"({os.path.getsize(destino)} bytes)", flush=True)
            except Exception as e:
                print(f"[auto-cola] no pude mover {nombre}: {e}", flush=True)
        time.sleep(INTERVALO)


if __name__ == "__main__":
    main()
