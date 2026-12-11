import gc

import os

import shutil

import threading

import time

import requests

import yt_dlp

from flask import Flask, request, Response, jsonify



app = Flask(__name__)



URL_CACHE = {}

CACHE_TTL = 3600  # 1 hora

WRITABLE_COOKIES_PATH = "/tmp/cookies.txt"

YTDLP_CACHE_DIR = "/tmp/yt-dlp-cache"

EXTRACT_LOCK = threading.Lock()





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





def _intentar_extraccion(video_id, usar_cookies=True):

    youtube_url = f"https://www.youtube.com/watch?v={video_id}"

    cookie_file = obtener_ruta_cookies() if usar_cookies else None



    ydl_opts = {

        "format": "140/bestaudio[ext=m4a]/bestaudio[acodec!=none]/18/best",

        "cachedir": YTDLP_CACHE_DIR,

        "check_formats": False,

        "quiet": True,

        "no_warnings": True,

        "noplaylist": True,

        "geo_bypass": True,

        "socket_timeout": 12,

        "retries": 1,

        "extractor_retries": 1,

    }



    if cookie_file:

        ydl_opts["cookiefile"] = cookie_file

        ydl_opts["extractor_args"] = {

            "youtube": {

                "player_client": ["mweb", "tv", "web_safari"]

            }

        }

    else:

        ydl_opts["extractor_args"] = {

            "youtube": {

                "player_client": ["android_vr", "ios", "android"]

            }

        }



    try:

        with yt_dlp.YoutubeDL(ydl_opts) as ydl:

            info = ydl.extract_info(youtube_url, download=False)

            stream_url = info.get("url")

            if not stream_url and info.get("requested_formats"):

                stream_url = info["requested_formats"][0].get("url")

            if not stream_url and info.get("formats"):

                for fmt in reversed(info["formats"]):

                    if fmt.get("url") and fmt.get("acodec") != "none":

                        stream_url = fmt["url"]

                        break

            if not stream_url:

                raise RuntimeError("No se obtuvo URL de audio válida")



            return {

                "url": stream_url,

                "headers": info.get("http_headers", {}),

                "ts": time.time(),

            }

    finally:

        gc.collect()





def extraer_info_stream(video_id, forzar_refresco=False):

    ahora = time.time()

    if not forzar_refresco:

        cached = URL_CACHE.get(video_id)

        if cached and (ahora - cached["ts"]) < CACHE_TTL:

            return cached



    with EXTRACT_LOCK:

        ahora = time.time()

        if not forzar_refresco:

            cached = URL_CACHE.get(video_id)

            if cached and (ahora - cached["ts"]) < CACHE_TTL:

                return cached



        try:

            data = _intentar_extraccion(video_id, usar_cookies=True)

        except Exception:

            data = _intentar_extraccion(video_id, usar_cookies=False)



        if len(URL_CACHE) > 80:

            URL_CACHE.clear()

        URL_CACHE[video_id] = data

        return data





@app.route("/")

def health():

    return jsonify({

        "status": "ok",

        "cookies_activas": obtener_ruta_cookies() is not None,

        "en_cache": len(URL_CACHE)

    })





@app.route("/prepare")

def prepare_audio():

    video_id = (request.args.get("videoId") or request.args.get("id") or "").strip()

    if not video_id:

        return jsonify({"error": "Falta videoId"}), 400



    try:

        extraer_info_stream(video_id)

        return jsonify({"status": "ready", "videoId": video_id})

    except Exception as e:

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

        URL_CACHE.pop(video_id, None)

        return jsonify({"error": str(e)}), 502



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

        r = requests.get(info["url"], headers=upstream_headers, stream=True, timeout=20)

        if r.status_code in (403, 410):

            r.close()

            info = extraer_info_stream(video_id, forzar_refresco=True)

            upstream_headers = dict(info.get("headers") or {})

            upstream_headers.setdefault("User-Agent", "Mozilla/5.0")

            upstream_headers["Accept"] = "*/*"

            if range_header:

                upstream_headers["Range"] = range_header

            r = requests.get(info["url"], headers=upstream_headers, stream=True, timeout=20)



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
