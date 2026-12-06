"""Логика переноса (без интерфейса).

Источники: Яндекс Музыка, VK Музыка. Куда: YouTube Music, Spotify.
"""
import json
import os
import re
import sys
import time
from difflib import SequenceMatcher
from urllib.parse import urlparse, parse_qs

def _data_dir():
    """Где хранить токены и прогресс.

    Из исходников — папка data/ рядом с кодом (как раньше). В собранном приложении
    (.app / .exe) — папка пользователя, чтобы данные не терялись при обновлении.
    """
    if os.environ.get("YA2YTM_DATA"):
        return os.environ["YA2YTM_DATA"]
    if getattr(sys, "frozen", False):
        if sys.platform == "darwin":
            return os.path.expanduser("~/Library/Application Support/ya2ytm")
        if os.name == "nt":
            return os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), "ya2ytm")
        return os.path.expanduser("~/.local/share/ya2ytm")
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")


DATA = _data_dir()
os.makedirs(DATA, exist_ok=True)
P = lambda name: os.path.join(DATA, name)  # noqa: E731

CONFIG_FILE = P("config.json")      # токены, настройки
AUTH_FILE = P("browser.json")       # авторизация YouTube Music
LIB_FILE = P("library.json")        # выгрузка из Яндекса
MATCH_FILE = P("matches.json")      # найденные соответствия (YouTube Music)
STATE_FILE = P("import_state.json")  # что уже создано (Яндекс → YouTube Music)

SOURCES = {"yandex": "Яндекс Музыка", "vk": "VK Музыка"}
TARGETS = {"youtube": "YouTube Music", "spotify": "Spotify"}


def lib_file(source="yandex"):
    return LIB_FILE if source == "yandex" else P(f"library_{source}.json")


def match_file(target="youtube"):
    return MATCH_FILE if target == "youtube" else P(f"matches_{target}.json")


def state_file(source="yandex", target="youtube"):
    if source == "yandex" and target == "youtube":
        return STATE_FILE
    return P(f"import_state_{source}_{target}.json")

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


def load_matches(target="youtube"):
    """Соответствия трек → трек в целевом сервисе.

    Формат: {"status", "score", "ref", "t_title", "t_artists"}. Старые файлы
    (videoId / yt_title / yt_artists) переводятся в новый формат при чтении.
    """
    matches = load(match_file(target), {})
    for m in matches.values():
        if "videoId" in m:
            m["ref"] = m.pop("videoId")
            m["t_title"] = m.pop("yt_title", "")
            m["t_artists"] = m.pop("yt_artists", "")
    return matches


def save_matches(target, matches):
    save(match_file(target), matches)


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


# ---------- 1б. экспорт из VK ----------
# У VK нет официального API для музыки. Методы audio.* отвечают только токенам
# «аудио-совместимых» клиентов (например, Kate Mobile) и могут перестать работать.
# Надёжный путь — вставить список треков текстом (vk_paste_source).

VK_API = "https://api.vk.com/method/"
VK_VERSION = "5.131"
VK_UA = "KateMobileAndroid/56 lite-460 (Android 4.4.2; SDK 19; x86; unknown Android SDK built for x86; en)"
VK_DELAY = 0.35


def vk_token_from_text(text):
    text = (text or "").strip()
    if "access_token=" in text:
        text = text.split("access_token=")[1].split("&")[0]
    return text


def _vk_call(session, token, method, **params):
    params.update(access_token=token, v=VK_VERSION)
    r = session.get(VK_API + method, params=params, timeout=30).json()
    time.sleep(VK_DELAY)
    if "error" in r:
        err = r["error"]
        raise RuntimeError(f"VK {method}: {err.get('error_msg')} (код {err.get('error_code')})")
    return r["response"]


def _vk_session():
    import requests
    s = requests.Session()
    s.headers["User-Agent"] = VK_UA
    return s


def split_artists(s):
    parts = re.split(r",\s*|\s+&\s+|\s+(?:feat|ft)\.?\s+", s or "")
    return [p.strip() for p in parts if p.strip()]


