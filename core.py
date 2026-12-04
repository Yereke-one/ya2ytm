"""Логика переноса Яндекс Музыка → YouTube Music (без интерфейса)."""
import json
import os
import re
import time
from difflib import SequenceMatcher
from urllib.parse import urlparse, parse_qs

DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
os.makedirs(DATA, exist_ok=True)
P = lambda name: os.path.join(DATA, name)  # noqa: E731

CONFIG_FILE = P("config.json")      # токен Яндекса, настройки
AUTH_FILE = P("browser.json")       # авторизация YouTube Music
LIB_FILE = P("library.json")        # выгрузка из Яндекса
MATCH_FILE = P("matches.json")      # найденные соответствия
STATE_FILE = P("import_state.json")  # что уже создано в YouTube Music

SEARCH_DELAY = 0.4
WRITE_DELAY = 0.6
OK_SCORE = 0.75
CHECK_SCORE = 0.55


class Stopped(Exception):
    pass


# ---------- файлы ----------

def load(path, default):
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    return default


def save(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def retry(fn, *a, tries=4, log=None, **kw):
    for i in range(tries):
        try:
            return fn(*a, **kw)
        except Exception as e:
            if i == tries - 1:
                raise
            wait = 3 * (2 ** i)
            if log:
                log(f"Ошибка: {e} — повтор через {wait} с", "warn")
            time.sleep(wait)


def chunks(lst, n):
    for i in range(0, len(lst), n):
        yield lst[i:i + n]


# ---------- подключения ----------

def yandex_client(token):
    from yandex_music import Client
    return Client(token).init()


def yandex_check(token):
    c = yandex_client(token)
    acc = c.me.account
    return acc.display_name or acc.login or "аккаунт Яндекса"


def curl_to_headers(text):
    """Chrome «Copy as cURL» (bash/zsh) → строки 'key: value'."""
    import shlex
    text = text.replace("\\\n", " ").replace("\\\r\n", " ")
    try:
        parts = shlex.split(text)
    except ValueError:
        parts = text.split()
    lines = []
    for i, p in enumerate(parts[:-1]):
        nxt = parts[i + 1]
        if p in ("-H", "--header") and ": " in nxt:
            lines.append(nxt)
        elif p in ("-b", "--cookie"):
            lines.append("cookie: " + nxt)
    return "\n".join(lines)


def youtube_setup(headers_raw):
    import ytmusicapi
    if headers_raw.lstrip().lower().startswith("curl "):
        headers_raw = curl_to_headers(headers_raw)
    ytmusicapi.setup(filepath=AUTH_FILE, headers_raw=headers_raw)
    return youtube_check()


def youtube_client():
    from ytmusicapi import YTMusic
    return YTMusic(AUTH_FILE)


def youtube_check():
    yt = youtube_client()
    info = yt.get_account_info()
    return info.get("accountName") or info.get("channelHandle") or "аккаунт YouTube"


# ---------- 1. экспорт ----------

def track_to_dict(t):
    if t is None:
        return None
    return {
        "id": str(t.id),
        "title": t.title or "",
        "version": t.version or "",
        "artists": [a.name for a in (t.artists or []) if a.name],
        "album": t.albums[0].title if t.albums else "",
        "duration": (t.duration_ms or 0) // 1000,
    }


def _fetch(client, ids, log, stop):
    out = []
    for part in chunks(ids, 200):
        stop()
        out += [track_to_dict(t) for t in retry(client.tracks, part, log=log)]
    return [t for t in out if t]


def export_library(token, log, progress, stop):
    client = yandex_client(token)
    sources = []

    likes = client.users_likes_tracks()
    ids = [ts.track_id for ts in (likes.tracks if likes else [])]
    log(f"«Мне нравится»: {len(ids)} треков")
    sources.append({"key": "likes", "title": "Мне нравится", "kind": "likes",
                    "tracks": _fetch(client, ids, log, stop)})

    own = [(p, "playlist") for p in client.users_playlists_list()]
    liked = [(lk.playlist, "liked_playlist") for lk in client.users_likes_playlists() if lk.playlist]
    allpl = own + liked
    for n, (pl, kind) in enumerate(allpl):
        stop()
        progress(n, len(allpl), pl.title)
        try:
            shorts = retry(pl.fetch_tracks, log=log)
        except Exception as e:
            log(f"Не удалось прочитать «{pl.title}»: {e}", "warn")
            continue
        tracks = _fetch(client, [ts.track_id for ts in shorts], log, stop)
        sources.append({"key": f"pl{n}", "title": pl.title, "kind": kind, "tracks": tracks})
        log(f"Плейлист «{pl.title}»: {len(tracks)} треков")

    albums = []
    for lk in client.users_likes_albums():
        al = lk.album
        if al:
            albums.append({"id": str(al.id), "title": al.title or "",
                           "artists": [a.name for a in (al.artists or []) if a.name],
                           "year": al.year})
    log(f"Альбомы в избранном: {len(albums)}")

    lib = {"sources": sources, "albums": albums, "exported_at": int(time.time())}
    save(LIB_FILE, lib)
    progress(len(allpl), len(allpl), "")
    return lib


# ---------- 2. сопоставление ----------

TRANSLIT = dict(zip("абвгдеёжзийклмнопрстуфхцчшщъыьэюя",
                    ["a", "b", "v", "g", "d", "e", "e", "zh", "z", "i", "y", "k", "l", "m", "n", "o", "p",
                     "r", "s", "t", "u", "f", "h", "ts", "ch", "sh", "sch", "", "y", "", "e", "yu", "ya"]))


def norm(s):
    s = (s or "").lower().replace("ё", "е")
    s = re.sub(r"\(.*?\)|\[.*?\]", " ", s)
    s = re.sub(r"\b(feat|ft|prod)\b\.?.*", " ", s)
    s = re.sub(r"[^\w\s]", " ", s)
    return " ".join(s.split())


def translit(s):
    return "".join(TRANSLIT.get(c, c) for c in s)


def sim(a, b):
    a, b = norm(a), norm(b)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    best = max(SequenceMatcher(None, a, b).ratio(),
               SequenceMatcher(None, translit(a), translit(b)).ratio())
    if a in b or b in a:
        best = max(best, 0.85)
    return best


def score(src, cand):
    t = sim(src["title"], cand.get("title", ""))
    c_artists = [a.get("name", "") for a in (cand.get("artists") or [])]
    a = max((sim(x, y) for x in src["artists"] for y in c_artists), default=0.0)
    if not c_artists:
        a = max((sim(x, cand.get("title", "")) for x in src["artists"]), default=0.0) * 0.8
    d = 0.5
    cd, sd = cand.get("duration_seconds"), src.get("duration")
    if cd and sd:
        diff = abs(cd - sd)
        d = 1.0 if diff <= 3 else 0.7 if diff <= 10 else 0.2
    return round(0.5 * t + 0.35 * a + 0.15 * d, 3)


def find_track(yt, src, log=None):
    artist = src["artists"][0] if src["artists"] else ""
    query = f"{artist} {src['title']} {src.get('version', '')}".strip()
    best, best_s = None, 0.0
    for flt in ("songs", "videos"):
        res = retry(yt.search, query, filter=flt, limit=5, log=log) or []
        time.sleep(SEARCH_DELAY)
        for cand in res[:5]:
            if not cand.get("videoId"):
                continue
            s = score(src, cand) - (0.05 if flt == "videos" else 0)
            if s > best_s:
                best, best_s = cand, s
        if best_s >= OK_SCORE:
            break
    if not best or best_s < CHECK_SCORE:
        return {"status": "notfound", "score": round(best_s, 3)}
    return {
        "status": "ok" if best_s >= OK_SCORE else "check",
        "score": round(best_s, 3),
        "videoId": best["videoId"],
        "yt_title": best.get("title", ""),
        "yt_artists": ", ".join(a.get("name", "") for a in (best.get("artists") or [])),
    }


def selected_sources(lib, selected):
    return [s for s in lib["sources"] if s["key"] in selected]


def match_library(lib, selected, log, progress, stop):
    yt = youtube_client()
    matches = load(MATCH_FILE, {})
    todo = {}
    for s in selected_sources(lib, selected):
        for t in s["tracks"]:
            if t["id"] not in matches:
                todo[t["id"]] = t
    log(f"К поиску: {len(todo)} треков (уже найдено ранее: {len(matches)})")
    items = list(todo.values())
    for i, t in enumerate(items, 1):
        stop()
        label = f"{', '.join(t['artists'])} — {t['title']}"
        progress(i - 1, len(items), label)
        try:
            matches[t["id"]] = find_track(yt, t, log)
        except Exception as e:
            log(f"Пропуск «{label}»: {e}", "warn")
            continue
        m = matches[t["id"]]
        if m["status"] == "notfound":
            log(f"Не найден: {label}", "warn")
        if i % 20 == 0:
            save(MATCH_FILE, matches)
    save(MATCH_FILE, matches)
    progress(len(items), len(items), "")
    return matches


def parse_video_id(url):
    url = url.strip()
    if re.fullmatch(r"[\w-]{11}", url):
        return url
    u = urlparse(url)
    if u.netloc.endswith("youtu.be"):
        return u.path.strip("/")[:11] or None
    v = parse_qs(u.query).get("v")
    return v[0] if v else None


# ---------- 3. импорт ----------

def _video_ids(tracks, matches, strict):
    allowed = {"ok", "manual"} if strict else {"ok", "check", "manual"}
    seen, out = set(), []
    for t in tracks:
        m = matches.get(t["id"])
        if m and not m.get("excluded") and m["status"] in allowed and m["videoId"] not in seen:
            seen.add(m["videoId"])
            out.append(m["videoId"])
    return out


def _fill_playlist(yt, state, key, title, ids, log, stop):
    st = state.setdefault("playlists", {}).get(key)
    if not st:
        pid = retry(yt.create_playlist, title, "Перенесено из Яндекс Музыки",
                    privacy_status="PRIVATE", log=log)
        if not isinstance(pid, str):
            raise RuntimeError(f"Не удалось создать плейлист «{title}»: {pid}")
        st = state["playlists"][key] = {"id": pid, "added": 0, "title": title}
        save(STATE_FILE, state)
        time.sleep(WRITE_DELAY)
    for part in chunks(ids[st["added"]:], 50):
        stop()
        retry(yt.add_playlist_items, st["id"], part, duplicates=True, log=log)
        st["added"] += len(part)
        save(STATE_FILE, state)
        time.sleep(WRITE_DELAY)
    log(f"Плейлист «{title}»: {st['added']} треков", "ok")


def import_library(lib, selected, opts, log, progress, stop):
    yt = youtube_client()
    matches = load(MATCH_FILE, {})
    state = load(STATE_FILE, {})
    prefix = opts.get("prefix", "")
    strict = opts.get("strict", False)
    srcs = selected_sources(lib, selected)
    albums = lib["albums"] if opts.get("albums") else []
    total = len(srcs) + len(albums)
    step = 0

    for s in srcs:
        stop()
        progress(step, total, s["title"])
        ids = _video_ids(s["tracks"], matches, strict)
        if ids:
            _fill_playlist(yt, state, s["key"] + ":" + s["title"], prefix + s["title"], ids, log, stop)
        if s["kind"] == "likes" and opts.get("like_songs") and ids:
            done = set(state.get("liked", []))
            todo = [v for v in reversed(ids) if v not in done]
            log(f"Ставлю лайки: {len(todo)} треков")
            for i, vid in enumerate(todo, 1):
                stop()
                progress(step, total, f"Лайки: {i}/{len(todo)}")
                retry(yt.rate_song, vid, "LIKE", log=log)
                done.add(vid)
                if i % 20 == 0:
                    state["liked"] = list(done)
                    save(STATE_FILE, state)
                time.sleep(WRITE_DELAY)
            state["liked"] = list(done)
            save(STATE_FILE, state)
        step += 1

    saved = state.setdefault("albums", {})
    for al in albums:
        stop()
        progress(step, total, f"Альбом: {al['title']}")
        step += 1
        if al["id"] in saved:
            continue
        q = f"{al['artists'][0] if al['artists'] else ''} {al['title']}".strip()
        res = retry(yt.search, q, filter="albums", limit=5, log=log) or []
        time.sleep(SEARCH_DELAY)
        best, best_s = None, 0
        for c in res[:5]:
            sc = score({"title": al["title"], "artists": al["artists"], "duration": 0}, c)
            if sc > best_s:
                best, best_s = c, sc
        apl = None
        if best and best_s >= OK_SCORE and best.get("browseId"):
            apl = retry(yt.get_album, best["browseId"], log=log).get("audioPlaylistId")
        if apl:
            retry(yt.rate_playlist, apl, "LIKE", log=log)
            saved[al["id"]] = best["browseId"]
            save(STATE_FILE, state)
            log(f"Альбом сохранён: {', '.join(al['artists'])} — {al['title']}", "ok")
            time.sleep(WRITE_DELAY)
        else:
            state.setdefault("albums_missing", {})[al["id"]] = f"{', '.join(al['artists'])} — {al['title']}"
            save(STATE_FILE, state)
            log(f"Альбом не найден: {', '.join(al['artists'])} — {al['title']}", "warn")

    progress(total, total, "")
    return state
