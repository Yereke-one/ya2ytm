#!/usr/bin/env python3
"""Локальный веб-интерфейс: python app.py → http://127.0.0.1:8765"""
import csv
import io
import os
import socket
import sys
import threading
import time
import traceback
import webbrowser

from flask import Flask, jsonify, request, send_from_directory, Response, redirect

import core
import spotify

FROZEN = getattr(sys, "frozen", False)  # собрано PyInstaller'ом (.app / .exe)
BASE = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
app = Flask(__name__, static_folder=os.path.join(BASE, "static"))
PORT = int(os.environ.get("PORT", 8765))
SPOTIFY_REDIRECT = f"http://127.0.0.1:{PORT}/api/spotify/callback"
spotify_pending = {}  # PKCE на время входа в Spotify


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


def source(c=None):
    s = (c or cfg()).get("source", "yandex")
    return s if s in core.SOURCES else "yandex"


def target(c=None):
    t = (c or cfg()).get("target", "youtube")
    return t if t in core.TARGETS else "youtube"


def selected(c=None):
    """Выбранные плейлисты храним отдельно для каждого источника."""
    c = c or cfg()
    by = c.get("selected_by_source") or {}
    if source(c) == "yandex" and "yandex" not in by:
        return c.get("selected", [])  # старый формат
    return by.get(source(c), [])


def set_selected(keys):
    c = cfg()
    by = c.get("selected_by_source") or {}
    by[source(c)] = keys
    return set_cfg(selected_by_source=by)


def lib(c=None):
    return core.load(core.lib_file(source(c)), None)


def tclass(c=None):
    return core.target_class(target(c))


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
    return send_from_directory(app.static_folder, "index.html")