def vk_audio_to_dict(a):
    return {
        "id": f"vk_{a.get('owner_id')}_{a.get('id')}",
        "title": a.get("title") or "",
        "version": a.get("subtitle") or "",
        "artists": split_artists(a.get("artist")),
        "album": (a.get("album") or {}).get("title", ""),
        "duration": a.get("duration") or 0,
    }


def vk_check(token):
    me = _vk_call(_vk_session(), token, "users.get")[0]
    name = f"{me.get('first_name', '')} {me.get('last_name', '')}".strip() or "аккаунт VK"
    # сразу проверим, что токен подходит для музыки
    _vk_call(_vk_session(), token, "audio.get", owner_id=me["id"], count=1)
    return name


def export_vk(token, log, progress, stop):
    sess = _vk_session()
    call = lambda m, **p: retry(_vk_call, sess, token, m, log=log, tries=3, **p)  # noqa: E731
    me = call("users.get")[0]["id"]

    def audios(**params):
        out, offset = [], 0
        while True:
            stop()
            resp = call("audio.get", count=200, offset=offset, **params)
            items = resp.get("items", [])
            out += [vk_audio_to_dict(a) for a in items if a.get("title")]
            offset += len(items)
            if not items or offset >= resp.get("count", 0):
                return out

    sources = [{"key": "likes", "title": "Моя музыка (VK)", "kind": "likes", "tracks": audios(owner_id=me)}]
    log(f"«Моя музыка»: {len(sources[0]['tracks'])} треков")

    pls, offset = [], 0
    while True:
        resp = call("audio.getPlaylists", owner_id=me, count=100, offset=offset)
        items = resp.get("items", [])
        pls += items
        offset += len(items)
        if not items or offset >= resp.get("count", 0):
            break
    for n, pl in enumerate(pls):
        stop()
        progress(n, len(pls), pl.get("title", ""))
        orig = pl.get("original") or {}
        owner = orig.get("owner_id", pl["owner_id"])
        params = {"owner_id": owner, "playlist_id": orig.get("playlist_id", pl["id"])}
        if orig.get("access_key") or pl.get("access_key"):
            params["access_key"] = orig.get("access_key") or pl.get("access_key")
        try:
            tracks = audios(**params)
        except Exception as e:
            log(f"Не удалось прочитать «{pl.get('title')}»: {e}", "warn")
            continue
        kind = "playlist" if owner == me else "liked_playlist"
        sources.append({"key": f"pl{n}", "title": pl.get("title", f"Плейлист {n}"), "kind": kind, "tracks": tracks})
        log(f"Плейлист «{pl.get('title')}»: {len(tracks)} треков")

    lib = load(lib_file("vk"), {"sources": [], "albums": []})
    pasted = [s for s in lib["sources"] if s["key"].startswith("paste")]
    lib = {"sources": sources + pasted, "albums": [], "exported_at": int(time.time())}
    save(lib_file("vk"), lib)
    progress(len(pls), len(pls), "")
    return lib


DURATION_RE = re.compile(r"\s+\d{1,2}:\d{2}(?::\d{2})?\s*$")


def parse_track_lines(text):
    """Список «Исполнитель — Название» по строке. Понимает тире, дефис с пробелами,
    табуляцию и «;» (CSV из Excel), длительность в конце строки отбрасывает."""
    import hashlib
    out, bad = [], []
    for raw in (text or "").splitlines():
        line = raw.strip().lstrip("﻿")
        if not line or line.startswith("#"):
            continue
        line = DURATION_RE.sub("", line)
        m = (re.match(r"^(.+?)\s+[—–-]\s+(.+)$", line) or re.match(r"^(.+?)\t+(.+)$", line)
             or re.match(r"^(.+?)\s*;\s*(.+)$", line))
        if not m:
            bad.append(raw)
            continue
        artist, title = m.group(1).strip(), m.group(2).strip()
        tid = "vkp_" + hashlib.sha1(f"{artist.lower()}|{title.lower()}".encode()).hexdigest()[:16]
        out.append({"id": tid, "title": title, "version": "", "artists": split_artists(artist),
                    "album": "", "duration": 0})
    return out, bad


