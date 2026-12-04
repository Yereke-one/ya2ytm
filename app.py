#!/usr/bin/env python3
"""Локальный веб-интерфейс: python app.py → http://127.0.0.1:8765"""
import csv
import io
import os
import threading
import time
import traceback
import webbrowser

from flask import Flask, jsonify, request, send_from_directory, Response

import core

app = Flask(__name__, static_folder="static")
PORT = int(os.environ.get("PORT", 8765))


# ---------- фоновая задача ----------

class Job:
    def __init__(self):
        self.lock = threading.Lock()
        self.reset()

    def reset(self):
        self.name = None
        self.running = False
        self.done = 0
        self.total = 0
        self.current = ""
        self.error = None
        self.finished_at = None
        self.log = []
        self._stop = False

    def add_log(self, msg, level="info"):
        with self.lock:
            self.log.append({"t": time.strftime("%H:%M:%S"), "msg": msg, "level": level})
            self.log = self.log[-300:]

    def progress(self, done, total, current):
        self.done, self.total, self.current = done, total, current

    def check_stop(self):
        if self._stop:
            raise core.Stopped()

    def start(self, name, fn):
        if self.running:
            return False
        self.reset()
        self.name, self.running = name, True

        def run():
            try:
                fn()
                self.add_log("Готово", "ok")
            except core.Stopped:
                self.add_log("Остановлено. Можно продолжить с того же места.", "warn")
            except Exception as e:
                traceback.print_exc()
                self.error = str(e)
                self.add_log(f"Ошибка: {e}", "error")
            finally:
                self.running = False
                self.finished_at = time.time()

        threading.Thread(target=run, daemon=True).start()
        return True

    def view(self):
        return {"name": self.name, "running": self.running, "done": self.done, "total": self.total,
                "current": self.current, "error": self.error, "log": self.log[-120:]}


job = Job()


def cfg():
    return core.load(core.CONFIG_FILE, {})


def set_cfg(**kw):
    c = cfg()
    c.update(kw)
    core.save(core.CONFIG_FILE, c)
    return c


def lib():
    return core.load(core.LIB_FILE, None)


def match_stats(library, selected, matches):
    st = {"ok": 0, "check": 0, "notfound": 0, "manual": 0, "excluded": 0, "pending": 0, "total": 0}
    seen = set()
    for s in core.selected_sources(library, selected):
        for t in s["tracks"]:
            if t["id"] in seen:
                continue
            seen.add(t["id"])
            st["total"] += 1
            m = matches.get(t["id"])
            if not m:
                st["pending"] += 1
            elif m.get("excluded"):
                st["excluded"] += 1
            else:
                st[m["status"]] += 1
    return st


# ---------- API ----------

@app.get("/")
def index():
    return send_from_directory("static", "index.html")


@app.get("/api/state")
def state():
    c = cfg()
    library = lib()
    out = {
        "yandex": c.get("yandex_name"),
        "youtube": c.get("youtube_name"),
        "job": job.view(),
        "selected": c.get("selected", []),
        "options": c.get("options", {"prefix": "", "strict": False, "like_songs": False, "albums": True}),
        "library": None,
        "stats": None,
        "imported": None,
    }
    if library:
        out["library"] = {
            "exported_at": library.get("exported_at"),
            "sources": [{"key": s["key"], "title": s["title"], "kind": s["kind"], "count": len(s["tracks"])}
                        for s in library["sources"]],
            "albums": len(library["albums"]),
        }
        out["stats"] = match_stats(library, c.get("selected", []), core.load(core.MATCH_FILE, {}))
    st = core.load(core.STATE_FILE, None)
    if st:
        out["imported"] = {
            "playlists": [{"title": v.get("title", k.split(":", 1)[-1]), "id": v["id"], "added": v["added"]}
                          for k, v in st.get("playlists", {}).items()],
            "liked": len(st.get("liked", [])),
            "albums": len(st.get("albums", {})),
            "albums_missing": list(st.get("albums_missing", {}).values()),
        }
    return jsonify(out)


@app.post("/api/yandex")
def connect_yandex():
    token = (request.json or {}).get("token", "").strip()
    if "access_token=" in token:  # вставили целиком URL
        token = token.split("access_token=")[1].split("&")[0]
    if not token:
        return jsonify(error="Вставьте токен"), 400
    try:
        name = core.yandex_check(token)
    except Exception as e:
        return jsonify(error=f"Яндекс не принял токен: {e}"), 400
    set_cfg(yandex_token=token, yandex_name=name)
    return jsonify(name=name)


@app.post("/api/youtube")
def connect_youtube():
    headers = (request.json or {}).get("headers", "")
    if not headers.strip():
        return jsonify(error="Вставьте заголовки запроса"), 400
    try:
        name = core.youtube_setup(headers)
    except Exception as e:
        return jsonify(error=f"Не получилось войти в YouTube Music: {e}"), 400
    set_cfg(youtube_name=name)
    return jsonify(name=name)


@app.post("/api/disconnect/<service>")
def disconnect(service):
    c = cfg()
    if service == "yandex":
        c.pop("yandex_token", None)
        c.pop("yandex_name", None)
    elif service == "youtube":
        c.pop("youtube_name", None)
        if os.path.exists(core.AUTH_FILE):
            os.remove(core.AUTH_FILE)
    core.save(core.CONFIG_FILE, c)
    return jsonify(ok=True)