@app.get("/api/state")
def state():
    c = cfg()
    library = lib(c)
    src, tgt = source(c), target(c)
    out = {
        "source": src,
        "target": tgt,
        "source_name": core.SOURCES[src],
        "target_name": core.TARGETS[tgt],
        "yandex": c.get("yandex_name"),
        "vk": c.get("vk_name"),
        "youtube": c.get("youtube_name"),
        "spotify": c.get("spotify_name"),
        "spotify_client_id": c.get("spotify_client_id", ""),
        "spotify_redirect": SPOTIFY_REDIRECT,
        "job": job.view(),
        "app_mode": FROZEN,
        "selected": selected(c),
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
            "albums": len(library.get("albums", [])),
        }
        out["stats"] = match_stats(library, selected(c), core.load_matches(tgt))
    st = core.load(core.state_file(src, tgt), None)
    if st:
        out["imported"] = {
            "playlists": [{"title": v.get("title", k.split(":", 1)[-1]), "id": v["id"], "added": v["added"],
                           "url": tclass(c).playlist_url(v["id"])}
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


@app.post("/api/vk")
def connect_vk():
    token = core.vk_token_from_text((request.json or {}).get("token", ""))
    if not token:
        return jsonify(error="Вставьте токен или ссылку с access_token=…"), 400
    try:
        name = core.vk_check(token)
    except Exception as e:
        return jsonify(error=f"VK не отдал музыку по этому токену: {e}. "
                             "Можно перенести треки списком — вставьте их ниже."), 400
    set_cfg(vk_token=token, vk_name=name)
    return jsonify(name=name)


@app.post("/api/vk/paste")
def vk_paste():
    body = request.json or {}
    try:
        res = core.vk_paste_source(body.get("title", ""), body.get("text", ""))
    except ValueError as e:
        return jsonify(error=str(e)), 400
    # новый плейлист сразу отмечаем выбранным
    lib_vk = core.load(core.lib_file("vk"), {"sources": []})
    key = next((s["key"] for s in lib_vk["sources"] if s["title"] == res["title"] and s["key"].startswith("paste")), None)
    c = cfg()
    by = c.get("selected_by_source") or {}
    if key and key not in by.get("vk", []):
        by["vk"] = by.get("vk", []) + [key]
        set_cfg(selected_by_source=by)
    return jsonify(res)


@app.post("/api/vk/remove/<key>")
def vk_remove(key):
    core.vk_remove_source(key)
    return jsonify(ok=True)


@app.post("/api/spotify/login")
def spotify_login():
    client_id = ((request.json or {}).get("client_id") or cfg().get("spotify_client_id") or "").strip()
    if not client_id or len(client_id) < 20:
        return jsonify(error="Вставьте Client ID приложения Spotify"), 400
    set_cfg(spotify_client_id=client_id)
    url, pending = spotify.auth_url(client_id, SPOTIFY_REDIRECT)
    spotify_pending.clear()
    spotify_pending.update(pending)
    return jsonify(url=url)


@app.get("/api/spotify/callback")
def spotify_callback():
    err = request.args.get("error")
    if err or request.args.get("state") != spotify_pending.get("state"):
        msg = err or "не совпал state — начните вход заново"
        return Response(f"<meta charset=utf-8><p>Spotify: ошибка входа ({msg}). <a href='/'>Назад</a></p>", status=400)
    try:
        spotify.exchange_code(spotify_pending, request.args.get("code", ""))
        set_cfg(spotify_name=spotify.check())
    except Exception as e:
        return Response(f"<meta charset=utf-8><p>Spotify: {e}. <a href='/'>Назад</a></p>", status=400)
    spotify_pending.clear()
    return redirect("/")


@app.post("/api/disconnect/<service>")
def disconnect(service):
    c = cfg()
    if service == "yandex":
        c.pop("yandex_token", None)
        c.pop("yandex_name", None)
    elif service == "vk":
        c.pop("vk_token", None)
        c.pop("vk_name", None)
    elif service == "spotify":
        c.pop("spotify_name", None)
        spotify.disconnect()
    elif service == "youtube":
        c.pop("youtube_name", None)
        if os.path.exists(core.AUTH_FILE):
            os.remove(core.AUTH_FILE)
    core.save(core.CONFIG_FILE, c)
    return jsonify(ok=True)


@app.post("/api/export")
def start_export():
    c = cfg()
    src = source(c)
    token = c.get(f"{src}_token")
    if not token:
        return jsonify(error=f"Сначала подключите {core.SOURCES[src]}"), 400
    export = core.export_library if src == "yandex" else core.export_vk

    def run():
        library = export(token, job.add_log, job.progress, job.check_stop)
        if not selected():
            set_selected([s["key"] for s in library["sources"]])

    return jsonify(ok=job.start("export", run)) if not job.running else (jsonify(error="Уже идёт задача"), 409)


@app.post("/api/settings")
def settings():
    body = request.json or {}
    if job.running and ("source" in body or "target" in body):
        return jsonify(error="Дождитесь окончания задачи"), 409
    kw = {}
    if "options" in body:
        kw["options"] = body["options"]
    if body.get("source") in core.SOURCES:
        kw["source"] = body["source"]
    if body.get("target") in core.TARGETS:
        kw["target"] = body["target"]
    c = set_cfg(**kw)
    if "selected" in body:
        c = set_selected(body["selected"])
    return jsonify(c.get("options", {}))


@app.post("/api/match")
def start_match():
    library = lib()
    if not library:
        return jsonify(error="Сначала загрузите медиатеку"), 400
    c = cfg()
    tgt = target(c)
    if not c.get(f"{tgt}_name"):
        return jsonify(error=f"Сначала подключите {core.TARGETS[tgt]}"), 400
    sel = selected(c)
    if job.running:
        return jsonify(error="Уже идёт задача"), 409
    job.start("match", lambda: core.match_library(library, sel, job.add_log, job.progress, job.check_stop, tgt))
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
    src, tgt, sel = source(c), target(c), selected(c)
    job.start("import", lambda: core.import_library(library, sel, opts, job.add_log, job.progress,
                                                    job.check_stop, src, tgt))
    return jsonify(ok=True)


@app.post("/api/quit")
def quit_app():
    """Завершить приложение (в .app/.exe нет окна терминала, где нажать Ctrl+C)."""
    job._stop = True
    threading.Timer(0.5, lambda: os._exit(0)).start()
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
    c = cfg()
    tc = tclass(c)
    matches = core.load_matches(target(c))
    out, seen = [], set()
    for s in core.selected_sources(library, selected(c)):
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
                   "score": (m or {}).get("score"), "ref": (m or {}).get("ref"),
                   "url": tc.track_url(m["ref"]) if m and m.get("ref") else "",
                   "t_title": (m or {}).get("t_title", ""), "t_artists": (m or {}).get("t_artists", "")}
            if q and q not in (row["artists"] + " " + row["title"]).lower():
                continue
            out.append(row)
    return jsonify(out[:2000])


@app.post("/api/track/<tid>")
def edit_track(tid):
    body = request.json or {}
    action = body.get("action")
    tgt = target()
    matches = core.load_matches(tgt)
    m = matches.setdefault(tid, {"status": "notfound", "score": 0})
    if action == "exclude":
        m["excluded"] = True
    elif action == "include":
        m.pop("excluded", None)
    elif action == "approve":
        if m.get("ref"):
            m["status"] = "manual"
    elif action == "set_url":
        ref = core.target_class(tgt).parse_ref(body.get("url", ""))
        if not ref:
            return jsonify(error=f"Не похоже на ссылку на трек {core.TARGETS[tgt]}"), 400
        m.update(status="manual", ref=ref, t_title="(указан вручную)", t_artists="", score=1.0)
        m.pop("excluded", None)
    else:
        return jsonify(error="Неизвестное действие"), 400
    core.save_matches(tgt, matches)
    return jsonify(m)


@app.get("/api/report.csv")
def report():
    c = cfg()
    library = lib(c) or {"sources": []}
    tc = tclass(c)
    matches = core.load_matches(target(c))
    sn, tn = core.SOURCES[source(c)], core.TARGETS[target(c)]
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow(["Откуда", f"Исполнитель ({sn})", f"Трек ({sn})", "Статус", "Score",
                f"Исполнитель ({tn})", f"Трек ({tn})", "Ссылка"])
    for s in library["sources"]:
        for t in s["tracks"]:
            m = matches.get(t["id"])
            if not m:
                continue
            w.writerow([s["title"], ", ".join(t["artists"]), t["title"],
                        "excluded" if m.get("excluded") else m["status"], m.get("score"),
                        m.get("t_artists", ""), m.get("t_title", ""),
                        tc.track_url(m["ref"]) if m.get("ref") else ""])
    return Response("﻿" + buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=report.csv"})


@app.post("/api/reset")
def reset():
    if job.running:
        return jsonify(error="Дождитесь окончания задачи"), 409
    what = (request.json or {}).get("what")
    c = cfg()
    lf, mf, sf = core.lib_file(source(c)), core.match_file(target(c)), core.state_file(source(c), target(c))
    files = {"matches": [mf], "import": [sf], "all": [lf, mf, sf]}.get(what, [])
    for f in files:
        if os.path.exists(f):
            os.remove(f)
    return jsonify(ok=True)


def port_busy(port):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        return s.connect_ex(("127.0.0.1", port)) == 0


def main():
    url = f"http://127.0.0.1:{PORT}"
    if FROZEN:
        # у оконного приложения нет консоли — пишем журнал в файл рядом с данными
        log = open(os.path.join(core.DATA, "app.log"), "a", encoding="utf-8", buffering=1)
        sys.stdout = sys.stderr = log
    if port_busy(PORT):
        # приложение уже запущено (повторный двойной клик) — просто открываем вкладку
        webbrowser.open(url)
        return
    print(f"\n  Откройте в браузере: {url}\n  Остановить: Ctrl+C\n")
    threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    app.run(host="127.0.0.1", port=PORT, debug=False, threaded=True)


if __name__ == "__main__":
    main()