def vk_paste_source(title, text):
    tracks, bad = parse_track_lines(text)
    if not tracks:
        raise ValueError("Не нашли ни одной строки вида «Исполнитель — Название»")
    lib = load(lib_file("vk"), {"sources": [], "albums": []})
    title = (title or "").strip() or "VK Музыка"
    existing = next((s for s in lib["sources"] if s["key"].startswith("paste") and s["title"] == title), None)
    if existing:
        existing["tracks"] = tracks
    else:
        n = sum(1 for s in lib["sources"] if s["key"].startswith("paste"))
        key = f"paste{n}"
        while any(s["key"] == key for s in lib["sources"]):
            n += 1
            key = f"paste{n}"
        lib["sources"].append({"key": key, "title": title, "kind": "playlist", "tracks": tracks})
    lib["exported_at"] = int(time.time())
    save(lib_file("vk"), lib)
    return {"title": title, "count": len(tracks), "skipped": bad[:20], "skipped_count": len(bad)}


def vk_remove_source(key):
    lib = load(lib_file("vk"), None)
    if lib:
        lib["sources"] = [s for s in lib["sources"] if s["key"] != key]
        save(lib_file("vk"), lib)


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


# ---------- цели: YouTube Music и Spotify ----------

class YouTubeTarget:
    key, name = "youtube", "YouTube Music"
    batch = 50

    def __init__(self):
        self.yt = youtube_client()

    def find(self, src, log=None):
        yt = self.yt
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
            "ref": best["videoId"],
            "t_title": best.get("title", ""),
            "t_artists": ", ".join(a.get("name", "") for a in (best.get("artists") or [])),
        }

    def create_playlist(self, title, description, log=None):
        pid = retry(self.yt.create_playlist, title, description, privacy_status="PRIVATE", log=log)
        if not isinstance(pid, str):
            raise RuntimeError(f"Не удалось создать плейлист «{title}»: {pid}")
        return pid

    def add_items(self, pid, refs, log=None):
        retry(self.yt.add_playlist_items, pid, refs, duplicates=True, log=log)

    def like(self, refs, log=None):
        # по одному: у YouTube Music нет пакетного лайка
        for vid in refs:
            retry(self.yt.rate_song, vid, "LIKE", log=log)
            time.sleep(WRITE_DELAY)

    like_batch = 1

    def save_album(self, al, log=None):
        q = f"{al['artists'][0] if al['artists'] else ''} {al['title']}".strip()
        res = retry(self.yt.search, q, filter="albums", limit=5, log=log) or []
        time.sleep(SEARCH_DELAY)
        best, best_s = None, 0
        for c in res[:5]:
            sc = score({"title": al["title"], "artists": al["artists"], "duration": 0}, c)
            if sc > best_s:
                best, best_s = c, sc
        if not (best and best_s >= OK_SCORE and best.get("browseId")):
            return None
        apl = retry(self.yt.get_album, best["browseId"], log=log).get("audioPlaylistId")
        if not apl:
            return None
        retry(self.yt.rate_playlist, apl, "LIKE", log=log)
        return best["browseId"]

    @staticmethod
    def parse_ref(url):
        url = url.strip()
        if re.fullmatch(r"[\w-]{11}", url):
            return url
        u = urlparse(url)
        if u.netloc.endswith("youtu.be"):
            return u.path.strip("/")[:11] or None
        v = parse_qs(u.query).get("v")
        return v[0] if v else None

    @staticmethod
    def track_url(ref):
        return f"https://music.youtube.com/watch?v={ref}"

    @staticmethod
    def playlist_url(pid):
        return f"https://music.youtube.com/playlist?list={pid}"


