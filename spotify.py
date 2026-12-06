"""Spotify Web API: вход через OAuth (PKCE, без client secret) и запросы.

Нужно своё приложение на https://developer.spotify.com/dashboard (бесплатно, но с
февраля 2026 владелец приложения должен иметь Spotify Premium). Учтены правила
Development Mode (февраль 2026): плейлисты создаются через POST /me/playlists,
треки добавляются через /playlists/{id}/items, поиск отдаёт максимум 10 результатов.
"""
import base64
import hashlib
import secrets
import time
from urllib.parse import urlencode

import requests

import core

API = "https://api.spotify.com/v1"
AUTH = "https://accounts.spotify.com/authorize"
TOKEN = "https://accounts.spotify.com/api/token"
TOKEN_FILE = core.P("spotify_token.json")
SCOPES = " ".join([
    "playlist-modify-private", "playlist-modify-public",   # создать плейлисты
    "user-library-modify", "user-follow-modify",           # «Любимые треки», альбомы (PUT /me/library)
])


class AuthError(Exception):
    pass


def auth_url(client_id, redirect_uri):
    """Возвращает (url, pending): pending нужно сохранить до возврата в callback."""
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(16)
    url = AUTH + "?" + urlencode({
        "client_id": client_id, "response_type": "code", "redirect_uri": redirect_uri,
        "scope": SCOPES, "code_challenge_method": "S256", "code_challenge": challenge, "state": state,
    })
    return url, {"verifier": verifier, "state": state, "client_id": client_id, "redirect_uri": redirect_uri}


def _store(tok, client_id, old=None):
    tok["expires_at"] = time.time() + int(tok.get("expires_in", 3600)) - 60
    tok["client_id"] = client_id
    if not tok.get("refresh_token") and old:
        tok["refresh_token"] = old.get("refresh_token")
    core.save(TOKEN_FILE, tok)
    return tok


def exchange_code(pending, code):
    r = requests.post(TOKEN, data={
        "grant_type": "authorization_code", "code": code, "redirect_uri": pending["redirect_uri"],
        "client_id": pending["client_id"], "code_verifier": pending["verifier"],
    }, timeout=30)
    if r.status_code != 200:
        raise AuthError(f"Spotify не выдал токен: {r.status_code} {r.text[:200]}")
    return _store(r.json(), pending["client_id"])


class Spotify:
    def __init__(self, tok):
        self.tok = tok
        self.s = requests.Session()

    def _refresh(self):
        r = self.s.post(TOKEN, data={"grant_type": "refresh_token", "refresh_token": self.tok.get("refresh_token"),
                                     "client_id": self.tok["client_id"]}, timeout=30)
        if r.status_code != 200:
            raise AuthError("Сессия Spotify истекла — подключите Spotify заново")
        self.tok = _store(r.json(), self.tok["client_id"], self.tok)

    def req(self, method, path, **kw):
        for _ in range(6):
            if time.time() > self.tok.get("expires_at", 0):
                self._refresh()
            r = self.s.request(method, API + path, timeout=30,
                               headers={"Authorization": f"Bearer {self.tok['access_token']}"}, **kw)
            if r.status_code == 429:
                time.sleep(min(int(r.headers.get("Retry-After", "5")) + 1, 120))
                continue
            if r.status_code == 401:
                self._refresh()
                continue
            if r.status_code == 403:
                raise AuthError("Spotify: доступ запрещён (403). Проверьте, что у владельца приложения есть Premium "
                                "и ваш аккаунт добавлен в User Management приложения.")
            if r.status_code >= 400:
                raise RuntimeError(f"Spotify {method} {path}: {r.status_code} {r.text[:200]}")
            return r.json() if r.content else None
        raise RuntimeError("Spotify: слишком много повторов (лимит запросов)")

    def search(self, q, kind="track"):
        # В Development Mode limit не больше 10
        res = self.req("GET", "/search", params={"q": q, "type": kind, "limit": 10})
        return (res or {}).get(kind + "s", {}).get("items", [])

    def me(self):
        return self.req("GET", "/me")


def client():
    tok = core.load(TOKEN_FILE, None)
    if not tok:
        raise AuthError("Spotify не подключён")
    return Spotify(tok)


def check():
    me = client().me() or {}
    return me.get("display_name") or me.get("id") or "аккаунт Spotify"


def disconnect():
    import os
    if os.path.exists(TOKEN_FILE):
        os.remove(TOKEN_FILE)
