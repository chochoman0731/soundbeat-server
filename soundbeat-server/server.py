import os
import time
import requests
import yt_dlp
from flask import Flask, request, Response, jsonify

app = Flask(__name__)

# Caché en memoria para evitar re-extraer la misma canción en peticiones Range
URL_CACHE = {}
CACHE_TTL = 3600  # 1 hora

def obtener_ruta_cookies():
    if os.path.exists("/etc/secrets/cookies.txt"):
        return "/etc/secrets/cookies.txt"
    if os.path.exists("cookies.txt"):
        return "cookies.txt"
    return None

def extraer_info_stream(video_id):
    ahora = time.time()
    cached = URL_CACHE.get(video_id)
    if cached and (ahora - cached["ts"]) < CACHE_TTL:
        return cached

    youtube_url = f"https://www.youtube.com/watch?v={video_id}"
    ydl_opts = {
        "format": "18/bestaudio[ext=m4a]/best[ext=mp4]/best",
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "geo_bypass": True,
    }

    cookie_file = obtener_ruta_cookies()
    if cookie_file:
        ydl_opts["cookiefile"] = cookie_file

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(youtube_url, download=False)
        stream_url = info.get("url")
        http_headers = info.get("http_headers", {})
        if not stream_url:
            raise RuntimeError("No se obtuvo URL de stream")

        data = {
            "url": stream_url,
            "headers": http_headers,
            "ts": ahora,
        }
        URL_CACHE[video_id] = data
        return data

@app.route("/")
def health():
    return jsonify({
        "status": "ok",
        "cookies_activas": obtener_ruta_cookies() is not None
    })

@app.route("/stream")
@app.route("/audio")
def stream_audio():
    video_id = (request.args.get("videoId") or request.args.get("id") or "").strip()
    if not video_id:
        return jsonify({"error": "Falta videoId"}), 400

    try:
        info = extraer_info_stream(video_id)
    except Exception as e:
        URL_CACHE.pop(video_id, None)
        return jsonify({"error": str(e)}), 502

    upstream_headers = {
        "User-Agent": info["headers"].get("User-Agent", "Mozilla/5.0"),
        "Accept": "*/*",
    }
    range_header = request.headers.get("Range")
    if range_header:
        upstream_headers["Range"] = range_header

    try:
        r = requests.get(info["url"], headers=upstream_headers, stream=True, timeout=20)
        if r.status_code in (403, 410):
            URL_CACHE.pop(video_id, None)
            info = extraer_info_stream(video_id)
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
            for chunk in r.iter_content(chunk_size=65536):
                if chunk:
                    yield chunk

        return Response(generar(), status=r.status_code, headers=resp_headers)
    except Exception as e:
        return jsonify({"error": f"Fallo retransmitiendo audio: {e}"}), 502

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