class SpotifyTarget:
    key, name = "spotify", "Spotify"
    batch = 100        # POST /playlists/{id}/items — до 100 URI
    like_batch = 40    # PUT /me/library — до 40 URI

    def __init__(self):
        import spotify
        self.sp = spotify.client()

    @staticmethod
    def _cand(item):
        # приводим к виду, который понимает score()
        title = re.sub(r"\s+-\s+.*$", "", item.get("name", ""))  # «Song - Remastered 2011» → «Song»
        return {"title": title or item.get("name", ""), "artists": item.get("artists") or [],
                "duration_seconds": (item.get("duration_ms") or 0) / 1000}

    def find(self, src, log=None):
        artist = src["artists"][0] if src["artists"] else ""
        title = src["title"]
        queries = [f"{artist} {title} {src.get('version', '')}".strip(),
                   f'track:"{norm(title)}" artist:"{norm(artist)}"']
        best, best_s = None, 0.0
        for q in queries:
            res = retry(self.sp.search, q, "track", log=log) or []
            time.sleep(SPOTIFY_DELAY)
            for item in res:
                if not item or not item.get("uri"):
                    continue
                s = score(src, self._cand(item))
                if s > best_s:
                    best, best_s = item, s
            if best_s >= OK_SCORE:
                break
        if not best or best_s < CHECK_SCORE:
            return {"status": "notfound", "score": round(best_s, 3)}
        return {
            "status": "ok" if best_s >= OK_SCORE else "check",
            "score": round(best_s, 3),
            "ref": best["uri"],
            "t_title": best.get("name", ""),
            "t_artists": ", ".join(a.get("name", "") for a in (best.get("artists") or [])),
        }

    def create_playlist(self, title, description, log=None):
        pl = retry(self.sp.req, "POST", "/me/playlists",
                   json={"name": title, "description": description, "public": False}, log=log)
        return pl["id"]

    def add_items(self, pid, refs, log=None):
        retry(self.sp.req, "POST", f"/playlists/{pid}/items", json={"uris": refs}, log=log)

    def like(self, refs, log=None):
        retry(self.sp.req, "PUT", "/me/library", params={"uris": ",".join(refs)}, log=log)
        time.sleep(SPOTIFY_DELAY)

    def save_album(self, al, log=None):
        q = f"{al['artists'][0] if al['artists'] else ''} {al['title']}".strip()
        res = retry(self.sp.search, q, "album", log=log) or []
        time.sleep(SPOTIFY_DELAY)
        best, best_s = None, 0
        for c in res:
            if not c:
                continue
            sc = score({"title": al["title"], "artists": al["artists"], "duration": 0},
                       {"title": c.get("name", ""), "artists": c.get("artists") or []})
            if sc > best_s:
                best, best_s = c, sc
        if not (best and best_s >= OK_SCORE):
            return None
        retry(self.sp.req, "PUT", "/me/library", params={"uris": best["uri"]}, log=log)
        return best["uri"]

    @staticmethod
    def parse_ref(url):
        url = url.strip()
        m = re.search(r"(?:spotify:track:|open\.spotify\.com/(?:intl-\w+/)?track/)([A-Za-z0-9]{22})", url)
        if m:
            return "spotify:track:" + m.group(1)
        if re.fullmatch(r"[A-Za-z0-9]{22}", url):
            return "spotify:track:" + url
        return None

    @staticmethod
    def track_url(ref):
        return "https://open.spotify.com/track/" + ref.rsplit(":", 1)[-1]

    @staticmethod
    def playlist_url(pid):
        return "https://open.spotify.com/playlist/" + pid


SPOTIFY_DELAY = 0.15
TARGET_CLASSES = {"youtube": YouTubeTarget, "spotify": SpotifyTarget}


def target_class(target):
    return TARGET_CLASSES[target]


# совместимость со старым кодом
def find_track(yt, src, log=None):
    t = YouTubeTarget.__new__(YouTubeTarget)
    t.yt = yt
    return t.find(src, log)


def parse_video_id(url):
    return YouTubeTarget.parse_ref(url)


def selected_sources(lib, selected):
    return [s for s in lib["sources"] if s["key"] in selected]


