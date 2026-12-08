#!/usr/bin/env python3
"""
txt2spotify — переносит треки из txt-файла в аккаунт Spotify.

Только стандартная библиотека Python 3.8+, без pip install.
Авторизация: OAuth Authorization Code + PKCE (нужен только Client ID).
Эндпоинты соответствуют Spotify Web API после изменений февраля 2026:
  POST /me/playlists, POST /playlists/{id}/items, PUT /me/library, search limit<=10.

Примеры:
  python txt2spotify.py tracks.txt --client-id XXX --playlist "Из Яндекса"
  python txt2spotify.py tracks.txt --client-id XXX --like
  python txt2spotify.py tracks.txt --client-id XXX --dry-run      # только поиск, без записи
  python txt2spotify.py tracks.txt --client-id XXX --order title-artist
"""

import argparse
import base64
import csv
import difflib
import hashlib
import http.server
import json
import os
import re
import secrets
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

API = "https://api.spotify.com/v1"
AUTH_URL = "https://accounts.spotify.com/authorize"
TOKEN_URL = "https://accounts.spotify.com/api/token"
SCOPES = "playlist-modify-private playlist-modify-public user-library-modify user-read-private"
DEFAULT_REDIRECT = "http://127.0.0.1:8888/callback"

TOKEN_FILE = ".spotify_token.json"
CACHE_FILE = ".txt2spotify_cache.json"

# Разделители "исполнитель - название": тире разных видов, табуляция
SEPARATORS = [" — ", " – ", " - ", "\t", " -- ", " | "]


# ───────────────────────────── Разбор файла ─────────────────────────────

def parse_line(line, order):
    """Возвращает (artist, title) или (None, raw), если разделить не удалось."""
    s = line.strip().lstrip("﻿")
    if not s or s.startswith("#"):
        return None
    # убрать нумерацию: "1. ", "01) ", "12 - " в начале
    s = re.sub(r"^\s*\d{1,5}\s*[.)]\s+", "", s)
    s = re.sub(r"^\s*\d{1,5}\s+[-–—]\s+", "", s)
    # убрать длительность в конце: "3:45", "(03:45)", "[1:02:03]"
    s = re.sub(r"\s*[\(\[]?\d{1,2}:\d{2}(:\d{2})?[\)\]]?\s*$", "", s)
    s = s.strip()
    if not s:
        return None
    for sep in SEPARATORS:
        if sep in s:
            a, b = s.split(sep, 1)
            a, b = a.strip(), b.strip()
            if a and b:
                return (a, b) if order == "artist-title" else (b, a)
    return (None, s)


def read_tracks(path, order):
    with open(path, "r", encoding="utf-8-sig", errors="replace") as f:
        lines = f.readlines()
    out = []
    for i, line in enumerate(lines, 1):
        parsed = parse_line(line, order)
        if parsed:
            out.append({"line": i, "raw": line.strip(), "artist": parsed[0], "title": parsed[1]})
    return out


# ───────────────────────────── Сравнение строк ─────────────────────────────

_FEAT = re.compile(r"\s*[\(\[]?\s*(feat\.?|ft\.?|featuring|при уч\.?)\s.*$", re.I)
_BRACKETS = re.compile(r"\s*[\(\[][^\)\]]*[\)\]]")


