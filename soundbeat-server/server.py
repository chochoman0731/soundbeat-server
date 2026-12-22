import gc
import logging
import os
import re
import shutil
import threading
import time

import requests
import yt_dlp
from flask import Flask, Response, jsonify, redirect, request
from requests.adapters import HTTPAdapter

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
logger = logging.getLogger("soundbeat")

app = Flask(__name__)

URL_CACHE = {}
CACHE_TTL = 7200  # 2 horas
MAX_CACHE_ITEMS = 120
WRITABLE_COOKIES_PATH = "/tmp/cookies.txt"
YTDLP_CACHE_DIR = "/tmp/yt-dlp-cache"
VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")

STATE_LOCK = threading.Lock()
COOKIES_LOCK = threading.Lock()
EXTRACT_SEMAPHORE = threading.Semaphore(1)  # 1 extracción a la vez para proteger 512 MB RAM
IN_FLIGHT = {}  # video_id -> _Vuelo
_THREAD_LOCAL = threading.local()


class VideoNoDisponibleError(RuntimeError):
    pass


class _Vuelo:
    def __init__(self):
        self.event = threading.Event()
        self.data = None
        self.error = None


def _obtener_sesion_http():
    sess = getattr(_THREAD_LOCAL, "session", None)
    if sess is None:
        sess = requests.Session()
        adapter = HTTPAdapter(pool_connections=4, pool_maxsize=8)
        sess.mount("https://", adapter)
        sess.mount("http://", adapter)
        _THREAD_LOCAL.session = sess
    return sess


def obtener_ruta_cookies(forzar_recopia=False):
    origen = None
    if os.path.exists("/etc/secrets/cookies.txt"):
        origen = "/etc/secrets/cookies.txt"
    elif os.path.exists("cookies.txt"):
        origen = "cookies.txt"

    if not origen:
        return None

    with COOKIES_LOCK:
        try:
            copiar = forzar_recopia or not os.path.exists(WRITABLE_COOKIES_PATH)
            if not copiar and os.path.getmtime(origen) > os.path.getmtime(WRITABLE_COOKIES_PATH):
                copiar = True
            if copiar:
                shutil.copyfile(origen, WRITABLE_COOKIES_PATH)
            return WRITABLE_COOKIES_PATH
        except Exception:
            return origen


def _es_video_id_valido(video_id):
    return bool(video_id and VIDEO_ID_RE.match(video_id))


def _es_error_permanente(msg):
    texto = (msg or "").lower()
    patrones = (
        "video unavailable",
        "this video is unavailable",
        "private video",
        "has been removed",
        "account associated with this video has been terminated",
        "not available in your country",
        "copyright",
        "members-only",
        "join this channel",
        "sign in to confirm your age",
    )
    return any(p in texto for p in patrones)


def _es_hls(fmt_o_url):
    if isinstance(fmt_o_url, dict):
        url = (fmt_o_url.get("url") or "").lower()
        proto = (fmt_o_url.get("protocol") or "").lower()
        return "m3u8" in proto or ".m3u8" in url or "manifest.googlevideo.com" in url
    url = (fmt_o_url or "").lower()
    return ".m3u8" in url or "manifest.googlevideo.com" in url


def _seleccionar_mejor_formato(info):
    formatos = info.get("formats") or []
    mejor_directa = None
    headers_directa = info.get("http_headers") or {}
    puntaje_directo = -1

    mejor_hls = None
    headers_hls = info.get("http_headers") or {}
    puntaje_hls = -1

    for fmt in formatos:
        url = (fmt.get("url") or "").strip()
        if not url.startswith("http"):
            continue

        proto = (fmt.get("protocol") or "").lower()
        if "mhtml" in proto or "dash" in proto:
            continue

        acodec = (fmt.get("acodec") or "none").lower()
        vcodec = (fmt.get("vcodec") or "none").lower()
        if acodec == "none":
            continue

        ext = (fmt.get("ext") or "").lower()
        format_id = str(fmt.get("format_id") or "")
        abr = fmt.get("abr") or fmt.get("tbr") or 0
        try:
            abr_int = min(int(float(abr)), 320)
        except Exception:
            abr_int = 0

        if vcodec == "none":
            if format_id == "140":
                puntaje = 3000
            elif ext == "m4a":
                puntaje = 2700 + abr_int
            elif format_id in ("251", "250", "249") or ext == "webm":
                puntaje = 2500 + abr_int
            else:
                puntaje = 2300 + abr_int
        else:
            if format_id == "18":
                puntaje = 900
            elif ext == "mp4":
                puntaje = 700 + abr_int
            else:
                puntaje = 500 + abr_int

        if _es_hls(fmt):
            if puntaje > puntaje_hls:
                puntaje_hls = puntaje
                mejor_hls = url
                if fmt.get("http_headers"):
                    headers_hls = fmt.get("http_headers")
        else:
            if puntaje > puntaje_directo:
                puntaje_directo = puntaje
                mejor_directa = url
                if fmt.get("http_headers"):
                    headers_directa = fmt.get("http_headers")

    if mejor_directa:
        return mejor_directa, headers_directa, False

    directa_top = (info.get("url") or "").strip()
    if directa_top.startswith("http"):
        return directa_top, (info.get("http_headers") or {}), _es_hls(directa_top)

    if mejor_hls:
        return mejor_hls, headers_hls, True

    return None, {}, False