def match_library(lib, selected, log, progress, stop, target="youtube"):
    tgt = target_class(target)()
    matches = load_matches(target)
    todo = {}
    for s in selected_sources(lib, selected):
        for t in s["tracks"]:
            if t["id"] not in matches:
                todo[t["id"]] = t
    log(f"К поиску в {tgt.name}: {len(todo)} треков (уже найдено ранее: {len(matches)})")
    items = list(todo.values())
    for i, t in enumerate(items, 1):
        stop()
        label = f"{', '.join(t['artists'])} — {t['title']}"
        progress(i - 1, len(items), label)
        try:
            matches[t["id"]] = tgt.find(t, log)
        except Exception as e:
            log(f"Пропуск «{label}»: {e}", "warn")
            continue
        if matches[t["id"]]["status"] == "notfound":
            log(f"Не найден: {label}", "warn")
        if i % 20 == 0:
            save_matches(target, matches)
    save_matches(target, matches)
    progress(len(items), len(items), "")
    return matches


# ---------- 3. импорт ----------

def _refs(tracks, matches, strict):
    allowed = {"ok", "manual"} if strict else {"ok", "check", "manual"}
    seen, out = set(), []
    for t in tracks:
        m = matches.get(t["id"])
        if m and not m.get("excluded") and m["status"] in allowed and m.get("ref") and m["ref"] not in seen:
            seen.add(m["ref"])
            out.append(m["ref"])
    return out


def _fill_playlist(tgt, state, sfile, key, title, desc, ids, log, stop):
    st = state.setdefault("playlists", {}).get(key)
    if not st:
        pid = tgt.create_playlist(title, desc, log)
        st = state["playlists"][key] = {"id": pid, "added": 0, "title": title}
        save(sfile, state)
        time.sleep(WRITE_DELAY)
    for part in chunks(ids[st["added"]:], tgt.batch):
        stop()
        tgt.add_items(st["id"], part, log)
        st["added"] += len(part)
        save(sfile, state)
        time.sleep(WRITE_DELAY)
    log(f"Плейлист «{title}»: {st['added']} треков", "ok")


def import_library(lib, selected, opts, log, progress, stop, source="yandex", target="youtube"):
    tgt = target_class(target)()
    matches = load_matches(target)
    sfile = state_file(source, target)
    state = load(sfile, {})
    prefix = opts.get("prefix", "")
    strict = opts.get("strict", False)
    desc = f"Перенесено из {SOURCES.get(source, source)}"
    srcs = selected_sources(lib, selected)
    albums = lib.get("albums", []) if opts.get("albums") else []
    total = len(srcs) + len(albums)
    step = 0

    for s in srcs:
        stop()
        progress(step, total, s["title"])
        ids = _refs(s["tracks"], matches, strict)
        if ids:
            _fill_playlist(tgt, state, sfile, s["key"] + ":" + s["title"], prefix + s["title"], desc, ids, log, stop)
        if s["kind"] == "likes" and opts.get("like_songs") and ids:
            done = set(state.get("liked", []))
            todo = [v for v in reversed(ids) if v not in done]
            log(f"Добавляю в любимые: {len(todo)} треков")
            for i, part in enumerate(chunks(todo, tgt.like_batch), 1):
                stop()
                progress(step, total, f"Любимые: {min(i * tgt.like_batch, len(todo))}/{len(todo)}")
                tgt.like(part, log)
                done.update(part)
                state["liked"] = list(done)
                save(sfile, state)
        step += 1

    saved = state.setdefault("albums", {})
    for al in albums:
        stop()
        progress(step, total, f"Альбом: {al['title']}")
        step += 1
        if al["id"] in saved:
            continue
        name = f"{', '.join(al['artists'])} — {al['title']}"
        ref = tgt.save_album(al, log)
        if ref:
            saved[al["id"]] = ref
            log(f"Альбом сохранён: {name}", "ok")
            time.sleep(WRITE_DELAY)
        else:
            state.setdefault("albums_missing", {})[al["id"]] = name
            log(f"Альбом не найден: {name}", "warn")
        save(sfile, state)

    progress(total, total, "")
    return state