def norm(s):
    s = unicodedata.normalize("NFKC", s or "").lower().replace("ё", "е")
    s = _FEAT.sub("", s)
    s = _BRACKETS.sub("", s)
    s = re.sub(r"[^\w\s]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def sim(a, b):
    a, b = norm(a), norm(b)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    if a in b or b in a:
        return 0.9
    return difflib.SequenceMatcher(None, a, b).ratio()


def score(item, artist, title):
    t = sim(title, item["name"])
    names = [x["name"] for x in item.get("artists", [])]
    if artist:
        # исполнитель в файле может быть "A, B" или "A & B" — сравниваем с лучшим совпадением
        parts = [p for p in re.split(r",|&| feat\.? | ft\.? | x ", artist, flags=re.I) if p.strip()]
        a = max((sim(p, n) for p in parts for n in names), default=0.0)
        a = max(a, sim(artist, ", ".join(names)))
        return 0.55 * t + 0.45 * a
    # без исполнителя: сравниваем строку целиком с "artist title"
    full = " ".join(names) + " " + item["name"]
    return max(t, sim(title, full))


# ───────────────────────────── HTTP / Auth ─────────────────────────────

class Spotify:
    def __init__(self, client_id, redirect_uri):
        self.client_id = client_id
        self.redirect_uri = redirect_uri
        self.token = None

    # --- token storage ---
    def _save(self, tok):
        tok["obtained_at"] = int(time.time())
        self.token = tok
        with open(TOKEN_FILE, "w") as f:
            json.dump(tok, f)
        try:
            os.chmod(TOKEN_FILE, 0o600)
        except OSError:
            pass

    def _post_token(self, data):
        req = urllib.request.Request(
            TOKEN_URL,
            data=urllib.parse.urlencode(data).encode(),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)

    def auth(self):
        if os.path.exists(TOKEN_FILE):
            try:
                with open(TOKEN_FILE) as f:
                    tok = json.load(f)
                if set(SCOPES.split()) <= set(tok.get("scope", "").split()) and tok.get("refresh_token"):
                    self.token = tok
                    self.refresh()
                    return
            except Exception:
                pass
        self._login()

    def refresh(self):
        tok = self._post_token({
            "grant_type": "refresh_token",
            "refresh_token": self.token["refresh_token"],
            "client_id": self.client_id,
        })
        tok.setdefault("refresh_token", self.token["refresh_token"])
        tok.setdefault("scope", self.token.get("scope", ""))
        self._save(tok)

    def _login(self):
        verifier = base64.urlsafe_b64encode(secrets.token_bytes(64)).rstrip(b"=").decode()
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        state = secrets.token_urlsafe(16)
        url = AUTH_URL + "?" + urllib.parse.urlencode({
            "client_id": self.client_id,
            "response_type": "code",
            "redirect_uri": self.redirect_uri,
            "code_challenge_method": "S256",
            "code_challenge": challenge,
            "scope": SCOPES,
            "state": state,
        })

        parsed = urllib.parse.urlparse(self.redirect_uri)
        result = {}

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                if urllib.parse.urlparse(self.path).path != parsed.path:
                    self.send_response(404); self.end_headers(); return
                result.update({k: v[0] for k, v in q.items()})
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                msg = "Готово, можно закрыть вкладку." if "code" in q else "Ошибка авторизации: " + q.get("error", ["?"])[0]
                self.wfile.write(f"<h2>{msg}</h2>".encode())

            def log_message(self, *a):
                pass

        srv = http.server.HTTPServer((parsed.hostname, parsed.port or 80), Handler)
        th = threading.Thread(target=srv.handle_request, daemon=True)
        th.start()
        print("\nОткрываю браузер для входа в Spotify. Если не открылся — перейдите по ссылке:\n" + url + "\n")
        webbrowser.open(url)
        th.join(timeout=300)
        srv.server_close()

        if result.get("state") != state or "code" not in result:
            sys.exit(f"Авторизация не удалась: {result.get('error', 'нет ответа за 5 минут')}")
        tok = self._post_token({
            "grant_type": "authorization_code",
            "code": result["code"],
            "redirect_uri": self.redirect_uri,
            "client_id": self.client_id,
            "code_verifier": verifier,
        })
        self._save(tok)

    # --- requests ---
    def call(self, method, path, params=None, body=None, _retry=0):
        if self.token and time.time() > self.token["obtained_at"] + self.token.get("expires_in", 3600) - 60:
            self.refresh()
        url = API + path
        if params:
            url += "?" + urllib.parse.urlencode(params, safe=":,")
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers={
            "Authorization": "Bearer " + self.token["access_token"],
            "Content-Type": "application/json",
        })
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                raw = r.read()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            text = e.read().decode(errors="replace")
            if e.code == 429 and _retry < 8:
                wait = int(e.headers.get("Retry-After", "5")) + 1
                print(f"  лимит запросов, жду {wait} с…")
                time.sleep(wait)
                return self.call(method, path, params, body, _retry + 1)
            if e.code == 401 and _retry < 1:
                self.refresh()
                return self.call(method, path, params, body, _retry + 1)
            if e.code >= 500 and _retry < 3:
                time.sleep(2 ** _retry)
                return self.call(method, path, params, body, _retry + 1)
            hint = ""
            if e.code == 403 and "scope" in text.lower():
                hint = ("\nПодсказка: токену не хватает разрешений. Удалите " + TOKEN_FILE +
                        " и запустите скрипт заново, чтобы войти с новыми scope.")
            elif e.code == 403:
                hint = ("\nПодсказка: у владельца приложения должен быть Spotify Premium, а ваш аккаунт "
                        "должен быть добавлен в User Management приложения на developer.spotify.com.")
            raise SystemExit(f"Ошибка API {e.code} {method} {path}: {text}{hint}")
        except urllib.error.URLError as e:
            if _retry < 3:
                time.sleep(2)
                return self.call(method, path, params, body, _retry + 1)
            raise SystemExit(f"Сетевая ошибка: {e}")


