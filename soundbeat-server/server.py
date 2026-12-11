#!/usr/bin/env python3
"""
SoundBeat Micro-Servidor de Audio (yt-dlp + HTTP Range Streaming)
-----------------------------------------------------------------
Requisitos:
    pip install -U "yt-dlp[default]"

Ejecución:
    python server.py
"""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs
import urllib.request
import urllib.error
import subprocess
import threading
import platform
import zipfile
import shutil
import socket
import json
import time
import sys
import os

# Asegurar que /tmp esté en PATH para detectar binarios como /tmp/deno
if "/tmp" not in os.environ.get("PATH", ""):
    os.environ["PATH"] = "/tmp:" + os.environ.get("PATH", "")

try:
    import yt_dlp
except ImportError:
    print("[ERROR] No tienes instalado 'yt-dlp'.")
    print("Ejecuta en tu terminal:  pip install -U \"yt-dlp[default]\"")
    sys.exit(1)

HOST = "0.0.0.0"
PORT = int(os.environ.get("PORT", "5000"))
CACHE_TTL_SECONDS = 90 * 60  # 90 minutos

STREAM_CACHE = {}
CACHE_LOCK = threading.Lock()
DENO_LOCK = threading.Lock()


def asegurar_js_runtime():
    """Instala Deno en /tmp/deno si no hay runtime JS (necesario para yt-dlp en Render)."""
    if shutil.which("deno") or shutil.which("node") or shutil.which("bun") or shutil.which("qjs"):
        return shutil.which("deno") or shutil.which("node") or shutil.which("bun") or shutil.which("qjs")

    if platform.system().lower() != "linux" or platform.machine().lower() not in ("x86_64", "amd64"):
        return None

    with DENO_LOCK:
        deno_bin = "/tmp/deno"
        if os.path.isfile(deno_bin) and os.access(deno_bin, os.X_OK):
            return deno_bin

        zip_path = "/tmp/deno.zip"
        url = "https://github.com/denoland/deno/releases/latest/download/deno-x86_64-unknown-linux-gnu.zip"
        try:
            print("[INFO] Descargando runtime JS (Deno) para yt-dlp...")
            urllib.request.urlretrieve(url, zip_path)
            with zipfile.ZipFile(zip_path, "r") as zf:
                zf.extract("deno", "/tmp")
            os.chmod(deno_bin, 0o755)
            if os.path.exists(zip_path):
                os.remove(zip_path)
            print("[INFO] Deno instalado correctamente en /tmp/deno")
            return deno_bin
        except Exception as e:
            print(f"[WARN] No se pudo instalar Deno automáticamente: {e}")
            return None


def obtener_ip_local():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def _obtener_cookiefile(forzar_copia: bool = False):
    secret_path = "/etc/secrets/cookies.txt"
    tmp_path = "/tmp/cookies.txt"
    if os.path.isfile(secret_path):
        if forzar_copia or not os.path.isfile(tmp_path) or os.path.getsize(tmp_path) == 0:
            shutil.copyfile(secret_path, tmp_path)
        return tmp_path

    rutas = (
        "cookies.txt",
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "cookies.txt"),
    )
    for ruta in rutas:
        if os.path.isfile(ruta):
            return ruta
    return None


class _YtdlpLogger:
    def __init__(self):
        self.messages = []

    def debug(self, msg):
        pass

    def warning(self, msg):
        self.messages.append(f"WARN: {msg}")

    def error(self, msg):
        self.messages.append(f"ERROR: {msg}")


def _construir_intentos_ydl(cookie_file):
    base = {
        "format": "bestaudio[ext=m4a]/bestaudio[acodec*=mp4a]/bestaudio/best/18",
        "quiet": True,
        "no_warnings": False,
        "noplaylist": True,
        "extract_flat": False,
        "geo_bypass": True,
        "force_ipv4": True,
    }

    intentos = []
    if cookie_file:
        opt1 = dict(base)
        opt1["cookiefile"] = cookie_file
        intentos.append(("cookies_default", opt1))

        opt2 = dict(base)
        opt2["cookiefile"] = cookie_file
        opt2["extractor_args"] = {"youtube": {"player_client": ["web", "mweb", "tv"]}}
        intentos.append(("cookies_web_tv", opt2))

    opt3 = dict(base)
    opt3["extractor_args"] = {"youtube": {"player_client": ["tv", "android_vr", "ios"]}}
    intentos.append(("sin_cookies_tv_vr", opt3))

    return intentos


