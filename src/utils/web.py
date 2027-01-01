"""The Dubarr web UI and its JSON API."""

import base64
import glob
import hmac
import io
import json
import os
import posixpath
import re
import threading
import time
import zipfile
from collections import deque
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import utils.auth as auth
import utils.config as config
import utils.status as status
from core import plan as plans
from core.engine import AUTO_TAGGED, ERROR, NOT_BAZARR, SEEDING, TOO_SMALL, Busy, next_working, working_hours
from core import detect as detection
from core.probe import find_sidecars
from core.swap import SwapError
from core.tagging import TEXT_SUBTITLES, TagError, audio_sample, subtitle_lines, subtitle_stills
from services import push
from services.connections import Arr, Bazarr, Emby, Jellyfin, Plex, ServiceError, webhook_paths
from utils.languages import LANGUAGES, name, normalise
from utils.logger import logger
from utils.paths import to_local

WEB_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "web")
STATIC = {
    "/static/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/static/app.css": ("app.css", "text/css; charset=utf-8"),
    "/static/login.js": ("login.js", "text/javascript; charset=utf-8"),
    "/static/icon.svg": ("icon.svg", "image/svg+xml"),
    "/static/icon.png": ("icon.png", "image/png"),
}
COOKIE = "dubarr_session"
LOG_LINE = re.compile(r"^(?P<time>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) \[(?P<level>[A-Z]+)\] (?P<message>.*)$")
SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'; form-action 'self'; base-uri 'none'",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}

# The order the Dashboard lists them in
STATUSES = {
    plans.CHANGE: "Will be changed",
    NOT_BAZARR: "Subtitles not from Bazarr",
    SEEDING: "Hardlinked (seeding)",
    TOO_SMALL: "Not worth rewriting",
    plans.NO_WANTED_AUDIO: "No wanted audio",
    AUTO_TAGGED: "Tagged automatically",
    plans.UNKNOWN_AUDIO: "Untagged audio",
    plans.UNKNOWN_SUBTITLES: "Untagged subtitles",
    plans.UNKNOWN_ORIGINAL: "Original language unknown",
    plans.ORIGINAL_ONLY: "Original language only",
    ERROR: "Problems",
    plans.NO_AUDIO: "No audio",
    plans.CLEAN: "Already clean",
    "ignored": "Left alone (restored)",
}

engine = None  # set by serve()
_clash_cache = (0.0, [])  # Bazarr's language profiles change rarely, so they're checked every 10 minutes
_clash_checking = threading.Lock()  # one check at a time, in the background, so the Dashboard never waits for Bazarr