# ───────────────────────────── Поиск ─────────────────────────────

def search_track(sp, artist, title):
    queries = []
    if artist:
        queries.append(f'track:"{title}" artist:"{artist}"')
        queries.append(f"{artist} {title}")
        # без скобок / feat
        t2 = _BRACKETS.sub("", _FEAT.sub("", title)).strip()
        if t2 and t2 != title:
            queries.append(f"{artist} {t2}")
    else:
        queries.append(title)

    best, best_score = None, 0.0
    seen = set()
    for q in queries:
        res = sp.call("GET", "/search", {"q": q, "type": "track", "limit": 10, "market": "from_token"})
        for item in (res.get("tracks") or {}).get("items") or []:
            if not item or item["id"] in seen:
                continue
            seen.add(item["id"])
            s = score(item, artist, title)
            if s > best_score:
                best, best_score = item, s
        if best_score >= 0.92:
            break
    return best, best_score


def load_cache():
    if os.path.exists(CACHE_FILE):
        try:
            with open(CACHE_FILE, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def save_cache(cache):
    with open(CACHE_FILE, "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False)


# ───────────────────────────── main ─────────────────────────────

def chunks(lst, n):
    for i in range(0, len(lst), n):
        yield lst[i:i + n]


def main():
    ap = argparse.ArgumentParser(description="Перенос треков из txt в Spotify")
    ap.add_argument("file", help="txt-файл, по треку на строку (\"Исполнитель - Название\")")
    ap.add_argument("--client-id", default=os.environ.get("SPOTIFY_CLIENT_ID"),
                    help="Client ID приложения Spotify (или переменная SPOTIFY_CLIENT_ID)")
    ap.add_argument("--redirect-uri", default=DEFAULT_REDIRECT,
                    help=f"должен совпадать с указанным в приложении (по умолчанию {DEFAULT_REDIRECT})")
    ap.add_argument("--playlist", help="название нового плейлиста (по умолчанию — имя файла)")
    ap.add_argument("--public", action="store_true", help="сделать плейлист публичным")
    ap.add_argument("--like", action="store_true", help="добавить треки в «Любимые треки»")
    ap.add_argument("--no-playlist", action="store_true", help="не создавать плейлист (вместе с --like)")
    ap.add_argument("--order", choices=["artist-title", "title-artist"], default="artist-title",
                    help="порядок в строке (по умолчанию artist-title)")
    ap.add_argument("--min-score", type=float, default=0.70,
                    help="порог совпадения 0..1 (по умолчанию 0.70)")
    ap.add_argument("--keep-duplicates", action="store_true", help="не убирать повторы")
    ap.add_argument("--dry-run", action="store_true", help="только найти треки и сделать отчёт")
    args = ap.parse_args()

    if not args.client_id:
        sys.exit("Нужен --client-id (или переменная окружения SPOTIFY_CLIENT_ID).")
    if args.no_playlist and not args.like:
        sys.exit("--no-playlist имеет смысл только вместе с --like.")

    tracks = read_tracks(args.file, args.order)
    if not tracks:
        sys.exit("В файле не найдено ни одного трека.")
    print(f"Строк с треками: {len(tracks)}")

    sp = Spotify(args.client_id, args.redirect_uri)
    sp.auth()
    me = sp.call("GET", "/me")
    print(f"Аккаунт: {me.get('display_name') or me.get('id')}")

    cache = load_cache()
    base = os.path.splitext(args.file)[0]
    found, missing, weak = [], [], []

    for n, t in enumerate(tracks, 1):
        key = f"{t['artist'] or ''}\u0001{t['title']}"
        if key in cache:
            hit = cache[key]
        else:
            item, s = search_track(sp, t["artist"], t["title"])
            hit = None
            if item:
                hit = {"uri": item["uri"], "name": item["name"],
                       "artists": ", ".join(a["name"] for a in item["artists"]), "score": round(s, 3)}
            cache[key] = hit
            if n % 20 == 0:
                save_cache(cache)

        label = f"{t['artist']} - {t['title']}" if t["artist"] else t["title"]
        if hit and hit["score"] >= args.min_score:
            found.append((t, hit))
            mark = "✓" if hit["score"] >= 0.85 else "≈"
            if hit["score"] < 0.85:
                weak.append((t, hit))
            print(f"[{n}/{len(tracks)}] {mark} {label}  →  {hit['artists']} - {hit['name']} ({hit['score']:.2f})")
        else:
            missing.append((t, hit))
            print(f"[{n}/{len(tracks)}] ✗ {label}")
    save_cache(cache)

    # отчёты
    with open(base + "_not_found.txt", "w", encoding="utf-8") as f:
        for t, hit in missing:
            extra = f"   # ближайшее: {hit['artists']} - {hit['name']} ({hit['score']})" if hit else ""
            f.write(t["raw"] + extra + "\n")
    with open(base + "_report.csv", "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["line", "source", "status", "spotify_artist", "spotify_title", "score", "uri"])
        for t, hit in found:
            w.writerow([t["line"], t["raw"], "found" if hit["score"] >= 0.85 else "check",
                        hit["artists"], hit["name"], hit["score"], hit["uri"]])
        for t, hit in missing:
            w.writerow([t["line"], t["raw"], "missing",
                        hit["artists"] if hit else "", hit["name"] if hit else "",
                        hit["score"] if hit else "", hit["uri"] if hit else ""])

    uris = [h["uri"] for _, h in found]
    if not args.keep_duplicates:
        uris = list(dict.fromkeys(uris))

    print(f"\nНайдено: {len(found)} (из них проверить: {len(weak)}), не найдено: {len(missing)}")
    print(f"Отчёты: {base}_report.csv, {base}_not_found.txt")

    if args.dry_run or not uris:
        print("Режим --dry-run: в аккаунт ничего не записано." if args.dry_run else "Нечего добавлять.")
        return

    if not args.no_playlist:
        name = args.playlist or os.path.basename(base)
        pl = sp.call("POST", "/me/playlists", body={
            "name": name, "public": bool(args.public),
            "description": "Импортировано скриптом txt2spotify",
        })
        for part in chunks(uris, 100):
            sp.call("POST", f"/playlists/{pl['id']}/items", body={"uris": part})
        print(f"Плейлист «{name}»: {len(uris)} треков → {pl.get('external_urls', {}).get('spotify', '')}")

    if args.like:
        # Spotify показывает последние добавленные сверху — идём с конца, чтобы порядок совпал с файлом
        for part in chunks(list(reversed(uris)), 40):
            sp.call("PUT", "/me/library", params={"uris": ",".join(part)})
            time.sleep(0.3)
        print(f"В «Любимые треки» добавлено: {len(uris)}")


if __name__ == "__main__":
    main()
