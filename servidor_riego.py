#!/usr/bin/env python3
"""
Servidor de la PC - Trabajo Final Redes de Datos (variante B)
Regador automatico - Garre / Starita

La ESP32 (nodo) inicia la comunicacion: cada cierto tiempo hace un
HTTP POST a  http://<IP de esta PC>:8000/datos  con un JSON como:
    {"nodo":"riego","seq":17,"humedad":42,"luz":63,"bomba":false,
     "bloqueo_s":0,"bloqueo_cfg_s":60,"riego_cfg_s":5,"intervalo_s":5,
     "auto":true,"hum_min":50,"luz_min":20,"riego_por":"auto"}

El riego automatico lo decide la ESP32 con el perfil de la planta elegida
en el dashboard (humedad minima y luz minima). El riego manual es una orden
que manda esta PC.

Este servidor:
  - recibe las lecturas y las guarda en historial.csv
  - con el numero de secuencia (seq) detecta mensajes perdidos
  - las muestra en un dashboard:  http://192.168.1.10:8000/
  - envia la orden de riego a la ESP32            (POST http://<ESP32>/regar)
  - configura duracion del riego y bloqueo        (POST http://<ESP32>/config)

No usa librerias externas: alcanza con tener Python 3 instalado.
Uso:   python servidor_riego.py
"""
import csv
import json
import socket
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# ----------------------------- Configuracion -----------------------------
PUERTO = 8000                    # puerto TCP donde escucha esta PC
ESP32_IP = "192.168.2.101"       # IP fija del nodo
PC_IP = "192.168.1.10"           # IP de esta PC (solo para los mensajes)
ARCHIVO_HISTORIAL = Path(__file__).with_name("historial.csv")
ARCHIVO_CONFIG = Path(__file__).with_name("config_riego.json")
MAX_PUNTOS = 300                 # lecturas que se mantienen en memoria

# Ajustes que se eligen desde el dashboard y que hace cumplir la ESP32:
#  - bloqueo de seguridad: tiempo minimo entre un riego y el siguiente
#  - duracion de cada riego
OPCIONES_BLOQUEO = (60, 3600, 28800)          # 1 min, 1 h, 8 h (en segundos)
OPCIONES_RIEGO = (3, 5, 10)                   # segundos de bomba encendida
config = {"bloqueo_activo": True, "bloqueo_s": 60, "riego_s": 5,
          "auto": True, "planta": "potus"}

# Tipos de planta. Cada perfil le dice a la ESP32 cuando regar sola:
#   humedad_min: riega si la humedad del suelo baja de este porcentaje
#   luz_min:     ... y solo si hay al menos este porcentaje de luz
# Son valores orientativos: se pueden ajustar aca.
PLANTAS = {
    "prueba":    {"nombre": "Prueba", "humedad_min": 70, "luz_min": 0,
                  "nota": "umbral alto para que riegue fácil en la demostración"},
    "suculenta": {"nombre": "Suculenta", "humedad_min": 20, "luz_min": 50,
                  "nota": "tolera el suelo seco y necesita mucha luz"},
    "potus":     {"nombre": "Potus", "humedad_min": 50, "luz_min": 20,
                  "nota": "suelo apenas húmedo, se adapta a poca luz"},
    "tomate":    {"nombre": "Tomate", "humedad_min": 60, "luz_min": 50,
                  "nota": "suelo húmedo y mucho sol"},
    "helecho":   {"nombre": "Helecho", "humedad_min": 70, "luz_min": 15,
                  "nota": "suelo siempre húmedo y sombra"},
}

# --------------------------------------------------------------------------

CAMPOS = ["hora", "ip_nodo", "seq", "humedad", "luz", "bomba", "bloqueo_s", "riego_por"]
lecturas = []                    # ultimas lecturas, en memoria
riegos = []                      # cada vez que la bomba se encendio: {"t", "hora"}
# Estadistica de red desde que arranco este servidor (usa el numero de secuencia)
red = {"recibidos": 0, "perdidos": 0, "reinicios": 0, "ultimo_seq": None}
candado = threading.Lock()

# Los pedidos a la ESP32 van directo por la LAN, sin pasar por ningun proxy
SIN_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))


# ------------------------------ Persistencia ------------------------------
def fila_csv(l):
    return [l["hora"], l["ip_nodo"], l["seq"], f"{l['humedad']:g}",
            f"{l['luz']:g}", 1 if l["bomba"] else 0, l["bloqueo_s"],
            l.get("riego_por", "")]