def _intentar_extraccion(
    video_id,
    usar_cookies=True,
    clientes=None,
    omitir_manifiestos=True,
    forzar_recopia_cookies=False,
):
    youtube_url = f"https://www.youtube.com/watch?v={video_id}"
    cookie_file = (
        obtener_ruta_cookies(forzar_recopia=forzar_recopia_cookies)
        if usar_cookies
        else None
    )

    try:
        os.makedirs(YTDLP_CACHE_DIR, exist_ok=True)
    except Exception:
        pass

    ydl_opts = {
        "format": "bestaudio[ext=m4a]/bestaudio/best",
        "cachedir": YTDLP_CACHE_DIR,
        "check_formats": False,
        "skip_download": True,
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "geo_bypass": True,
        "no_color": True,
        "noprogress": True,
        "socket_timeout": 10,
        "retries": 0,
        "extractor_retries": 0,
    }

    if cookie_file:
        ydl_opts["cookiefile"] = cookie_file

    yt_args = {}
    if clientes:
        yt_args["player_client"] = clientes
    if omitir_manifiestos:
        yt_args["skip"] = ["dash", "hls", "translated_subs"]
    if yt_args:
        ydl_opts["extractor_args"] = {"youtube": yt_args}

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(youtube_url, download=False)
            stream_url, headers, is_hls = _seleccionar_mejor_formato(info)
            if not stream_url:
                raise RuntimeError("No se obtuvo URL de audio válida")

            return {
                "url": stream_url,
                "headers": headers,
                "is_hls": is_hls,
                "ts": time.time(),
            }
    finally:
        gc.collect()


def _guardar_en_cache(video_id, data):
    if len(URL_CACHE) >= MAX_CACHE_ITEMS:
        mas_antiguos = sorted(URL_CACHE.items(), key=lambda kv: kv[1]["ts"])[:25]
        for k, _ in mas_antiguos:
            URL_CACHE.pop(k, None)
    URL_CACHE[video_id] = data


def _ejecutar_estrategias_extraccion(video_id):
    errores = []
    hay_cookies = obtener_ruta_cookies() is not None
    estrategias = []

    if hay_cookies:
        # Un solo cliente por intento: evita que yt-dlp consulte y ejecute JS dos veces
        estrategias.append(("cookies_mweb", True, ["mweb"], True, False))
        estrategias.append(("cookies_web", True, ["web"], True, True))

    estrategias.append(("sin_cookies_movil", False, ["android_vr", "ios"], True, False))

    if hay_cookies:
        estrategias.append(("cookies_tv_safari", True, ["tv", "web_safari"], False, False))

    for nombre, usar_cookies, clientes, omitir_manifiestos, recopiar_cookies in estrategias:
        t0 = time.time()
        try:
            data = _intentar_extraccion(
                video_id,
                usar_cookies=usar_cookies,
                clientes=clientes,
                omitir_manifiestos=omitir_manifiestos,
                forzar_recopia_cookies=recopiar_cookies,
            )
            logger.info("OK %s via %s en %.2fs", video_id, nombre, time.time() - t0)
            return data
        except Exception as e:
            msg = str(e)
            logger.warning("Fallo %s via %s en %.2fs: %s", video_id, nombre, time.time() - t0, msg)
            if _es_error_permanente(msg):
                raise VideoNoDisponibleError(msg)
            errores.append(f"{nombre}: {msg}")

    raise RuntimeError(" | ".join(errores))


def extraer_info_stream(video_id, forzar_refresco=False, prioridad_baja=False):
    ahora = time.time()
    if not forzar_refresco:
        with STATE_LOCK:
            cached = URL_CACHE.get(video_id)
            if cached and (ahora - cached["ts"]) < CACHE_TTL:
                return cached

    soy_extractor = False
    with STATE_LOCK:
        ahora = time.time()
        if not forzar_refresco:
            cached = URL_CACHE.get(video_id)
            if cached and (ahora - cached["ts"]) < CACHE_TTL:
                return cached

        vuelo = IN_FLIGHT.get(video_id)
        if vuelo is None:
            vuelo = _Vuelo()
            IN_FLIGHT[video_id] = vuelo
            soy_extractor = True

    if not soy_extractor:
        if prioridad_baja:
            return None
        if not vuelo.event.wait(timeout=65):
            raise RuntimeError("Tiempo de espera agotado en extracción concurrente")
        if vuelo.data is not None:
            return vuelo.data
        if vuelo.error is not None:
            raise vuelo.error
        raise RuntimeError("La extracción concurrente no devolvió resultado")

    adquirido = False
    try:
        # Si es precarga en segundo plano y ya hay una extracción activa, no bloquear la cola
        if prioridad_baja:
            adquirido = EXTRACT_SEMAPHORE.acquire(blocking=False)
            if not adquirido:
                return None
        else:
            EXTRACT_SEMAPHORE.acquire()
            adquirido = True

        data = _ejecutar_estrategias_extraccion(video_id)
        with STATE_LOCK:
            _guardar_en_cache(video_id, data)
        vuelo.data = data
        return data
    except Exception as e:
        vuelo.error = e
        raise
    finally:
        if adquirido:
            EXTRACT_SEMAPHORE.release()
        with STATE_LOCK:
            IN_FLIGHT.pop(video_id, None)
        vuelo.event.set()