def extraer_info_audio(video_id: str, forzar_refresco: bool = False):
    now = time.time()
    if not forzar_refresco:
        with CACHE_LOCK:
            cached = STREAM_CACHE.get(video_id)
            if cached and (now - cached["ts"]) < CACHE_TTL_SECONDS:
                return cached

    asegurar_js_runtime()
    watch_url = f"https://www.youtube.com/watch?v={video_id}"
    cookie_file = _obtener_cookiefile()

    ultimo_error = None
    logs_acumulados = []

    for nombre_perfil, ydl_opts in _construir_intentos_ydl(cookie_file):
        logger = _YtdlpLogger()
        opts = dict(ydl_opts)
        opts["logger"] = logger
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(watch_url, download=False)
                if not info:
                    continue

                stream_url = info.get("url")
                if not stream_url and info.get("requested_formats"):
                    stream_url = info["requested_formats"][0].get("url")

                if not stream_url:
                    continue

                ext = info.get("ext", "m4a")
                protocol = info.get("protocol", "https")
                if ext in ("m4a", "mp4"):
                    mime = "audio/mp4"
                elif ext == "webm":
                    mime = "audio/webm"
                else:
                    mime = "audio/mpeg"

                data = {
                    "video_id": video_id,
                    "title": info.get("title", video_id),
                    "url": stream_url,
                    "headers": info.get("http_headers") or {},
                    "mime": mime,
                    "ext": ext,
                    "protocol": protocol,
                    "filesize": info.get("filesize") or info.get("filesize_approx"),
                    "profile": nombre_perfil,
                    "ts": now,
                }

                with CACHE_LOCK:
                    STREAM_CACHE[video_id] = data
                return data
        except Exception as e:
            ultimo_error = str(e)
            logs_acumulados.extend(logger.messages[-3:])
            print(f"[WARN] Perfil '{nombre_perfil}' falló para {video_id}: {e}")

    detalle = f"{ultimo_error}"
    if logs_acumulados:
        detalle += " | " + " ; ".join(logs_acumulados[-4:])
    raise RuntimeError(detalle or "No se pudo extraer audio con ningún perfil")


class SoundBeatHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        print(f"[{time.strftime('%H:%M:%S')}] {self.address_string()} - {format % args}")

    def _enviar_json(self, code: int, payload: dict):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def do_HEAD(self):
        self._procesar_peticion(solo_headers=True)

    def do_GET(self):
        self._procesar_peticion(solo_headers=False)

    def _procesar_peticion(self, solo_headers: bool):
        parsed = urlparse(self.path)
        ruta = parsed.path
        params = parse_qs(parsed.query)

        if ruta in ("/", "/health"):
            self._enviar_json(200, {
                "status": "ok",
                "service": "SoundBeat Audio Server",
                "yt_dlp_version": yt_dlp.version.__version__,
                "cookie_loaded": bool(_obtener_cookiefile()),
                "js_runtime": shutil.which("deno") or shutil.which("node") or "none",
            })
            return

        if ruta == "/stream":
            video_id = params.get("id", [""])[0].strip()
            if not video_id:
                self._enviar_json(400, {"error": "Falta el parametro ?id=VIDEO_ID"})
                return
            self._servir_audio(video_id, solo_headers)
            return

        self._enviar_json(404, {"error": "Ruta no encontrada"})

    def _servir_audio(self, video_id: str, solo_headers: bool):
        try:
            info = extraer_info_audio(video_id)
        except Exception as e:
            print(f"[ERROR] yt-dlp falló para {video_id}: {e}")
            self._enviar_json(502, {"error": str(e)})
            return

        if not info or not info.get("url"):
            self._enviar_json(404, {"error": "No se encontró stream de audio"})
            return

        # Si es un stream progresivo HTTP/HTTPS directo, retransmitimos con soporte de Range (adelantar/retroceder)
        if info["protocol"] in ("http", "https"):
            ok = self._proxy_http_con_range(info, solo_headers)
            if ok:
                return
            # Si falló (ej. URL expirada o 403), invalidamos caché e intentamos pipe directo con yt-dlp
            with CACHE_LOCK:
                STREAM_CACHE.pop(video_id, None)

        self._stream_via_ytdlp_pipe(video_id, info.get("mime", "audio/mp4"), solo_headers)

    def _proxy_http_con_range(self, info: dict, solo_headers: bool) -> bool:
        req_headers = dict(info.get("headers") or {})
        req_headers.setdefault(
            "User-Agent",
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/133.0.0.0 Safari/537.36",
        )

        client_range = self.headers.get("Range")
        if client_range:
            req_headers["Range"] = client_range
        else:
            req_headers["Range"] = "bytes=0-"

        req = urllib.request.Request(
            info["url"],
            headers=req_headers,
            method="HEAD" if solo_headers else "GET",
        )

        try:
            resp = urllib.request.urlopen(req, timeout=15)
        except urllib.error.HTTPError as e:
            print(f"[WARN] Upstream HTTP {e.code} para {info['video_id']}, cambiando a modo pipe yt-dlp...")
            return False
        except Exception as e:
            print(f"[WARN] Error conectando upstream para {info['video_id']}: {e}")
            return False

        try:
            status = resp.getcode()
            content_type = resp.headers.get("Content-Type") or info.get("mime", "audio/mp4")
            content_length = resp.headers.get("Content-Length")
            content_range = resp.headers.get("Content-Range")

            self.send_response(status)
            self.send_header("Content-Type", content_type)
            if content_length:
                self.send_header("Content-Length", content_length)
            if content_range:
                self.send_header("Content-Range", content_range)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Connection", "close")
            self.end_headers()

            if not solo_headers:
                while True:
                    chunk = resp.read(32768)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                self.wfile.flush()
            return True
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            # El reproductor cerró la conexión al cambiar de canción o adelantar
            return True
        except Exception as e:
            print(f"[WARN] Interrupción durante streaming de {info['video_id']}: {e}")
            return True
        finally:
            try:
                resp.close()
            except Exception:
                pass

    def _stream_via_ytdlp_pipe(self, video_id: str, mime: str, solo_headers: bool):
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Connection", "close")
        self.end_headers()

        if solo_headers:
            return

        watch_url = f"https://www.youtube.com/watch?v={video_id}"
        cookie_file = _obtener_cookiefile()

        cmd = [
            sys.executable,
            "-m",
            "yt_dlp",
            "-f",
            "bestaudio[ext=m4a]/bestaudio/best/18",
            "--no-playlist",
            "--force-ipv4",
            "--quiet",
            "-o",
            "-",
            watch_url,
        ]

        if cookie_file:
            cmd.insert(-1, "--cookies")
            cmd.insert(-1, cookie_file)
        else:
            cmd.insert(-1, "--extractor-args")
            cmd.insert(-1, "youtube:player_client=tv,android_vr,ios")

        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            while True:
                chunk = proc.stdout.read(32768)
                if not chunk:
                    break
                self.wfile.write(chunk)
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        finally:
            try:
                proc.kill()
            except Exception:
                pass


if __name__ == "__main__":
    _obtener_cookiefile(forzar_copia=True)
    threading.Thread(target=asegurar_js_runtime, daemon=True).start()
    ip_lan = obtener_ip_local()
    server = ThreadingHTTPServer((HOST, PORT), SoundBeatHandler)
    print("=" * 64)
    print("  SoundBeat Audio Server iniciado correctamente")
    print(f"  - Prueba en navegador PC : http://127.0.0.1:{PORT}/health")
    print(f"  - URL Emulador Android   : http://10.0.2.2:{PORT}")
    print(f"  - URL Celular Wi-Fi      : http://{ip_lan}:{PORT}")
    print("=" * 64)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nServidor detenido.")
        server.server_close()
