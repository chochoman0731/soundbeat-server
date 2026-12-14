import gc
import os
import shutil
import threading
import time
import requests
import yt_dlp
from flask import Flask, request, Response, jsonify, redirect

app = Flask(__name__)

URL_CACHE = {}
CACHE_TTL = 7200  # 2 horas (las URLs de googlevideo duran ~6 horas)
MAX_CACHE_ITEMS = 120
WRITABLE_COOKIES_PATH = "/tmp/cookies.txt"
YTDLP_CACHE_DIR = "/tmp/yt-dlp-cache"

STATE_LOCK = threading.Lock()
EXTRACT_SEMAPHORE = threading.Semaphore(2)  # Máx. 2 extracciones simultáneas sin agotar RAM
IN_FLIGHT = {}  # video_id -> threading.Event


def obtener_ruta_cookies():
    origen = None
    if os.path.exists("/etc/secrets/cookies.txt"):
        origen = "/etc/secrets/cookies.txt"
    elif os.path.exists("cookies.txt"):
        origen = "cookies.txt"

    if not origen:
        return None

    try:
        if not os.path.exists(WRITABLE_COOKIES_PATH):
            shutil.copyfile(origen, WRITABLE_COOKIES_PATH)
        return WRITABLE_COOKIES_PATH
    except Exception:
        return origen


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

        # Prioridad máxima a SOLO AUDIO (vcodec == "none") para evitar descargar video 640x360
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
            # Formatos con video (como itag 18) quedan solo como último respaldo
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


def _intentar_extraccion(video_id, usar_cookies=True, clientes=None):
    youtube_url = f"https://www.youtube.com/watch?v={video_id}"
    cookie_file = obtener_ruta_cookies() if usar_cookies else None

    ydl_opts = {
        "format": "bestaudio[ext=m4a]/bestaudio/18/best",
        "cachedir": YTDLP_CACHE_DIR,
        "check_formats": False,
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "geo_bypass": True,
        "youtube_include_dash_manifest": False,
        "socket_timeout": 15,
        "retries": 1,
        "extractor_retries": 1,
    }

    if cookie_file:
        ydl_opts["cookiefile"] = cookie_file

    if clientes:
        ydl_opts["extractor_args"] = {
            "youtube": {
                "player_client": clientes
            }
        }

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

    if hay_cookies:
        # Intento 1: clientes rápidos con cookies (evita ejecución JS pesada en CPU gratuita)
        try:
            return _intentar_extraccion(
                video_id,
                usar_cookies=True,
                clientes=["tv", "web_safari"]
            )
        except Exception as e1:
            errores.append(f"cookies_tv_safari: {e1}")

    # Intento 2: clientes móviles sin cookies (directos y rápidos)
    try:
        return _intentar_extraccion(
            video_id,
            usar_cookies=False,
            clientes=["android_vr", "ios"]
        )
    except Exception as e2:
        errores.append(f"sin_cookies_movil: {e2}")

    # Intento 3: respaldo web con cookies si los dos anteriores fallaron
    if hay_cookies:
        try:
            return _intentar_extraccion(
                video_id,
                usar_cookies=True,
                clientes=["mweb", "web"]
            )
        except Exception as e3:
            errores.append(f"cookies_web: {e3}")

    raise RuntimeError(" | ".join(errores))


def extraer_info_stream(video_id, forzar_refresco=False):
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

        evento = IN_FLIGHT.get(video_id)
        if evento is None:
            evento = threading.Event()
            IN_FLIGHT[video_id] = evento
            soy_extractor = True

    if not soy_extractor:
        evento.wait(timeout=45)
        with STATE_LOCK:
            cached = URL_CACHE.get(video_id)
            if cached:
                return cached
        raise RuntimeError("La extracción concurrente no devolvió resultado")

    try:
        with EXTRACT_SEMAPHORE:
            data = _ejecutar_estrategias_extraccion(video_id)
            with STATE_LOCK:
                _guardar_en_cache(video_id, data)
            return data
    finally:
        with STATE_LOCK:
            ev = IN_FLIGHT.pop(video_id, None)
            if ev:
                ev.set()


@app.route("/")
def health():
    with STATE_LOCK:
        total_cache = len(URL_CACHE)
    return jsonify({
        "status": "ok",
        "cookies_activas": obtener_ruta_cookies() is not None,
        "en_cache": total_cache
    })


@app.route("/prepare")
def prepare_audio():
    video_id = (request.args.get("videoId") or request.args.get("id") or "").strip()
    if not video_id:
        return jsonify({"error": "Falta videoId"}), 400

    try:
        info = extraer_info_stream(video_id)
        return jsonify({
            "status": "ready",
            "videoId": video_id,
            "hls": bool(info.get("is_hls"))
        })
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
    if not video_id:
        return jsonify({"error": "Falta videoId"}), 400

    try:
        info = extraer_info_stream(video_id)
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

    upstream_headers = dict(info.get("headers") or {})
    upstream_headers.setdefault("User-Agent", "Mozilla/5.0")
    upstream_headers["Accept"] = "*/*"

    range_header = request.headers.get("Range")
    if range_header:
        upstream_headers["Range"] = range_header

    try:
        r = requests.get(info["url"], headers=upstream_headers, stream=True, timeout=25)
        if r.status_code in (403, 410):
            r.close()
            info = extraer_info_stream(video_id, forzar_refresco=True)
            if info.get("is_hls"):
                return redirect(info["url"], code=302)
            upstream_headers = dict(info.get("headers") or {})
            upstream_headers.setdefault("User-Agent", "Mozilla/5.0")
            upstream_headers["Accept"] = "*/*"
            if range_header:
                upstream_headers["Range"] = range_header
            r = requests.get(info["url"], headers=upstream_headers, stream=True, timeout=25)

        resp_headers = {
            "Content-Type": r.headers.get("Content-Type", "audio/mp4"),
            "Accept-Ranges": "bytes",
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
        return jsonify({"error": f"Fallo retransmitiendo audio: {e}"}), 502


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, threaded=True)