class Handler(BaseHTTPRequestHandler):
    server_version = "Dubarr"
    sys_version = ""

    def log_message(self, format, *args):
        pass

    # Helpers

    @property
    def ip(self):
        return self.client_address[0]

    def token(self):
        cookie = SimpleCookie(self.headers.get("Cookie", ""))
        return cookie[COOKIE].value if COOKIE in cookie else ""

    def user(self):
        """The signed-in user, "(local network)" with the LAN bypass, or None."""
        user = auth.session_user(self.token())
        if user:
            return user
        if auth.has_account() and auth.lan_bypass(self.ip, self.headers):
            return "(local network)"
        return None

    def send(self, code, body=b"", content_type="application/json", headers=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for k, v in {**SECURITY_HEADERS, **(headers or {})}.items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def redirect(self, location):
        self.send(302, b"", "text/plain", {"Location": location})

    def page(self, name):
        with open(os.path.join(WEB_DIR, name), "rb") as f:
            self.send(200, f.read(), "text/html; charset=utf-8")

    def body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length > 1_000_000:
            raise ValueError("Request too large")
        try:
            return json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            raise ValueError("Invalid JSON")

    def session_cookie(self, token, max_age):
        return f"{COOKIE}={token}; HttpOnly; SameSite=Strict; Path=/; Max-Age={max_age}"

    # Routing

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        url = urlparse(self.path)
        path = url.path
        query = {k: v[0] for k, v in parse_qs(url.query).items()}

        try:
            if path in STATIC:
                name, content_type = STATIC[path]
                with open(os.path.join(WEB_DIR, name), "rb") as f:
                    return self.send(200, f.read(), content_type)

            if path == "/health":
                result = status.health()
                code = 200 if result["healthy"] else 503
                # Without a login, only say whether Dubarr is healthy
                return self.send(code, result if self.user() else {"healthy": result["healthy"]})

            if path == "/login":
                if not auth.has_account():
                    return self.redirect("/setup")
                if self.user():
                    return self.redirect("/")
                return self.page("login.html")

            if path == "/setup":
                if auth.has_account():
                    return self.redirect("/login")
                return self.page("setup.html")

            if path == "/api/session":
                return self.send(200, {
                    "user": self.user(),
                    "has_account": auth.has_account(),
                    "needs_setup": not auth.has_account(),
                    "password_rules": [{"id": i, "text": t} for i, t, _ in auth.PASSWORD_RULES],
                    "locked_for": auth.locked_for(self.ip),
                })

            # Everything below needs a login
            if not self.user():
                if path.startswith("/api/"):
                    return self.send(401, {"error": "Please log in"})
                return self.redirect("/login" if auth.has_account() else "/setup")

            if path == "/":
                return self.page("app.html")
            if path == "/api/status":
                return self.send(200, status_report())
            if path == "/api/dashboard":
                return self.send(200, dashboard())
            if path == "/api/files":
                return self.send(200, files(query))
            if path == "/api/history":
                return self.send(200, history(query))
            if path == "/api/settings":
                return self.send(200, {
                    "tabs": config.TABS,
                    # Without defaults: they come from environment variables and can
                    # hold API keys. Only values, with secrets masked, go to the browser.
                    "fields": [{k: v for k, v in f.items() if k != "default"} for f in config.FIELDS],
                    "values": config.public_values(),
                    "languages": {code: name for code, (name, _) in LANGUAGES.items()},
                    "username": auth.username(),
                    "webhook_path": f"/api/webhook?token={config.webhook_token()}",
                })
            if path == "/api/sample":
                info = engine.known_file(query.get("path", ""))
                sample = audio_sample(info, int(query.get("index", -1)), part=int(query.get("part", 0)))
                return self.send(200, sample, "audio/mpeg")
            if path == "/api/subtitle-lines":
                info = engine.known_file(query.get("path", ""))
                index = int(query.get("index", -1))
                track = next((t for t in info.tracks if t.index == index and t.type == "subtitle"), None)
                if track and track.codec not in TEXT_SUBTITLES:
                    # Pictures, like Blu-ray PGS: stills of the film with the subtitles on
                    stills = subtitle_stills(info, index)
                    return self.send(200, {"stills": ["data:image/jpeg;base64," + base64.b64encode(s).decode()
                                                      for s in stills]})
                return self.send(200, {"lines": subtitle_lines(info, index)})
            if path == "/api/file-lines":
                # A few lines of a subtitle file beside the film, from about a quarter of the way in
                video, file = query.get("path", ""), query.get("file", "")
                if file not in [f["path"] for f in find_sidecars(video) if f["text"]] or not engine.library_for(video):
                    raise ValueError("That isn't a text subtitle file beside a film in your libraries")
                lines = detection.file_lines(file)
                if not lines:
                    raise ValueError("No lines found in this file")
                start = len(lines) // 4 if len(lines) > 40 else 0
                return self.send(200, {"lines": lines[start:start + 12]})
            if path == "/api/logs":
                return self.send(200, read_logs(query.get("filter", "all")))
            if path == "/api/logs/download":
                return self.send(200, zip_logs(), "application/zip", {
                    "Content-Disposition": f'attachment; filename="dubarr-logs-{time.strftime("%Y%m%d-%H%M%S")}.zip"'
                })

            self.send(404, {"error": "Not found"})
        except (TagError, ValueError) as e:
            self.send(400, {"error": str(e)})
        except Exception as e:
            logger.error(f"Web UI error on {path} | {e}")
            self.send(500, {"error": str(e)})

    def do_POST(self):
        self.handle_write()

    def do_PUT(self):
        self.handle_write()

    def handle_write(self):
        url = urlparse(self.path)
        path = url.path

        # Radarr and Sonarr can't log in or add headers, so the webhook carries its own secret
        if path == "/api/webhook":
            token = parse_qs(url.query).get("token", [""])[0]
            if not hmac.compare_digest(token, config.webhook_token()):
                return self.send(403, {"error": "Wrong webhook token"})
            try:
                payload = self.body()
                if not isinstance(payload, dict):
                    raise ValueError("Expected a JSON object")
                return self.send(200, webhook(payload))
            except ValueError as e:
                return self.send(400, {"error": str(e)})

        # Only accept writes from Dubarr's own pages: a form on another site
        # can't set this header, and the session cookie is SameSite=Strict too
        if self.headers.get("X-Dubarr") != "1":
            return self.send(403, {"error": "Missing request header"})

        try:
            data = self.body()

            if path == "/api/setup":
                if auth.has_account():
                    return self.send(403, {"error": "An account already exists"})
                if auth.locked_for(self.ip):
                    return self.send(429, {"error": "Too many attempts. Try again in a few minutes"})
                if not auth.can_create_account(data.get("code")):
                    # Count it like a failed login, so the code can't be guessed
                    auth.login(self.ip, "", "")
                    logger.warning(f"Wrong setup code entered from {self.ip}")
                    return self.send(403, {"error": "That setup code isn't right. It's in Dubarr's log"})
                auth.set_password(data.get("username"), data.get("password"))
                logger.info(f"Created web UI account {auth.username()}")
                token = auth.login(self.ip, data.get("username"), data.get("password"))
                return self.send(200, {"ok": True}, headers={"Set-Cookie": self.session_cookie(token, auth.SESSION_SECONDS)})

            if path == "/api/login":
                if wait := auth.locked_for(self.ip):
                    return self.send(429, {"error": f"Too many attempts. Try again in {wait // 60 + 1} minute(s)"})
                token = auth.login(self.ip, data.get("username"), data.get("password"))
                if not token:
                    logger.warning(f"Failed web UI login from {self.ip}")
                    if wait := auth.locked_for(self.ip):
                        return self.send(429, {"error": f"Too many attempts. Try again in {wait // 60 + 1} minute(s)"})
                    return self.send(401, {"error": "Wrong username or password"})
                return self.send(200, {"ok": True}, headers={"Set-Cookie": self.session_cookie(token, auth.SESSION_SECONDS)})

            if path == "/api/logout":
                auth.logout(self.token())
                return self.send(200, {"ok": True}, headers={"Set-Cookie": self.session_cookie("", 0)})

            if not self.user():
                return self.send(401, {"error": "Please log in"})

            if path == "/api/settings":
                changes = data.get("values") or {}
                errors = config.update(changes)
                if errors:
                    return self.send(400, {"errors": errors})
                logger.info(f"Settings saved ({', '.join(sorted(changes.keys()))})")
                # Languages or the Bazarr connection may have changed: check the profiles again
                global _clash_cache
                _clash_cache = (0.0, [])
                # New languages or libraries change what's wanted: re-check (quick, nothing is re-read)
                if {"audio_languages", "subtitle_languages", "strip_audio", "strip_subtitles", "strip_commentary",
                        "one_audio_per_language", "one_subtitle_per_language", "assume_unlabelled_is_full",
                        "min_saving_mb", "strip_subtitle_files", "prefer_text_files", "mux_subtitle_files", "keep_original_audio", "original_only_tag",
                        "libraries", "process_hardlinked"} & changes.keys():
                    engine.background(engine.scan, "settings", wait=True)
                elif "trust_confidence" in changes and (waiting := engine.store.auto_tagged_paths()):
                    # Files tagged from a guess wait or not depending on this level, so check them against it
                    engine.background(engine.scan, "settings", paths=waiting, wait=True)
                if {"recycle_days", "recycle_max_gb"} & changes.keys():
                    # Empty what the new days or size limit no longer keeps now, not at the next daily run
                    engine.purge_soon(why="settings changed")
                return self.send(200, {"ok": True, "values": config.public_values()})

            if path == "/api/test":
                return self.send(200, test_connection(data.get("target", ""), data.get("values") or {}))

            if path == "/api/password":
                if self.user() == "(local network)" and not auth.session_user(self.token()):
                    return self.send(403, {"error": "Log in with your password to change it"})
                if not auth.check_password(auth.username(), data.get("current", "")):
                    return self.send(400, {"error": "Current password is wrong"})
                auth.set_password(data.get("username") or auth.username(), data.get("password"))
                logger.info("Web UI password changed")
                token = auth.login(self.ip, data.get("username") or auth.username(), data.get("password"))
                return self.send(200, {"ok": True}, headers={"Set-Cookie": self.session_cookie(token, auth.SESSION_SECONDS)})

            try:
                if path == "/api/scan":
                    engine.background(engine.scan, "manual")
                    return self.send(200, {"ok": True, "message": "Scan started"})
                if path == "/api/apply":
                    paths = data.get("paths") or None
                    library = data.get("library") or None
                    if library and library not in [lib["path"] for lib in config.library_list]:
                        raise ValueError("That library isn't set up in Dubarr")
                    status = data.get("status") if data.get("status") in (NOT_BAZARR, SEEDING) else None
                    only = data.get("only") or None
                    if only not in (None, "files", "tracks"):
                        raise ValueError('only must be "files" or "tracks"')
                    if only and status is None:
                        # Say straight away when the choice has nothing to do, rather than quietly doing nothing
                        n = engine.to_apply(paths, library, only)
                        if not n:
                            raise ValueError("None of these has subtitle files beside it to remove: their subtitles "
                                             "are tracks inside the film. Choose \"Only tracks inside the film\" or \"Everything\" next to Apply"
                                             if only == "files" else
                                             "None of these has tracks to remove, only subtitle files beside it. "
                                             "Choose \"Only subtitle files beside the film\" or \"Everything\" next to Apply")
                        engine.background(engine.apply, "manual", paths, True, library=library, status=status, only=only)
                        return self.send(200, {"ok": True, "message": f"Changing {n} file(s)"})
                    engine.background(engine.apply, "manual", paths, True, library=library, status=status, only=only)
                    return self.send(200, {"ok": True, "message": "Changing files"})
                if path == "/api/add-subtitles":
                    file = data.get("path", "")
                    if not engine.library_for(file):
                        raise ValueError("This file isn't in a library set up in Dubarr")
                    chosen = data.get("files") or None
                    if chosen is not None and (not isinstance(chosen, list) or not all(isinstance(p, str) for p in chosen)):
                        raise ValueError("files must be a list")
                    busy = engine.busy()
                    engine.background(engine.add_subtitle_files, file, chosen, wait=True)
                    return self.send(200, {"ok": True, "message": "Putting the subtitle files in once the current job "
                                           "is done" if busy else "Putting the subtitle files in"})
                if path == "/api/replace":
                    paths = data.get("paths") or None
                    if paths is not None and (not isinstance(paths, list) or not all(isinstance(p, str) for p in paths)):
                        raise ValueError("paths must be a list")
                    library = data.get("library") or None
                    if library and library not in [lib["path"] for lib in config.library_list]:
                        raise ValueError("That library isn't set up in Dubarr")
                    if not (engine._service("radarr") or engine._service("sonarr")):
                        raise ValueError("Set up Radarr or Sonarr first: they delete the file and search for another copy")
                    engine.background(engine.replace_no_audio, "manual", paths, library)
                    return self.send(200, {"ok": True, "message": "Asking Radarr or Sonarr to replace them. "
                                           "They show under History as they're done"})
                if path == "/api/delete-no-audio":
                    paths = data.get("paths") or None
                    if paths is not None and (not isinstance(paths, list) or not all(isinstance(p, str) for p in paths)):
                        raise ValueError("paths must be a list")
                    library = data.get("library") or None
                    if library and library not in [lib["path"] for lib in config.library_list]:
                        raise ValueError("That library isn't set up in Dubarr")
                    engine.background(engine.delete_no_audio, paths, library)
                    return self.send(200, {"ok": True, "message": "Deleting them into the recycle folder. "
                                           "They can be restored from History"})
                if path == "/api/remove":
                    file, tracks, files = data.get("path", ""), data.get("tracks") or [], data.get("files") or []
                    if not isinstance(tracks, list) or not isinstance(files, list):
                        raise ValueError("tracks and files must be lists")
                    try:
                        tracks = [int(t) for t in tracks]
                    except (TypeError, ValueError):
                        raise ValueError("tracks must be track numbers")
                    files = [str(f) for f in files]
                    engine.plan_by_hand(file, tracks, files)  # says straight away if the choice can't be made
                    engine.background(engine.remove_by_hand, file, tracks, files)
                    return self.send(200, {"ok": True, "message": "Removing them. It shows under History when it's done"})
                if path == "/api/stop":
                    if data.get("all"):
                        waiting = sum(engine.waiting().values())
                        engine.stop_all()
                        logger.info(f"Stop all pressed: stopping after the current file and cancelling {waiting} "
                                    "waiting job(s)")
                        return self.send(200, {"ok": True, "message": f"Stopping after the current file. "
                                               f"Cancelled {waiting} waiting job(s)"})
                    engine.stop()
                    return self.send(200, {"ok": True, "message": "Stopping after the current file"})
                if path == "/api/recheck":
                    # Waits its turn behind a running job instead of saying Dubarr is busy
                    engine.background(engine.scan, "manual", [data.get("path", "")], wait=True)
                    return self.send(200, {"ok": True})
                if path == "/api/tag":
                    tags = data.get("tags") or {}
                    if not isinstance(tags, dict):
                        raise ValueError("tags must be an object")
                    files = data.get("files") or {}
                    if not isinstance(files, dict):
                        raise ValueError("files must be an object")
                    file = data.get("path", "")
                    # Checked now, so a mistake shows straight away; written in turn, so you can go on to the next film
                    tags = engine.tags_wanted(file, tags) if tags else {}
                    files = engine.files_wanted(file, files)
                    if not tags and not files:
                        return self.send(200, {"ok": True, "message": "Nothing to change"})
                    busy = engine.busy()
                    engine.save_tags(file, tags, files)
                    return self.send(200, {"ok": True, "message": "Saved. Kept safe and written between files of "
                                           "the current job" if busy else "Saved"})
                if path == "/api/accept":
                    try:
                        minimum = int(data.get("minimum", 0))
                    except (TypeError, ValueError):
                        raise ValueError("minimum must be a percentage")
                    if not 50 <= minimum <= 100:
                        raise ValueError("Pick a level from 50% to 100%")
                    library = data.get("library") or None
                    if library and library not in [lib["path"] for lib in config.library_list]:
                        raise ValueError("That library isn't set up in Dubarr")
                    files, best, suggested = engine.acceptable(minimum, library)
                    if not files:
                        if not suggested:
                            message = ("None of these files has a suggestion yet. Dubarr works through them in the "
                                       "background, so check back later")
                        else:
                            message = (f"No suggestion is at least {minimum}% sure, so there's nothing to tag. "
                                       + (f"The surest one left is {best}%. " if best is not None else "")
                                       + "Tag automatically in Settings may already have tagged the ones above its "
                                       "level. Try a lower level here, or tag the rest by hand")
                        return self.send(200, {"ok": True, "message": message})
                    engine.background(engine.accept_guesses, minimum, library, wait=True)
                    return self.send(200, {"ok": True, "message": f"Tagging {files} file(s) with suggestions at least "
                                           f"{minimum}% sure. They show under History as they're done"})
                if path == "/api/redetect":
                    try:
                        below = int(data.get("below", 100))
                    except (TypeError, ValueError):
                        raise ValueError("below must be a percentage")
                    if not 1 <= below <= 101:
                        raise ValueError("Pick a level from 1% to 100%")
                    library = data.get("library") or None
                    if library and library not in [lib["path"] for lib in config.library_list]:
                        raise ValueError("That library isn't set up in Dubarr")
                    status = data.get("status") or None
                    if not (detection.audio_enabled() or detection.subtitles_enabled()):
                        raise ValueError("Language detection is off. Turn it on in Settings > Language detection")
                    todo = engine.redetectable(below, library, status)
                    if not todo:
                        return self.send(200, {"ok": True, "message": f"Every track that can be detected already has a "
                                               f"suggestion at least {min(below, 100)}% sure. Blu-ray picture subtitles "
                                               "can't be read: check those by eye"})
                    tracks = sum(len(i) for _, i in todo)
                    engine.background(engine.redetect, below, library, status, wait=True)
                    return self.send(200, {"ok": True, "message": f"Detecting {tracks} track(s) in {len(todo)} file(s) "
                                           "again. Suggestions update as it goes"})
                if path == "/api/looks-right":
                    engine.background(engine.looks_right, data.get("path", ""), wait=True)
                    return self.send(200, {"ok": True, "message": "Thanks. Dubarr changes it like any other file"})
                if path == "/api/detect":
                    info = engine.known_file(data.get("path", ""))
                    try:
                        index = int(data.get("index", -1))
                    except (TypeError, ValueError):
                        raise ValueError("index must be a track number")
                    try:
                        start = max(0, int(data.get("start", 0)))
                    except (TypeError, ValueError):
                        start = 0
                    return self.send(200, detection.detect(info, index, start=start))
                if path == "/api/detect-file":
                    # A subtitle file beside the film, read by the built-in detector
                    file, video = data.get("file", ""), data.get("path", "")
                    if file not in [f["path"] for f in find_sidecars(video)] or not engine.library_for(video):
                        raise ValueError("That isn't a subtitle file beside a film in your libraries")
                    found = detection.file_language(file)
                    if not found:
                        raise ValueError("Couldn't tell its language from the text")
                    code, confidence = found
                    return self.send(200, {"language": code, "name": name(code), "confidence": round(confidence, 2),
                                           "by": "Dubarr", "sure": confidence >= detection.CONFIDENT})
                if path == "/api/ignore":
                    engine.store.set_ignored(data.get("path", ""), bool(data.get("ignored")))
                    return self.send(200, {"ok": True})
                if path == "/api/empty-recycle":
                    try:
                        days = int(data.get("older_than_days", 0))
                    except (TypeError, ValueError):
                        raise ValueError("older_than_days must be a number of days")
                    if not 0 <= days <= 3650:
                        raise ValueError("older_than_days must be between 0 and 3650")
                    waiting = engine.recycle_summary()
                    if not waiting["count"]:
                        raise ValueError("The recycle folder is already empty")
                    engine.purge_soon(days, "emptied by hand")
                    what = "every original" if not days else f"originals older than {days} day(s)"
                    return self.send(200, {"ok": True, "message": f"Emptying {what} now. The log says how much "
                                           "was freed"})
                if path == "/api/restore":
                    engine.restore(int(data.get("id", 0)))
                    return self.send(200, {"ok": True, "message": "Original restored"})
                if path == "/api/restore-run":
                    run_id = data.get("run_id") or engine.store.last_run_with_restorable()
                    if not run_id:
                        return self.send(400, {"error": "Nothing to restore"})
                    engine.background(engine.restore_run, int(run_id))
                    return self.send(200, {"ok": True, "message": "Restoring the whole batch"})
            except Busy as e:
                return self.send(409, {"error": str(e)})
            except (SwapError, TagError, detection.DetectError, ServiceError) as e:
                return self.send(400, {"error": str(e)})

            self.send(404, {"error": "Not found"})
        except ValueError as e:
            self.send(400, {"error": str(e)})
        except Exception as e:
            logger.error(f"Web UI error on {path} | {e}")
            self.send(500, {"error": str(e)})


# API helpers


def status_report():
    report = status.health()
    report["activity"] = engine.progress()
    report["report_only"] = config.report_only
    report["in_window"] = working_hours()
    report["alerts"] = engine.alerts()
    report["last_scan"] = engine.last_scan or None
    report["next_scan"] = next_working(max(engine.last_scan + config.scan_interval_hours * 3600, time.time())) \
        if engine.last_scan else None
    return report


def dashboard():
    counts = engine.store.counts()
    return {
        "statuses": [{"key": k, "label": label, **counts.get(k, {"files": 0, "saved_bytes": 0})}
                     for k, label in STATUSES.items()],
        "saved": engine.store.total_saved(),
        "saved_today": engine.store.total_saved(since=time.time() - 24 * 3600),
        "libraries": [{"path": lib["path"], "exists": os.path.isdir(lib["path"]),
                       "audio": lib["audio"], "subtitles": lib["subtitles"]} for lib in config.library_list],
        "restorable_run": engine.store.last_run_with_restorable(),
        "recycle": {**engine.recycle_summary(), "days": config.recycle_days, "max_gb": config.recycle_max_gb},
        "report_only": config.report_only,
        "bazarr_clashes": bazarr_clashes(),
    }


def bazarr_clashes():
    """From the last check. A check that's due runs in the background: a busy Bazarr used to hold up the whole
    Dashboard, and every refresh asked again, until the browser had no connections left and every page froze."""
    if time.time() - _clash_cache[0] > 600 and _clash_checking.acquire(blocking=False):
        threading.Thread(target=_check_clashes, daemon=True).start()
    return [{"profile": p, "languages": langs} for p, langs in _clash_cache[1]]


def _check_clashes():
    global _clash_cache
    try:
        try:
            clashes = engine.bazarr_clashes()
        except Exception:
            clashes = _clash_cache[1]
        _clash_cache = (time.time(), clashes)
    finally:
        _clash_checking.release()


def files(query):
    wanted = query.get("status", plans.CHANGE)
    try:
        offset = max(0, int(query.get("offset", 0)))
    except ValueError:
        offset = 0
    search = query.get("search", "")[:200]
    library = query.get("library") or None
    if wanted == "ignored":
        total, rows = engine.store.files(ignored=True, search=search, offset=offset, limit=200, library=library)
    else:
        total, rows = engine.store.files(statuses=[wanted], ignored=False, search=search, offset=offset, limit=200,
                                         library=library)
    out = []
    sources = engine.subtitle_sources() if rows else None
    waiting = engine.waiting_tags() if rows else {}
    for r in rows:
        info = r["info"] or {}
        out.append({
            "path": r["path"], "status": r["status"], "message": r["message"], "saved_bytes": r["saved_bytes"],
            "size": r["size"], "checked_at": r["checked_at"], "ignored": r["ignored"],
            "tracks": [t for t in info.get("tracks", []) if t["type"] in ("audio", "subtitle")],
            "remove": [t["index"] for t in (r["plan"] or {}).get("remove", [])],
            "mark_forced": (r["plan"] or {}).get("mark_forced", []),
            "files": [with_source(f, sources) for f in info.get("external", [])],
            "remove_files": [f["path"] for f in (r["plan"] or {}).get("remove_files", [])],
            "add_files": [f["path"] for f in (r["plan"] or {}).get("add_files", [])],
            "can_add": (r["plan"] or {}).get("can_add", []),
            "not_replaced": engine.not_replaced(r["path"]) if r["status"] == plans.NO_AUDIO else None,
            "saving": engine.saving(r["path"]) or ("Waiting to save the tags" if r["path"] in waiting else None),
            "pending": waiting.get(r["path"]),
            "guesses": {i: {"language": g["language"], "name": name(g["language"]), "by": g["by"],
                            "confidence": round(g["confidence"], 2), "sure": g["confidence"] >= detection.CONFIDENT}
                        for i, g in engine.guesses(r).items()},
        })
    not_replaced = 0
    if wanted == plans.NO_AUDIO:
        not_replaced = sum(1 for p in engine.not_replaced_paths(library)
                           if (row := engine.store.file(p)) and row["status"] == plans.NO_AUDIO and not row["ignored"])
    return {"total": total, "files": out, "not_replaced": not_replaced,
            "detect": {"audio": detection.audio_enabled(), "subtitles": detection.subtitles_enabled(),
                       "trust": config.trust_confidence}}


def with_source(file, sources):
    """A subtitle file beside a film, with where it came from: from_bazarr is True and source names the provider
    (e.g. "opensubtitlescom") when Bazarr downloaded it, False when it didn't, None when Bazarr can't say."""
    if sources is None:
        return {**file, "from_bazarr": None, "source": ""}
    path = posixpath.normpath(file["path"])
    return {**file, "from_bazarr": path in sources, "source": sources.get(path, "")}


def history(query):
    try:
        offset = max(0, int(query.get("offset", 0)))
    except ValueError:
        offset = 0
    total, rows = engine.store.history(limit=200, offset=offset, search=query.get("search", "")[:200])
    return {"total": total, "entries": rows, "runs": engine.store.runs(), "recycle_days": config.recycle_days,
            "recycle_max_gb": config.recycle_max_gb, "recycle": engine.recycle_summary(),
            "saved": engine.store.total_saved()}


def webhook(payload: dict):
    """Radarr or Sonarr "On Import". Checks the new file straight away."""
    event = payload.get("eventType", "")
    kind = "radarr" if "movie" in payload else "sonarr" if "series" in payload else None
    if event == "Test":
        logger.info(f"Webhook test received from {kind.capitalize() if kind else 'an app'}")
        return {"ok": True, "message": "Dubarr received the test"}
    if event != "Download" or not kind:
        return {"ok": True, "message": f"Ignored {event or 'unknown'} event"}
    paths = [to_local(p, getattr(config, f"{kind}_paths")) for p in webhook_paths(payload, kind)]
    if not paths:
        return {"ok": True, "message": "No file in the event"}
    logger.info(f"{kind.capitalize()} imported {', '.join(paths)}")
    engine.background(engine.imported, paths, wait=True)
    return {"ok": True, "message": f"Checking {len(paths)} file(s)"}


def read_logs(kind):
    lines = []
    try:
        with open(config.log_file, errors="replace") as f:
            # Only keep the end of the file, rather than reading all of it into memory
            raw = deque(f, maxlen=max(config.log_lines * 5, 2000))
    except FileNotFoundError:
        raw = []
    for line in raw:
        match = LOG_LINE.match(line.rstrip("\n"))
        entry = match.groupdict() if match else {"time": "", "level": "INFO", "message": line.rstrip("\n")}
        if kind == "issues" and entry["level"] not in ("ERROR", "CRITICAL", "WARNING"):
            continue
        if kind == "actions" and entry["level"] != "ACTION":
            continue
        lines.append(entry)
    return {"lines": lines[-config.log_lines:]}


def zip_logs():
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as z:
        for path in sorted(glob.glob(os.path.join(config.log_dir, "*.log*"))):
            z.write(path, os.path.basename(path))
    return buffer.getvalue()


def test_connection(target, values):
    """Try a connection with the settings on screen, saved or not."""
    try:
        cfg = config.preview(values)
        if target == "whisper":
            return {"ok": True, "message": detection.test_whisper(cfg)}
        if target == "ollama":
            return {"ok": True, "message": detection.test_ollama(cfg)}
        if target == "push":
            if not cfg.push_url:
                return {"ok": False, "message": "Enter the address first"}
            how = push.send(cfg.push_url, "Dubarr", "Test notification: Dubarr can reach you.",
                            timeout=cfg.request_timeout)
            return {"ok": True, "message": f"Sent a test notification ({'ntfy' if how == 'ntfy' else how.capitalize()})"}
        if target not in ("radarr", "sonarr", "bazarr", "jellyfin", "emby", "plex"):
            return {"ok": False, "message": "Unknown service"}
        if not getattr(cfg, f"{target}_api_key"):
            return {"ok": False, "message": f"Enter the {'token' if target == 'plex' else 'API key'} first"}
        if target == "bazarr":
            bazarr = Bazarr(cfg)
            version = bazarr.version()
            kept = {code for lib in cfg.library_list for code in lib["subtitles"]}
            clashes = []
            for profile, codes in bazarr.profiles():
                extra = sorted({normalise(c) for c in codes} - kept - {"und"})
                if extra:
                    clashes.append(f"{profile} ({', '.join(name(c) for c in extra)})")
            message = f"Connected to Bazarr {version}"
            if clashes:
                return {"ok": False, "message": f"{message}, but these language profiles download subtitles Dubarr "
                                                f"removes: {'; '.join(clashes)}. Remove those languages in Bazarr, "
                                                "or add them to Dubarr's subtitle languages"}
            return {"ok": True, "message": f"{message}. Its language profiles match Dubarr's"}
        if target in ("jellyfin", "emby"):
            server = (Jellyfin if target == "jellyfin" else Emby)(cfg)
            return {"ok": True, "message": f"Connected to {server.name} {server.version()}"}
        if target == "plex":
            plex = Plex(cfg)
            version = plex.version()
            libraries = plex.sections()
            missing = [lib["path"] for lib in cfg.library_list if not plex.holds(lib["path"])]
            message = f"Connected to Plex {version} ({len(libraries)} libraries)"
            if missing:
                return {"ok": False, "message": f"{message}, but none of them holds {', '.join(missing)}, so Plex "
                                                "wouldn't be told about changes there. If Plex sees those files under "
                                                "another folder, add a Folder mapping below, e.g. "
                                                "/data/media/movies=/movies"}
            return {"ok": True, "message": message}
        arr = Arr(target, cfg)
        version = arr.version()
        what = "movies" if target == "radarr" else "series"
        return {"ok": True, "message": f"Connected to {arr.name} {version} ({len(arr.items())} {what})"}
    except (ServiceError, detection.DetectError, push.PushError, ValueError) as e:
        return {"ok": False, "message": str(e)}


def serve(e):
    global engine
    engine = e
    server = ThreadingHTTPServer(("", config.web_port), Handler)
    server.daemon_threads = True
    logger.info(f"Starting web UI at {config.web_host}:{config.web_port}")
    if not auth.has_account():
        logger.log("STARTUP", f"First run: open the web UI and use setup code {auth.SETUP_CODE} to create your login")
    server.serve_forever()