@app.route("/", methods=["GET", "HEAD"])
def health():
    with STATE_LOCK:
        total_cache = len(URL_CACHE)
    return jsonify({
        "status": "ok",
        "cookies_activas": obtener_ruta_cookies() is not None,
        "en_cache": total_cache,
    })


@app.route("/prepare")
def prepare_audio():
    video_id = (request.args.get("videoId") or request.args.get("id") or "").strip()
    if not _es_video_id_valido(video_id):
        return jsonify({"error": "videoId inválido"}), 400

    prioridad_baja = (request.args.get("priority") or "").strip().lower() == "low"

    try:
        info = extraer_info_stream(video_id, prioridad_baja=prioridad_baja)
        if info is None:
            return jsonify({"status": "busy", "videoId": video_id}), 202
        return jsonify({
            "status": "ready",
            "videoId": video_id,
            "hls": bool(info.get("is_hls")),
        })
    except VideoNoDisponibleError as e:
        with STATE_LOCK:
            URL_CACHE.pop(video_id, None)
        return jsonify({"error": str(e)}), 404
    except Exception as e:
        with STATE_LOCK:
            URL_CACHE.pop(video_id, None)
        return jsonify({"error": str(e)}), 502


@app.route("/stream", methods=["GET", "HEAD"])
@app.route("/audio", methods=["GET", "HEAD"])
@app.route("/api/stream", methods=["GET", "HEAD"])
@app.route("/play", methods=["GET", "HEAD"])
def stream_audio():
    video_id = (request.args.get("videoId") or request.args.get("id") or "").strip()
    if not _es_video_id_valido(video_id):
        return jsonify({"error": "videoId inválido"}), 400

    try:
        info = extraer_info_stream(video_id)
    except VideoNoDisponibleError as e:
        with STATE_LOCK:
            URL_CACHE.pop(video_id, None)
        return jsonify({"error": str(e)}), 404
    except Exception as e:
        with STATE_LOCK:
            URL_CACHE.pop(video_id, None)
        return jsonify({"error": str(e)}), 502

    if info.get("is_hls"):
        return redirect(info["url"], code=302)

    if request.method == "HEAD":
        return Response(status=200, headers={
            "Content-Type": "audio/mp4",
            "Accept-Ranges": "bytes",
        })

    def _construir_headers(info_actual):
        h = dict(info_actual.get("headers") or {})
        h.setdefault("User-Agent", "Mozilla/5.0")
        h["Accept"] = "*/*"
        h["Accept-Encoding"] = "identity"
        range_header = request.headers.get("Range")
        if range_header:
            h["Range"] = range_header
        return h

    sess = _obtener_sesion_http()
    try:
        r = sess.get(info["url"], headers=_construir_headers(info), stream=True, timeout=(10, 30))
        if r.status_code in (403, 404, 410):
            logger.warning("Upstream HTTP %s para %s, refrescando URL...", r.status_code, video_id)
            r.close()
            info = extraer_info_stream(video_id, forzar_refresco=True)
            if info.get("is_hls"):
                return redirect(info["url"], code=302)
            r = sess.get(info["url"], headers=_construir_headers(info), stream=True, timeout=(10, 30))

        if r.status_code >= 400:
            code = r.status_code
            r.close()
            logger.warning("Origen devolvió HTTP %s para %s", code, video_id)
            return jsonify({"error": f"Origen devolvió HTTP {code}"}), 502

        resp_headers = {
            "Content-Type": r.headers.get("Content-Type", "audio/mp4"),
            "Accept-Ranges": "bytes",
            "Cache-Control": "no-store",
            "X-Accel-Buffering": "no",
        }
        if "Content-Length" in r.headers:
            resp_headers["Content-Length"] = r.headers["Content-Length"]
        if "Content-Range" in r.headers:
            resp_headers["Content-Range"] = r.headers["Content-Range"]

        def generar():
            try:
                for chunk in r.iter_content(chunk_size=65536):
                    if chunk:
                        yield chunk
            finally:
                r.close()

        return Response(generar(), status=r.status_code, headers=resp_headers)
    except Exception as e:
        logger.warning("Fallo retransmitiendo %s: %s", video_id, e)
        return jsonify({"error": f"Fallo retransmitiendo audio: {e}"}), 502


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, threaded=True)