def cargar_historial():
    """Recupera lo guardado: las ultimas lecturas y los riegos anteriores."""
    if not ARCHIVO_HISTORIAL.exists():
        return
    with ARCHIVO_HISTORIAL.open(newline="", encoding="utf-8") as f:
        lector = csv.DictReader(f)
        formato_viejo = lector.fieldnames != CAMPOS
        filas = list(lector)
    todas = []
    for fila in filas:
        try:
            todas.append({
                "hora": fila["hora"],
                "ip_nodo": fila["ip_nodo"],
                "seq": int(fila.get("seq") or 0),
                "humedad": float(fila["humedad"]),
                "luz": float(fila["luz"]),
                "bomba": fila["bomba"] == "1",
                "bloqueo_s": int(fila["bloqueo_s"]),
                "riego_por": fila.get("riego_por") or "",
                "intervalo_s": 5,
                "t": datetime.strptime(fila["hora"], "%Y-%m-%d %H:%M:%S").timestamp(),
            })
        except (KeyError, ValueError, TypeError):
            continue             # fila rota: se ignora
    if formato_viejo:            # archivo de una version anterior: se le agregan las columnas nuevas
        with ARCHIVO_HISTORIAL.open("w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(CAMPOS)
            w.writerows(fila_csv(l) for l in todas)
    antes = False
    for l in todas:              # un riego = la bomba pasa de apagada a encendida
        if l["bomba"] and not antes:
            riegos.append({"t": l["t"], "hora": l["hora"],
                           "auto": {"auto": True, "manual": False}.get(l["riego_por"])})
        antes = l["bomba"]
    del riegos[:-1000]
    lecturas.extend(todas[-MAX_PUNTOS:])


def guardar_en_csv(lectura):
    nuevo = not ARCHIVO_HISTORIAL.exists()
    with ARCHIVO_HISTORIAL.open("a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if nuevo:
            w.writerow(CAMPOS)
        w.writerow(fila_csv(lectura))


def cargar_config():
    try:
        guardada = json.loads(ARCHIVO_CONFIG.read_text(encoding="utf-8"))
        if guardada.get("bloqueo_s") in OPCIONES_BLOQUEO:
            config["bloqueo_s"] = guardada["bloqueo_s"]
        if guardada.get("riego_s") in OPCIONES_RIEGO:
            config["riego_s"] = guardada["riego_s"]
        if guardada.get("planta") in PLANTAS:
            config["planta"] = guardada["planta"]
        config["bloqueo_activo"] = bool(guardada.get("bloqueo_activo", True))
        config["auto"] = bool(guardada.get("auto", True))
    except (OSError, ValueError, AttributeError):
        pass                     # sin archivo o archivo roto: valores por defecto


def guardar_config():
    ARCHIVO_CONFIG.write_text(json.dumps(config), encoding="utf-8")


def bloqueo_deseado():
    """Segundos de bloqueo que tiene que usar el nodo (0 = sin bloqueo)."""
    return config["bloqueo_s"] if config["bloqueo_activo"] else 0


def ajustes_auto():
    """Parte del pedido al nodo con el riego automatico y el perfil de la planta."""
    p = PLANTAS[config["planta"]]
    return (f"&auto={1 if config['auto'] else 0}"
            f"&hum={p['humedad_min']}&luz={p['luz_min']}")


def inicio_del_dia():
    return datetime.now().replace(hour=0, minute=0, second=0,
                                  microsecond=0).timestamp()


def ip_local():
    """IP real de esta PC en la red por la que se llega al nodo."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect((ESP32_IP.split(":")[0], 9))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return PC_IP


# --------------------------- Pedidos a la ESP32 ---------------------------
def pedir_al_nodo(ruta):
    """POST a la ESP32 con los ajustes vigentes. Devuelve (codigo HTTP, texto)."""
    url = (f"http://{ESP32_IP}{ruta}?bloqueo={bloqueo_deseado()}"
           f"&riego={config['riego_s']}{ajustes_auto()}")
    pedido = urllib.request.Request(url, data=b"", method="POST")
    try:
        with SIN_PROXY.open(pedido, timeout=3) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:      # la ESP32 respondio con error (409)
        return e.code, e.read().decode("utf-8", "replace")
    except (urllib.error.URLError, OSError) as e:
        motivo = getattr(e, "reason", e)
        return 502, f"No se pudo contactar al nodo {ESP32_IP}: {motivo}"


def ordenar_riego():
    # La orden lleva los ajustes vigentes, por si el nodo se reinicio
    return pedir_al_nodo("/regar")


def enviar_config_al_nodo():
    return pedir_al_nodo("/config")


# -------------------------------- Servidor --------------------------------
class Manejador(BaseHTTPRequestHandler):
    server_version = "ServidorRiego/1.2"

    def _responder(self, codigo, cuerpo, tipo="application/json", extra=None):
        datos = cuerpo if isinstance(cuerpo, bytes) else cuerpo.encode("utf-8")
        self.send_response(codigo)
        self.send_header("Content-Type", tipo + "; charset=utf-8")
        self.send_header("Content-Length", str(len(datos)))
        self.send_header("Cache-Control", "no-store")
        for nombre, valor in (extra or {}).items():
            self.send_header(nombre, valor)
        self.end_headers()
        self.wfile.write(datos)

    def log_message(self, *args):
        pass                     # sin el log por defecto: imprimimos el nuestro

    # ------------------------------ GET ------------------------------
    def do_GET(self):
        if self.path == "/":
            self._responder(200, PAGINA.replace("__ESP32_IP__", ESP32_IP),
                            "text/html")
        elif self.path == "/api/estado":
            with candado:
                ahora = time.time()
                ultimas = lecturas[-60:]
                desde = ultimas[0]["t"] if ultimas else ahora
                hoy = inicio_del_dia()
                cuerpo = json.dumps({
                    "lecturas": ultimas,
                    "hace_s": round(ahora - ultimas[-1]["t"], 1) if ultimas else None,
                    "ahora": ahora,
                    "config": config,
                    "plantas": PLANTAS,
                    "nodo": ESP32_IP,
                    "red": red,
                    "riegos": {
                        "hoy": sum(1 for r in riegos if r["t"] >= hoy),
                        "ultimo": riegos[-1] if riegos else None,
                        "marcas": [r["t"] for r in riegos if r["t"] >= desde],
                    },
                })
            self._responder(200, cuerpo)
        elif self.path == "/historial.csv":  # <-- boton "Descargar historial"
            with candado:
                if ARCHIVO_HISTORIAL.exists():
                    datos = ARCHIVO_HISTORIAL.read_bytes()
                else:
                    datos = (",".join(CAMPOS) + "\r\n").encode("utf-8")
            self._responder(200, datos, "text/csv", {
                "Content-Disposition": 'attachment; filename="historial_riego.csv"'})
        else:
            self._responder(404, json.dumps({"error": "no existe"}))

    # ------------------------------ POST -----------------------------
    def do_POST(self):
        try:
            largo = int(self.headers.get("Content-Length", 0))
        except ValueError:
            largo = -1
        if largo < 0 or largo > 2048:
            self._responder(400, json.dumps({"error": "tamano invalido"}))
            return
        cuerpo = self.rfile.read(largo) if largo else b""

        if self.path == "/datos":            # <-- la ESP32 envia sus lecturas
            self._recibir_lectura(cuerpo)
        elif self.path == "/api/regar":      # <-- boton "Regar ahora"
            codigo, texto = ordenar_riego()
            print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] Orden de riego -> "
                  f"{ESP32_IP}: {codigo} {texto}")
            self._responder(200, json.dumps({"ok": codigo == 200,
                                             "codigo": codigo,
                                             "mensaje": texto}))
        elif self.path == "/api/config":     # <-- ajustes elegidos en el dashboard
            self._cambiar_config(cuerpo)
        else:
            self._responder(404, json.dumps({"error": "no existe"}))

    def _recibir_lectura(self, cuerpo):
        try:
            d = json.loads(cuerpo)
            lectura = {
                "hora": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "ip_nodo": self.client_address[0],
                "seq": int(d.get("seq", 0)),
                "humedad": float(d["humedad"]),
                "luz": float(d["luz"]),
                "bomba": bool(d.get("bomba", False)),
                "bloqueo_s": int(d.get("bloqueo_s", 0)),
                "intervalo_s": int(d.get("intervalo_s", 5)),
                "riego_por": str(d.get("riego_por", ""))[:10],
                "t": time.time(),
            }
            bloqueo_del_nodo = int(d.get("bloqueo_cfg_s", -1))
            riego_del_nodo = int(d.get("riego_cfg_s", -1))
            perfil_del_nodo = None       # (auto, humedad minima, luz minima)
            if "auto" in d:
                perfil_del_nodo = (bool(d["auto"]), int(d.get("hum_min", -1)),
                                   int(d.get("luz_min", -1)))
        except (ValueError, KeyError, TypeError):
            self._responder(400, json.dumps({"error": "JSON invalido"}))
            return

        aviso_red = ""
        with candado:
            # Numero de secuencia: si salta, se perdieron mensajes en el camino
            seq, anterior = lectura["seq"], red["ultimo_seq"]
            if seq > 0:
                if anterior is not None and seq > anterior + 1:
                    faltan = seq - anterior - 1
                    red["perdidos"] += faltan
                    aviso_red = (f"    Se perdieron {faltan} mensaje(s): despues del "
                                 f"n.o {anterior} llego el n.o {seq}")
                elif anterior is not None and seq <= anterior:
                    red["reinicios"] += 1
                    aviso_red = "    La secuencia volvio a empezar: el nodo se reinicio"
                red["ultimo_seq"] = seq
            red["recibidos"] += 1

            bomba_antes = lecturas[-1]["bomba"] if lecturas else False
            if lectura["bomba"] and not bomba_antes:
                riegos.append({"t": lectura["t"], "hora": lectura["hora"],
                               "auto": {"auto": True, "manual": False}.get(lectura["riego_por"])})
                del riegos[:-1000]
            lecturas.append(lectura)
            del lecturas[:-MAX_PUNTOS]
            guardar_en_csv(lectura)
            bloqueo_ok = bloqueo_del_nodo < 0 or bloqueo_del_nodo == bloqueo_deseado()
            riego_ok = riego_del_nodo < 0 or riego_del_nodo == config["riego_s"]
            p = PLANTAS[config["planta"]]
            perfil_ok = perfil_del_nodo is None or perfil_del_nodo == (
                config["auto"], p["humedad_min"], p["luz_min"])

        print(f"[{lectura['hora']}] POST /datos n.o {seq} desde {lectura['ip_nodo']}: "
              f"humedad={lectura['humedad']:.0f}%  luz={lectura['luz']:.0f}%  "
              f"bomba={'ON' if lectura['bomba'] else 'OFF'}")
        if aviso_red:
            print(aviso_red)
        self._responder(200, json.dumps({"ok": True}))

        # Si el nodo se reinicio y perdio los ajustes, se los reenviamos
        if not (bloqueo_ok and riego_ok and perfil_ok):
            print("    El nodo tiene ajustes distintos a los del dashboard: "
                  "se le reenvian")
            threading.Thread(target=enviar_config_al_nodo, daemon=True).start()

        if lectura["bomba"] and not bomba_antes:
            print("    Riego " + ("automatico (lo decidio la ESP32)"
                                  if lectura["riego_por"] == "auto" else "manual (orden de la PC)"))

    def _cambiar_config(self, cuerpo):
        try:
            d = json.loads(cuerpo)
            nueva = dict(config)
            if "bloqueo_activo" in d:
                nueva["bloqueo_activo"] = bool(d["bloqueo_activo"])
            if "bloqueo_s" in d:
                nueva["bloqueo_s"] = int(d["bloqueo_s"])
            if "riego_s" in d:
                nueva["riego_s"] = int(d["riego_s"])
            if "auto" in d:
                nueva["auto"] = bool(d["auto"])
            if "planta" in d:
                nueva["planta"] = str(d["planta"])
            if (nueva["bloqueo_s"] not in OPCIONES_BLOQUEO
                    or nueva["riego_s"] not in OPCIONES_RIEGO
                    or nueva["planta"] not in PLANTAS):
                raise ValueError
        except (ValueError, KeyError, TypeError, AttributeError):
            self._responder(400, json.dumps({"error": "configuracion invalida"}))
            return
        with candado:
            config.update(nueva)
            guardar_config()
        codigo, texto = enviar_config_al_nodo()
        print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] Ajustes: planta {config['planta']}, "
              f"automatico {'si' if config['auto'] else 'no'}, riego {config['riego_s']} s, "
              f"bloqueo {str(config['bloqueo_s']) + ' s' if config['bloqueo_activo'] else 'desactivado'}"
              f" -> nodo: {codigo} {texto}")
        self._responder(200, json.dumps({"ok": True, "config": config,
                                         "nodo_ok": codigo == 200,
                                         "mensaje": texto}))


PAGINA = r"""<!DOCTYPE html>
<html lang="es">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Regador automático</title>
<style>
  :root {
    --fondo: #F1F5F0; --sup: #FFFFFF; --linea: #D9E1DA;
    --tinta: #1B2A33; --tinta2: #4F5F68;
    --agua: #1E79B8; --luz: #C96A00; --hoja: #23774A;
    --panel: #1D2B38; --panel2: #2A3B4A; --claro: #E8EEF2; --aviso: #F2B84B;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; background: var(--fondo); color: var(--tinta);
    font-family: "Segoe UI Variable Text", "Segoe UI", system-ui, -apple-system, "Helvetica Neue", Arial, sans-serif;
    font-size: 16px; line-height: 1.45;
  }
  .hoja { max-width: 1180px; margin: 0 auto; padding: 28px 24px 48px; }

  header { display: flex; flex-wrap: wrap; align-items: flex-end; justify-content: space-between; gap: 12px 24px; margin-bottom: 28px; }
  h1 { margin: 0; font-size: 34px; line-height: 1.1; font-weight: 600; letter-spacing: -0.02em; }
  .sub { margin: 6px 0 0; color: var(--tinta2); font-size: 15px; }
  .conexion { display: inline-flex; align-items: center; gap: 8px; padding: 8px 14px; border-radius: 999px; background: var(--sup); border: 1px solid var(--linea); font-size: 14px; font-weight: 600; }
  .conexion i { width: 10px; height: 10px; border-radius: 50%; background: #9AA6AD; }
  .conexion.ok i { background: var(--hoja); }

  .cuerpo { display: grid; grid-template-columns: minmax(0, 1fr) 340px; gap: 28px; align-items: start; }

  .medidas { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 0 32px; margin-bottom: 28px; }
  .medida + .medida { border-left: 1px solid var(--linea); padding-left: 32px; }
  .medida h2 { margin: 0; font-size: 15px; font-weight: 600; color: var(--tinta2); }
  .valor { font-size: clamp(60px, 9vw, 96px); line-height: 1; font-weight: 300; letter-spacing: -0.03em; font-variant-numeric: tabular-nums; margin: 6px 0 14px; }
  .valor small { font-size: 0.34em; font-weight: 400; color: var(--tinta2); margin-left: 6px; letter-spacing: 0; }
  .barra { height: 10px; border-radius: 5px; background: #DFE6E0; overflow: hidden; }
  .barra b { display: block; height: 100%; width: 0; border-radius: 5px; transition: width .5s ease; }
  .barra .agua { background: var(--agua); } .barra .luz { background: var(--luz); }
  .escala { display: flex; justify-content: space-between; font-size: 12px; color: var(--tinta2); margin-top: 4px; }

  .bloque { background: var(--sup); border: 1px solid var(--linea); border-radius: 14px; padding: 20px 22px; margin-bottom: 20px; }
  .bloque h2 { margin: 0 0 4px; font-size: 18px; font-weight: 600; }
  .leyenda { display: flex; gap: 18px; font-size: 14px; color: var(--tinta); margin-bottom: 6px; }
  .leyenda span { display: inline-flex; align-items: center; gap: 7px; }
  .leyenda i { width: 14px; height: 3px; border-radius: 2px; }
  .leyenda svg { flex: none; }
  .cab { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px 16px; margin-bottom: 6px; }
  .bloque .cab h2 { margin: 0; }
  .bajar { display: inline-flex; align-items: center; gap: 8px; padding: 9px 14px; border-radius: 10px; border: 1px solid var(--tinta); color: var(--tinta); font-size: 14px; font-weight: 600; text-decoration: none; }
  .bajar:hover { background: var(--tinta); color: #fff; }
  .red { margin: 0 0 10px; font-size: 14px; color: var(--tinta2); }
  .red strong { color: var(--tinta); font-weight: 600; }
  .medidor { position: relative; }
  .umbral { position: absolute; top: -5px; left: 0; width: 3px; height: 20px; margin-left: -1px; border-radius: 2px; background: var(--tinta); }
  .nota { margin: 8px 0 0; font-size: 13px; color: var(--tinta2); }
  .plantas { display: grid; grid-template-columns: repeat(5, minmax(0, 1fr)); gap: 10px; border: 0; padding: 0; margin: 10px 0 12px; }
  .plantas input { position: absolute; opacity: 0; }
  .plantas label { display: flex; flex-direction: column; align-items: center; gap: 2px; padding: 10px 4px 8px; border: 2px solid var(--linea); border-radius: 14px; background: #fff; cursor: pointer; font-size: 14px; font-weight: 600; }
  .plantas label svg { width: 68px; height: 68px; }
  .plantas input:checked + label { border-color: var(--hoja); background: #E6F4EA; }
  @media (max-width: 520px) { .plantas { grid-template-columns: repeat(3, minmax(0, 1fr)); } }
  .grafico { position: relative; overflow-x: auto; }
  .grafico svg { display: block; width: 100%; min-width: 540px; height: auto; }
  .globo { position: absolute; top: 8px; pointer-events: none; background: var(--panel); color: #fff; border-radius: 8px; padding: 8px 10px; font-size: 13px; line-height: 1.5; white-space: nowrap; transform: translateX(-50%); display: none; font-variant-numeric: tabular-nums; }
  .globo i { display: inline-block; width: 10px; height: 3px; border-radius: 2px; margin-right: 6px; vertical-align: middle; }
  .vacio { color: var(--tinta2); padding: 28px 0; text-align: center; }

  .tabla { overflow-x: auto; }
  table { width: 100%; border-collapse: collapse; font-size: 14px; font-variant-numeric: tabular-nums; }
  th { text-align: left; font-weight: 600; color: var(--tinta2); padding: 6px 8px; border-bottom: 1px solid var(--linea); }
  td { padding: 7px 8px; border-bottom: 1px solid #EDF1ED; }
  th, td { white-space: nowrap; }
  td.n, th.n { text-align: right; }

  .riego { background: var(--panel); color: var(--claro); border-radius: 22px; padding: 26px 24px 24px; position: sticky; top: 20px; }
  .riego h2 { margin: 0; font-size: 20px; font-weight: 600; color: #fff; }
  .estado { display: flex; align-items: center; gap: 10px; margin: 14px 0 18px; font-size: 16px; min-height: 26px; }
  .estado svg { flex: none; }
  .estado strong { color: #fff; font-weight: 600; }
  .reloj { font-size: 40px; font-weight: 300; line-height: 1; letter-spacing: -0.02em; font-variant-numeric: tabular-nums; color: #fff; margin: 0 0 18px; }
  .regar { width: 100%; min-height: 60px; border: 0; border-radius: 14px; background: #4FB3EE; color: #0C1B26; font: inherit; font-size: 19px; font-weight: 700; cursor: pointer; display: flex; align-items: center; justify-content: center; gap: 10px; transition: background .15s, transform .1s; }
  .regar:hover { background: #76C6F5; } .regar:active { transform: scale(.985); }
  .regar:disabled { background: var(--panel2); color: #9FB0BC; cursor: not-allowed; transform: none; }
  .aviso { min-height: 22px; margin: 10px 0 0; font-size: 14px; color: #C9D6DE; }
  .aviso.mal { color: #FFB4A8; }

  .seguro { border-top: 1px solid #3A4C5B; margin-top: 20px; padding-top: 20px; }
  .fila { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
  .fila label, .tit { font-size: 16px; font-weight: 600; color: #fff; }
  .fila label { cursor: pointer; }
  .tit { display: block; margin-bottom: 12px; }
  .datos { display: grid; grid-template-columns: auto 1fr; gap: 6px 12px; margin: 14px 0 0; font-size: 15px; }
  .datos dt { color: #B5C3CD; }
  .datos dd { margin: 0; color: #fff; font-weight: 600; text-align: right; font-variant-numeric: tabular-nums; }
  .seguro p { margin: 6px 0 14px; font-size: 14px; color: #B5C3CD; }
  .llave { appearance: none; -webkit-appearance: none; width: 52px; height: 30px; border-radius: 15px; background: #54677A; position: relative; cursor: pointer; margin: 0; flex: none; transition: background .15s; }
  .llave::after { content: ""; position: absolute; top: 3px; left: 3px; width: 24px; height: 24px; border-radius: 50%; background: #fff; transition: left .15s; }
  .llave:checked { background: #4FB3EE; } .llave:checked::after { left: 25px; }
  .tiempos { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 6px; border: 0; padding: 0; margin: 0; }
  .tiempos input { position: absolute; opacity: 0; }
  .tiempos label { display: block; text-align: center; padding: 11px 4px; border-radius: 10px; background: var(--panel2); color: var(--claro); font-size: 15px; font-weight: 600; cursor: pointer; border: 2px solid transparent; }
  .tiempos input:checked + label { background: #fff; color: var(--panel); }
  .tiempos:disabled label { opacity: .45; cursor: not-allowed; }
  :focus-visible, .tiempos input:focus-visible + label, .plantas input:focus-visible + label { outline: 3px solid #F2B84B; outline-offset: 2px; }

  @media (max-width: 900px) { .cuerpo { grid-template-columns: minmax(0, 1fr); } .riego { position: static; order: -1; } }
  @media (max-width: 520px) { .medidas { grid-template-columns: minmax(0, 1fr); gap: 24px; } .medida + .medida { border-left: 0; padding-left: 0; } h1 { font-size: 28px; } }
  @media (prefers-reduced-motion: reduce) { * { transition: none !important; } }
</style>
</head>
<body>
<div class="hoja">
  <header>
    <div>
      <h1>Regador automático</h1>
      <p class="sub">El nodo ESP32 (__ESP32_IP__) envía sus lecturas a esta PC</p>
    </div>
    <div class="conexion" id="conexion"><i></i><span id="conexionTxt">Esperando al nodo</span></div>
  </header>

  <div class="cuerpo">
    <main>
      <section class="medidas" aria-label="Lecturas actuales">
        <div class="medida">
          <h2>Humedad del suelo</h2>
          <div class="valor"><span id="hum">--</span><small>%</small></div>
          <div class="medidor"><div class="barra"><b class="agua" id="barraHum"></b></div><i class="umbral" id="umbralHum"></i></div>
          <div class="escala"><span>seco</span><span>mojado</span></div>
          <p class="nota" id="notaHum"></p>
        </div>
        <div class="medida">
          <h2>Luz ambiente</h2>
          <div class="valor"><span id="luz">--</span><small>%</small></div>
          <div class="medidor"><div class="barra"><b class="luz" id="barraLuz"></b></div><i class="umbral" id="umbralLuz"></i></div>
          <div class="escala"><span>oscuro</span><span>pleno sol</span></div>
          <p class="nota" id="notaLuz"></p>
        </div>
      </section>

      <section class="bloque">
        <h2>Tipo de planta</h2>
        <fieldset class="plantas" id="plantas" aria-label="Tipo de planta"></fieldset>
        <p class="red" id="perfil"></p>
      </section>

      <section class="bloque">
        <h2>Historial</h2>
        <div class="leyenda">
          <span><i style="background: var(--agua)"></i>Humedad</span>
          <span><i style="background: var(--luz)"></i>Luz</span>
          <span><svg aria-hidden="true" width="10" height="14" viewBox="0 0 10 14"><path d="M5 0 C2 5 0 7 0 9.5 a5 5 0 0 0 10 0 C10 7 8 5 5 0 Z" fill="#1B2A33"/></svg>Riego</span>
        </div>
        <div class="grafico" id="grafico">
          <div class="vacio" id="vacio">Todavía no llegó ninguna lectura. Encendé la ESP32 y revisá que envíe a la IP de esta PC.</div>
          <div class="globo" id="globo"></div>
        </div>
      </section>

      <section class="bloque">
        <div class="cab">
          <h2>Últimas lecturas recibidas</h2>
          <a class="bajar" href="/historial.csv" download="historial_riego.csv">
            <svg aria-hidden="true" width="14" height="14" viewBox="0 0 14 14"><path d="M7 1v8M3.5 6L7 9.5 10.5 6M1.5 12.5h11" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>
            Descargar historial (CSV)
          </a>
        </div>
        <p class="red" id="red"></p>
        <div class="tabla"><table>
          <thead><tr><th class="n">N.º de secuencia</th><th>Hora</th><th>Nodo</th><th class="n">Humedad</th><th class="n">Luz</th><th>Bomba</th></tr></thead>
          <tbody id="tabla"></tbody>
        </table></div>
      </section>
    </main>

    <aside class="riego" aria-label="Control de riego">
      <h2>Riego</h2>
      <div class="estado" id="estado"></div>
      <div class="reloj" id="reloj" hidden></div>
      <button class="regar" id="regar" type="button">
        <svg aria-hidden="true" width="18" height="22" viewBox="0 0 18 22"><path d="M9 1 C4 8 1 12 1 15 a8 8 0 0 0 16 0 C17 12 14 8 9 1 Z" fill="currentColor"/></svg>
        Regar ahora
      </button>
      <p class="aviso" id="aviso" role="status"></p>
      <dl class="datos">
        <dt>Último riego</dt><dd id="ultimo">Todavía no regó</dd>
        <dt>Riegos de hoy</dt><dd id="hoy">0</dd>
      </dl>

      <div class="seguro">
        <div class="fila">
          <label for="auto">Riego automático</label>
          <input class="llave" id="auto" type="checkbox" role="switch">
        </div>
        <p style="margin-bottom: 0">La ESP32 riega sola según el perfil de la planta, aunque se corte la red.</p>
      </div>

      <div class="seguro">
        <span class="tit" id="titDur">Duración del riego</span>
        <fieldset class="tiempos" id="duraciones" aria-labelledby="titDur">
          <input type="radio" name="d" id="d3" value="3"><label for="d3">3 s</label>
          <input type="radio" name="d" id="d5" value="5"><label for="d5">5 s</label>
          <input type="radio" name="d" id="d10" value="10"><label for="d10">10 s</label>
        </fieldset>
      </div>

      <div class="seguro">
        <div class="fila">
          <label for="llave">Bloqueo de seguridad</label>
          <input class="llave" id="llave" type="checkbox" role="switch">
        </div>
        <p>Después de cada riego, la bomba no puede volver a encenderse hasta que pase este tiempo.</p>
        <fieldset class="tiempos" id="tiempos">
          <input type="radio" name="t" id="t60" value="60"><label for="t60">1 min</label>
          <input type="radio" name="t" id="t3600" value="3600"><label for="t3600">1 hora</label>
          <input type="radio" name="t" id="t28800" value="28800"><label for="t28800">8 horas</label>
        </fieldset>
        <p class="aviso" id="avisoCfg" role="status"></p>
      </div>
    </aside>
  </div>
</div>

<script>
  const $ = id => document.getElementById(id);
  const NS = "http://www.w3.org/2000/svg";
  const ICONOS = {
    listo: '<svg aria-hidden="true" width="22" height="22" viewBox="0 0 22 22"><circle cx="11" cy="11" r="10" fill="#5BD08A"/><path d="M6 11.5l3.2 3.2L16 8" fill="none" stroke="#10301F" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    regando: '<svg aria-hidden="true" width="22" height="22" viewBox="0 0 22 22"><path d="M11 1 C6 8 3 11 3 14.5 a8 8 0 0 0 16 0 C19 11 16 8 11 1 Z" fill="#4FB3EE"/></svg>',
    bloqueado: '<svg aria-hidden="true" width="22" height="22" viewBox="0 0 22 22"><rect x="3" y="9" width="16" height="12" rx="3" fill="#F2B84B"/><path d="M7 9 V6.5 a4 4 0 0 1 8 0 V9" fill="none" stroke="#F2B84B" stroke-width="2.4"/></svg>'
  };
  // Dibujos de cada tipo de planta
  const MACETA = '<rect x="18" y="42" width="28" height="5" rx="2" fill="#E88752"/><path d="M20 47 H44 L41 60 H23 Z" fill="#D9703F"/>';
  const HOJA = 'M0 6 C-8 0 -6 -8 0 -4 C6 -8 8 0 0 6 Z';
  const DIBUJOS = {
    prueba: '<path d="M32 42 V27" stroke="#2E8B57" stroke-width="3" stroke-linecap="round"/><path d="M32 30 Q21 29 19 17 Q31 19 32 30 Z" fill="#57C27A"/><path d="M32 30 Q43 29 45 17 Q33 19 32 30 Z" fill="#45B36B"/>',
    suculenta: [-58, 58, -30, 30, 0].map((g, i) => '<path d="M32 43 Q24 30 32 14 Q40 30 32 43 Z" fill="' + ["#5FB58F", "#5FB58F", "#7BC8A4", "#7BC8A4", "#9ADBBC"][i] + '" transform="rotate(' + g + ' 32 43)"/>').join(""),
    potus: '<path d="M32 42 C29 34 38 30 34 20 M38 44 C48 45 52 50 51 55" fill="none" stroke="#2E8B57" stroke-width="2.5" stroke-linecap="round"/>'
      + [[23, 31, -30, "#3FA35F"], [43, 29, 30, "#57C27A"], [33, 15, 0, "#3FA35F"], [51, 57, 160, "#57C27A"]].map(h => '<path d="' + HOJA + '" fill="' + h[3] + '" transform="translate(' + h[0] + ' ' + h[1] + ') rotate(' + h[2] + ') scale(1.15)"/>').join(""),
    tomate: '<path d="M32 42 V12 M32 34 L22 28 M32 26 L42 22 M32 36 L41 34" fill="none" stroke="#2E8B57" stroke-width="2.5" stroke-linecap="round"/><ellipse cx="25" cy="16" rx="7" ry="4" fill="#57C27A" transform="rotate(-25 25 16)"/><ellipse cx="39" cy="14" rx="7" ry="4" fill="#45B36B" transform="rotate(25 39 14)"/><circle cx="21" cy="31" r="5.5" fill="#E5484D"/><circle cx="44" cy="24" r="5" fill="#E5484D"/><circle cx="43" cy="37" r="4.5" fill="#F0723A"/>',
    helecho: [[8, 26, 22, 20], [17, 10, 26, 18], [32, 5, 32, 20], [47, 10, 38, 18], [56, 26, 42, 20]].map(f => '<path d="M32 43 Q' + f[2] + ' ' + f[3] + ' ' + f[0] + ' ' + f[1] + '" fill="none" stroke="#3FA35F" stroke-width="7" stroke-dasharray="2.2 1.6"/><path d="M32 43 Q' + f[2] + ' ' + f[3] + ' ' + f[0] + ' ' + f[1] + '" fill="none" stroke="#2E8B57" stroke-width="1.2"/>').join("")
  };

  function armarPlantas(plantas) {
    const caja = $("plantas");
    Object.keys(plantas).forEach(id => {
      const radio = document.createElement("input");
      radio.type = "radio"; radio.name = "p"; radio.id = "p_" + id; radio.value = id;
      radio.addEventListener("change", guardarAjustes);
      const label = document.createElement("label");
      label.htmlFor = radio.id;
      label.innerHTML = '<svg aria-hidden="true" viewBox="0 0 64 64">' + (DIBUJOS[id] || DIBUJOS.prueba) + MACETA + '</svg>';
      label.appendChild(document.createTextNode(plantas[id].nombre));
      caja.appendChild(radio); caja.appendChild(label);
    });
  }

  let estado = null, recibido = 0, enviando = false, guardando = false, borrarAviso = 0;

  function duracion(s) {
    s = Math.max(0, Math.round(s));
    const dos = n => String(n).padStart(2, "0");
    if (s >= 3600) return Math.floor(s / 3600) + " h " + dos(Math.floor(s % 3600 / 60)) + " min";
    if (s >= 60) return Math.floor(s / 60) + " min " + dos(s % 60) + " s";
    return s + " s";
  }
  const haceS = () => estado.hace_s + (Date.now() - recibido) / 1000;

  async function consultar() {
    try {
      const r = await fetch("/api/estado");
      estado = await r.json();
      recibido = Date.now();
      pintar(true);
    } catch (e) {
      $("conexion").className = "conexion";
      $("conexionTxt").textContent = "El servidor no responde";
    }
  }

  function pintar(completo) {
    const cfg = estado.config, ls = estado.lecturas;
    if (completo && !guardando) {
      $("llave").checked = cfg.bloqueo_activo;
      $("t" + cfg.bloqueo_s).checked = true;
      $("tiempos").disabled = !cfg.bloqueo_activo;
      $("d" + cfg.riego_s).checked = true;
      $("auto").checked = cfg.auto;
      if (!$("plantas").children.length) armarPlantas(estado.plantas);
      const elegida = $("p_" + cfg.planta);
      if (elegida) elegida.checked = true;
    }
    const perfil = estado.plantas[cfg.planta];
    $("umbralHum").style.left = perfil.humedad_min + "%";
    $("umbralLuz").style.left = perfil.luz_min + "%";
    $("notaHum").textContent = "La marca indica el mínimo de " + perfil.nombre.toLowerCase() + ": riega por debajo de " + perfil.humedad_min + " %";
    $("notaLuz").textContent = perfil.luz_min > 0 ? "Riega solo con al menos " + perfil.luz_min + " % de luz" : "Riega con cualquier nivel de luz";
    $("perfil").textContent = perfil.nombre + ": " + perfil.nota + ". "
      + (cfg.auto ? "La ESP32 riega sola cuando la humedad baja de " + perfil.humedad_min + " %"
                    + (perfil.luz_min > 0 ? " y hay al menos " + perfil.luz_min + " % de luz." : ".")
                  : "El riego automático está desactivado: solo riega con el botón.");
    const rg = estado.riegos;
    $("hoy").textContent = rg.hoy;
    if (rg.ultimo) {
      const pasaron = estado.ahora - rg.ultimo.t + (Date.now() - recibido) / 1000;
      const tipo = rg.ultimo.auto === true ? " (automático)" : rg.ultimo.auto === false ? " (manual)" : "";
      $("ultimo").textContent = (pasaron < 86400 ? rg.ultimo.hora.slice(11) + ", hace " + duracion(pasaron)
                                                 : rg.ultimo.hora.slice(0, 16)) + tipo;
    }
    if (ls.length === 0) {
      $("estado").innerHTML = "<span>Sin datos del nodo todavía</span>";
      return;
    }
    const u = ls[ls.length - 1], hace = haceS();

    const enLinea = hace < 2.5 * u.intervalo_s + 5;
    $("conexion").className = "conexion" + (enLinea ? " ok" : "");
    $("conexionTxt").textContent = enLinea ? "Nodo en línea, último dato hace " + duracion(hace)
                                           : "Sin datos del nodo hace " + duracion(hace);

    const resto = u.bomba ? 0 : Math.max(0, u.bloqueo_s - hace);
    const btn = $("regar"), reloj = $("reloj");
    if (u.bomba) {
      $("estado").innerHTML = ICONOS.regando + "<span><strong>Regando</strong>, la bomba está encendida</span>";
      reloj.hidden = true;
    } else if (resto > 0) {
      $("estado").innerHTML = ICONOS.bloqueado + "<span><strong>Bloqueado</strong>, se habilita en</span>";
      reloj.hidden = false; reloj.textContent = duracion(resto);
    } else {
      $("estado").innerHTML = ICONOS.listo + "<span><strong>Lista para regar</strong>, bomba apagada</span>";
      reloj.hidden = true;
    }
    btn.disabled = enviando || u.bomba || resto > 0;

    if (!completo) return;
    $("hum").textContent = Math.round(u.humedad);
    $("luz").textContent = Math.round(u.luz);
    $("barraHum").style.width = Math.min(100, Math.max(0, u.humedad)) + "%";
    $("barraLuz").style.width = Math.min(100, Math.max(0, u.luz)) + "%";
    graficar(ls, rg.marcas);

    const r = estado.red, info = $("red");
    info.replaceChildren();
    const fuerte = txt => { const b = document.createElement("strong"); b.textContent = txt; info.appendChild(b); };
    fuerte(r.recibidos + " mensajes recibidos");
    info.appendChild(document.createTextNode(" desde que arrancó el servidor, "));
    fuerte(r.perdidos === 0 ? "ninguno perdido" : r.perdidos + (r.perdidos === 1 ? " perdido" : " perdidos"));
    info.appendChild(document.createTextNode(r.reinicios ? ". El nodo se reinició " + r.reinicios + (r.reinicios === 1 ? " vez." : " veces.") : "."));

    const tabla = $("tabla");
    tabla.replaceChildren();
    ls.slice(-8).reverse().forEach(l => {
      const tr = document.createElement("tr");
      [[l.seq || "-", "n"], [l.hora.slice(11), ""], [l.ip_nodo, ""], [Math.round(l.humedad) + " %", "n"],
       [Math.round(l.luz) + " %", "n"], [l.bomba ? "Encendida" : "Apagada", ""]].forEach(([txt, cls]) => {
        const td = document.createElement("td");
        td.textContent = txt; if (cls) td.className = cls;
        tr.appendChild(td);
      });
      tabla.appendChild(tr);
    });
  }

  // ---------------------------- Gráfico ----------------------------
  const W = 760, H = 284, ML = 34, MR = 112, MT = 28, MB = 26;
  let puntos = [];

  function nodo(tag, attrs, padre) {
    const e = document.createElementNS(NS, tag);
    for (const k in attrs) e.setAttribute(k, attrs[k]);
    if (padre) padre.appendChild(e);
    return e;
  }

  function graficar(ls, marcas) {
    const caja = $("grafico");
    $("vacio").style.display = "none";
    const viejo = caja.querySelector("svg");
    if (viejo) viejo.remove();
    const svg = nodo("svg", { viewBox: "0 0 " + W + " " + H, role: "img",
      "aria-label": "Humedad y luz de las últimas lecturas, de 0 a 100 por ciento" });

    const t0 = ls[0].t, t1 = ls[ls.length - 1].t, rango = Math.max(1, t1 - t0);
    const X = t => ML + (t - t0) / rango * (W - ML - MR);
    const Y = v => MT + (1 - Math.min(100, Math.max(0, v)) / 100) * (H - MT - MB);

    [0, 25, 50, 75, 100].forEach(v => {
      nodo("line", { x1: ML, x2: W - MR, y1: Y(v), y2: Y(v), stroke: v === 0 ? "#B9C4BC" : "#E6ECE7", "stroke-width": 1 }, svg);
      if (v % 50 === 0) {
        const t = nodo("text", { x: ML - 8, y: Y(v) + 4, "text-anchor": "end", "font-size": 12, fill: "#4F5F68" }, svg);
        t.textContent = v;
      }
    });
    const ini = nodo("text", { x: ML, y: H - 6, "font-size": 12, fill: "#4F5F68" }, svg);
    ini.textContent = ls[0].hora.slice(11);
    const fin = nodo("text", { x: W - MR, y: H - 6, "text-anchor": "end", "font-size": 12, fill: "#4F5F68" }, svg);
    fin.textContent = ls[ls.length - 1].hora.slice(11);

    // Marcas de riego: una línea vertical con una gota cada vez que se encendió la bomba
    marcas.forEach(t => {
      if (t < t0 || t > t1) return;
      const x = X(t);
      nodo("line", { x1: x, x2: x, y1: MT - 4, y2: H - MB, stroke: "#1B2A33", "stroke-width": 1.5, opacity: 0.55 }, svg);
      nodo("path", { d: "M" + x + " " + (MT - 22) + " c-3 5 -5 7 -5 9.5 a5 5 0 0 0 10 0 c0 -2.5 -2 -4.5 -5 -9.5 Z", fill: "#1B2A33" }, svg);
    });

    puntos = ls.map(l => ({ x: X(l.t), yh: Y(l.humedad), yl: Y(l.luz), l }));
    const series = [["yh", "#1E79B8"], ["yl", "#C96A00"]];
    series.forEach(([k, color]) => {
      nodo("polyline", { points: puntos.map(p => p.x.toFixed(1) + "," + p[k].toFixed(1)).join(" "),
        fill: "none", stroke: color, "stroke-width": 2, "stroke-linejoin": "round", "stroke-linecap": "round" }, svg);
    });

    // Etiquetas directas al final de cada línea (separadas si quedan encimadas)
    const ult = puntos[puntos.length - 1];
    let eh = ult.yh, el = ult.yl;
    if (Math.abs(eh - el) < 18) { const m = (eh + el) / 2; if (eh <= el) { eh = m - 9; el = m + 9; } else { eh = m + 9; el = m - 9; } }
    [["yh", "#1E79B8", eh, "Humedad " + Math.round(ult.l.humedad) + " %"],
     ["yl", "#C96A00", el, "Luz " + Math.round(ult.l.luz) + " %"]].forEach(([k, color, ey, txt]) => {
      nodo("circle", { cx: ult.x, cy: ult[k], r: 5, fill: color, stroke: "#fff", "stroke-width": 2 }, svg);
      const t = nodo("text", { x: ult.x + 12, y: ey + 4, "font-size": 13, "font-weight": 600, fill: "#1B2A33" }, svg);
      t.textContent = txt;
    });

    // Capa de lectura: línea vertical y puntos que siguen al mouse
    const guia = nodo("g", { visibility: "hidden" }, svg);
    const vert = nodo("line", { y1: MT, y2: H - MB, stroke: "#1B2A33", "stroke-width": 1, "stroke-dasharray": "3 3" }, guia);
    const ph = nodo("circle", { r: 5, fill: "#1E79B8", stroke: "#fff", "stroke-width": 2 }, guia);
    const pl = nodo("circle", { r: 5, fill: "#C96A00", stroke: "#fff", "stroke-width": 2 }, guia);
    const zona = nodo("rect", { x: ML, y: 0, width: W - ML - MR, height: H, fill: "transparent" }, svg);
    const globo = $("globo");
    zona.addEventListener("mousemove", ev => {
      const r = svg.getBoundingClientRect(), x = (ev.clientX - r.left) * W / r.width;
      let p = puntos[0];
      puntos.forEach(q => { if (Math.abs(q.x - x) < Math.abs(p.x - x)) p = q; });
      vert.setAttribute("x1", p.x); vert.setAttribute("x2", p.x);
      ph.setAttribute("cx", p.x); ph.setAttribute("cy", p.yh);
      pl.setAttribute("cx", p.x); pl.setAttribute("cy", p.yl);
      guia.setAttribute("visibility", "visible");
      globo.replaceChildren();
      [[null, p.l.hora.slice(11)], ["#4FB3EE", "Humedad " + Math.round(p.l.humedad) + " %"],
       ["#F2B84B", "Luz " + Math.round(p.l.luz) + " %"],
       [null, p.l.bomba ? "Bomba encendida" : "Bomba apagada"]].forEach(([color, txt]) => {
        const fila = document.createElement("div");
        if (color) { const i = document.createElement("i"); i.style.background = color; fila.appendChild(i); }
        fila.appendChild(document.createTextNode(txt));
        globo.appendChild(fila);
      });
      globo.style.display = "block";
      globo.style.left = Math.min(88, Math.max(12, p.x / W * 100)) + "%";
    });
    zona.addEventListener("mouseleave", () => { guia.setAttribute("visibility", "hidden"); globo.style.display = "none"; });
    caja.insertBefore(svg, globo);
  }

  // ---------------------------- Acciones ----------------------------
  $("regar").addEventListener("click", async () => {
    const aviso = $("aviso");
    enviando = true; $("regar").disabled = true;
    aviso.className = "aviso"; aviso.textContent = "Enviando la orden al nodo";
    try {
      const r = await fetch("/api/regar", { method: "POST" });
      const d = await r.json();
      aviso.textContent = d.mensaje;
      aviso.className = "aviso" + (d.ok ? "" : " mal");
    } catch (e) {
      aviso.textContent = "No se pudo hablar con el servidor. Revisá que siga corriendo.";
      aviso.className = "aviso mal";
    }
    enviando = false;
    consultar();
    clearTimeout(borrarAviso);
    borrarAviso = setTimeout(() => { aviso.textContent = ""; }, 8000);
  });

  async function guardarAjustes() {
    const aviso = $("avisoCfg"), activo = $("llave").checked;
    const elegido = document.querySelector('input[name="t"]:checked');
    const segundos = document.querySelector('input[name="d"]:checked');
    const planta = document.querySelector('input[name="p"]:checked');
    $("tiempos").disabled = !activo;
    guardando = true; aviso.className = "aviso"; aviso.textContent = "Guardando";
    try {
      const r = await fetch("/api/config", { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ bloqueo_activo: activo, bloqueo_s: Number(elegido ? elegido.value : 60),
                               riego_s: Number(segundos ? segundos.value : 5),
                               auto: $("auto").checked, planta: planta ? planta.value : estado.config.planta }) });
      const d = await r.json();
      if (!d.ok) throw new Error();
      aviso.textContent = d.nodo_ok ? "Cambio aplicado en el nodo"
                                    : "Guardado en la PC. El nodo lo va a tomar cuando vuelva a conectarse.";
    } catch (e) {
      aviso.textContent = "No se pudo guardar. Revisá que el servidor siga corriendo.";
      aviso.className = "aviso mal";
    }
    guardando = false;
    consultar();
  }
  $("llave").addEventListener("change", guardarAjustes);
  $("auto").addEventListener("change", guardarAjustes);
  document.querySelectorAll('input[name="t"], input[name="d"]').forEach(e => e.addEventListener("change", guardarAjustes));

  setInterval(consultar, 2000);
  setInterval(() => { if (estado) pintar(false); }, 1000);
  consultar();
</script>
</body>
</html>
"""


if __name__ == "__main__":
    cargar_config()
    cargar_historial()
    servidor = ThreadingHTTPServer(("0.0.0.0", PUERTO), Manejador)
    print(f"Servidor escuchando en el puerto {PUERTO} (TCP)")
    mi_ip = ip_local()               # IP real de esta PC en la red del nodo
    print(f"  Dashboard:        http://{mi_ip}:{PUERTO}/")
    print(f"  La ESP32 envia a: http://{mi_ip}:{PUERTO}/datos")
    print("  --> En el sketch, URL_SERVIDOR tiene que ser exactamente esa direccion.")
    print(f"  Nodo ESP32:       {ESP32_IP}")
    print(f"  Planta:           {PLANTAS[config['planta']]['nombre']} "
          f"(riego automatico {'activado' if config['auto'] else 'desactivado'})")
    print(f"  Riego:            {config['riego_s']} s")
    print(f"  Bloqueo:          "
          f"{str(config['bloqueo_s']) + ' s' if config['bloqueo_activo'] else 'desactivado'}")
    print("Ctrl+C para salir\n")
    try:
        servidor.serve_forever()
    except KeyboardInterrupt:
        print("\nServidor detenido.")