@app.post("/api/export")
def start_export():
    token = cfg().get("yandex_token")
    if not token:
        return jsonify(error="Сначала подключите Яндекс"), 400

    def run():
        library = core.export_library(token, job.add_log, job.progress, job.check_stop)
        c = cfg()
        if not c.get("selected"):
            set_cfg(selected=[s["key"] for s in library["sources"]])

    return jsonify(ok=job.start("export", run)) if not job.running else (jsonify(error="Уже идёт задача"), 409)


@app.post("/api/settings")
def settings():
    body = request.json or {}
    kw = {}
    if "selected" in body:
        kw["selected"] = body["selected"]
    if "options" in body:
        kw["options"] = body["options"]
    return jsonify(set_cfg(**kw).get("options", {}))


@app.post("/api/match")
def start_match():
    library = lib()
    if not library:
        return jsonify(error="Сначала загрузите медиатеку"), 400
    if not cfg().get("youtube_name"):
        return jsonify(error="Сначала подключите YouTube Music"), 400
    selected = cfg().get("selected", [])
    if job.running:
        return jsonify(error="Уже идёт задача"), 409
    job.start("match", lambda: core.match_library(library, selected, job.add_log, job.progress, job.check_stop))
    return jsonify(ok=True)


@app.post("/api/import")
def start_import():
    library = lib()
    if not library:
        return jsonify(error="Нет медиатеки"), 400
    c = cfg()
    if job.running:
        return jsonify(error="Уже идёт задача"), 409
    opts = c.get("options", {})
    job.start("import", lambda: core.import_library(library, c.get("selected", []), opts,
                                                    job.add_log, job.progress, job.check_stop))
    return jsonify(ok=True)


@app.post("/api/stop")
def stop():
    job._stop = True
    return jsonify(ok=True)


@app.get("/api/tracks")
def tracks():
    library = lib()
    if not library:
        return jsonify([])
    status = request.args.get("status", "all")
    q = request.args.get("q", "").lower().strip()
    matches = core.load(core.MATCH_FILE, {})
    out, seen = [], set()
    for s in core.selected_sources(library, cfg().get("selected", [])):
        for t in s["tracks"]:
            if t["id"] in seen:
                continue
            seen.add(t["id"])
            m = matches.get(t["id"])
            st = "pending" if not m else ("excluded" if m.get("excluded") else m["status"])
            if status != "all" and st != status:
                continue
            row = {"id": t["id"], "artists": ", ".join(t["artists"]), "title": t["title"],
                   "version": t.get("version", ""), "source": s["title"], "status": st,
                   "score": (m or {}).get("score"), "videoId": (m or {}).get("videoId"),
                   "yt_title": (m or {}).get("yt_title", ""), "yt_artists": (m or {}).get("yt_artists", "")}
            if q and q not in (row["artists"] + " " + row["title"]).lower():
                continue
            out.append(row)
    return jsonify(out[:2000])


@app.post("/api/track/<tid>")
def edit_track(tid):
    body = request.json or {}
    action = body.get("action")
    matches = core.load(core.MATCH_FILE, {})
    m = matches.setdefault(tid, {"status": "notfound", "score": 0})
    if action == "exclude":
        m["excluded"] = True
    elif action == "include":
        m.pop("excluded", None)
    elif action == "approve":
        if m.get("videoId"):
            m["status"] = "manual"
    elif action == "set_url":
        vid = core.parse_video_id(body.get("url", ""))
        if not vid:
            return jsonify(error="Не похоже на ссылку YouTube / YouTube Music"), 400
        m.update(status="manual", videoId=vid, yt_title="(указан вручную)", yt_artists="", score=1.0)
        m.pop("excluded", None)
    else:
        return jsonify(error="Неизвестное действие"), 400
    core.save(core.MATCH_FILE, matches)
    return jsonify(m)


@app.get("/api/report.csv")
def report():
    library = lib() or {"sources": []}
    matches = core.load(core.MATCH_FILE, {})
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow(["Откуда", "Исполнитель (Яндекс)", "Трек (Яндекс)", "Статус", "Score",
                "Исполнитель (YTM)", "Трек (YTM)", "Ссылка"])
    for s in library["sources"]:
        for t in s["tracks"]:
            m = matches.get(t["id"])
            if not m:
                continue
            w.writerow([s["title"], ", ".join(t["artists"]), t["title"],
                        "excluded" if m.get("excluded") else m["status"], m.get("score"),
                        m.get("yt_artists", ""), m.get("yt_title", ""),
                        f"https://music.youtube.com/watch?v={m['videoId']}" if m.get("videoId") else ""])
    return Response("﻿" + buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=report.csv"})


@app.post("/api/reset")
def reset():
    if job.running:
        return jsonify(error="Дождитесь окончания задачи"), 409
    what = (request.json or {}).get("what")
    files = {"matches": [core.MATCH_FILE], "import": [core.STATE_FILE],
             "all": [core.LIB_FILE, core.MATCH_FILE, core.STATE_FILE]}.get(what, [])
    for f in files:
        if os.path.exists(f):
            os.remove(f)
    return jsonify(ok=True)


if __name__ == "__main__":
    url = f"http://127.0.0.1:{PORT}"
    print(f"\n  Откройте в браузере: {url}\n  Остановить: Ctrl+C\n")
    threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    app.run(host="127.0.0.1", port=PORT, debug=False, threaded=True)
