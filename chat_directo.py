#!/usr/bin/env python3
"""
Lectura directa del chat en vivo de YouTube, sin pytchat.

pytchat se rompió el 2026-12-11: YouTube devuelve una redirección (302) a la
página móvil que usa esa librería con su agente antiguo, y levanta
InvalidVideoIdException ("Cannot find channel id"). Este lector usa un agente
moderno y la página live_chat directamente, como se hacía antes a mano:
  1. GET https://www.youtube.com/live_chat?v=<id> -> ytInitialData
  2. Extrae el continuation inicial.
  3. Poll a https://www.youtube.com/live_chat/get_live_chat?continuation=<tok>
     y saca (autor, mensaje) de cada addChatItemAction.

Uso:
  from chat_directo import ChatDirecto
  chat = ChatDirecto("wcnV3o691u4")
  while chat.vivo:
      for autor, texto in chat.obtener():
          print(autor, texto)
      time.sleep(1)
"""

import json
import re
import time
import urllib.request

UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")

def _extraer_yt_initial(html):
    """Extrae el JSON de window["ytInitialData"] = {...} por conteo de llaves."""
    i = html.find('window["ytInitialData"]')
    if i < 0:
        return None
    j = html.find("{", i)
    if j < 0:
        return None
    depth = 0
    in_str = False
    esc = False
    for k in range(j, len(html)):
        ch = html[k]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return json.loads(html[j:k + 1])
    return None


def _poll_live_chat(continuation):
    """Poll al chat con la API InnerTube (POST). Devuelve el JSON."""
    body = json.dumps({
        "context": {
            "client": {
                "clientName": "WEB",
                "clientVersion": "2.20261210.10.00",
                "hl": "es",
                "gl": "MX",
            }
        },
        "continuation": continuation,
    }).encode("utf-8")
    req = urllib.request.Request(
        "https://www.youtube.com/youtubei/v1/live_chat/get_live_chat",
        data=body,
        headers={"User-Agent": UA, "Content-Type": "application/json"},
        method="POST")
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode("utf-8", "ignore"))


def _extraer_texto(nodo):
    """Saca el texto plano de un nodo simpleText o runs."""
    if not isinstance(nodo, dict):
        return ""
    if "simpleText" in nodo:
        return nodo["simpleText"]
    runs = nodo.get("runs") or []
    return "".join(x.get("text", "") for x in runs if isinstance(x, dict))


def _continuation_de(data):
    """Busca el primer continuation en liveChatRenderer."""
    try:
        conts = (data["contents"]["liveChatRenderer"]["continuations"])
        for c in conts:
            for key in ("invalidationContinuationData",
                        "timedContinuationData",
                        "liveChatReplayContinuationData"):
                if key in c and "continuation" in c[key]:
                    return c[key]["continuation"]
    except Exception:
        pass
    return None


def _mensajes_de(data):
    """Saca (autor, texto) de las acciones de un get_live_chat."""
    out = []
    try:
        cont = data["continuationContents"]["liveChatContinuation"]
    except Exception:
        return out
    for action in cont.get("actions", []):
        item = (action.get("addChatItemAction", {}) or {}).get("item", {}) or {}
        rend = (item.get("liveChatTextMessageRenderer")
                or item.get("liveChatPaidMessageRenderer") or {})
        if not rend:
            continue
        autor = _extraer_texto(rend.get("authorName", {}))
        texto = _extraer_texto(rend.get("message", {}))
        if autor and texto:
            out.append((autor, texto))
    return out


class ChatDirecto:
    def __init__(self, video_id):
        self.video_id = video_id
        self.vivo = True
        self.continuation = None
        self._inicializar()

    def _inicializar(self):
        req = urllib.request.Request(
            f"https://www.youtube.com/live_chat?v={self.video_id}",
            headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=15) as r:
            html = r.read().decode("utf-8", "ignore")
        data = _extraer_yt_initial(html)
        if not data:
            raise RuntimeError(
                "No se encontró ytInitialData en la página del chat.")
        self.continuation = _continuation_de(data)
        if not self.continuation:
            raise RuntimeError("No se encontró continuation del chat en vivo.")

    def obtener(self):
        """Devuelve [(autor, texto)] nuevos; [] si no hay nada."""
        if not self.vivo or not self.continuation:
            return []
        try:
            data = _poll_live_chat(self.continuation)
        except Exception:
            return []
        # Nuevo continuation para el siguiente poll.
        try:
            conts = (data["continuationContents"]["liveChatContinuation"]
                     ["continuations"])
            for c in conts:
                for key in ("invalidationContinuationData",
                            "timedContinuationData"):
                    if key in c and "continuation" in c[key]:
                        self.continuation = c[key]["continuation"]
                        break
        except Exception:
            pass
        return _mensajes_de(data)


if __name__ == "__main__":
    import sys
    vid = sys.argv[1] if len(sys.argv) > 1 else "wcnV3o691u4"
    chat = ChatDirecto(vid)
    print("Chat conectado. Leyendo 20 s...")
    t0 = time.time()
    while time.time() - t0 < 20:
        for autor, texto in chat.obtener():
            print(f"{autor}: {texto}")
        time.sleep(1)
    print("Prueba terminada.")
