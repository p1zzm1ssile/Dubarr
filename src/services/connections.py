"""Radarr, Sonarr, Bazarr, Jellyfin, Emby and Plex: tell them to look at a file again after Dubarr changes it, and have
Radarr or Sonarr replace a file that can't be fixed."""

import os
import posixpath
import re
import threading
import time

import requests

from utils.languages import UNDEFINED, normalise
from utils.paths import inside, to_local, to_remote

CACHE_SECONDS = 600
RETRY_WAITS = (3, 10)  # seconds before asking Bazarr again
EPISODE = re.compile(r"[Ss](\d+)((?:[ -]?[Ee]\d+)+)")


class ServiceError(Exception):
    pass


def _dropped(e):
    """Whether a connection error is the app hanging up part way (busy, restarting) rather than not being there."""
    text = str(e)
    return any(sign in text for sign in ("RemoteDisconnected", "Connection aborted", "Connection reset",
                                         "ConnectionResetError", "BrokenPipe", "IncompleteRead",
                                         "ChunkedEncodingError", "without response"))


def _error(e, name):
    if isinstance(e, requests.exceptions.ConnectTimeout):
        return ServiceError(f"{name} didn't answer in time (it took too long to accept the connection)")
    if isinstance(e, requests.exceptions.ChunkedEncodingError) or (
            isinstance(e, requests.exceptions.ConnectionError) and _dropped(e)):
        return ServiceError(f"{name} hung up before it finished answering. It may have been busy or restarting")
    if isinstance(e, requests.exceptions.ConnectionError):
        text = str(e)
        why = next((reason for sign, reason in (("refused", "connection refused"),
                                                ("Name or service not known", "address not found"),
                                                ("No route to host", "no route to host"),
                                                ("unreachable", "network unreachable"),
                                                ("SSL", "secure connection failed")) if sign in text), "")
        return ServiceError(f"Can't reach {name}{f' ({why})' if why else ''}. Check the address")
    if isinstance(e, requests.exceptions.Timeout):
        return ServiceError(f"{name} didn't answer in time")
    if isinstance(e, requests.exceptions.HTTPError) and e.response is not None:
        if e.response.status_code in (401, 403):
            return ServiceError(f"{name} rejected the API key")
        return ServiceError(f"{name} answered with error {e.response.status_code}")
    return ServiceError(f"{name}: {e}")


class Arr:
    """Radarr or Sonarr."""

    def __init__(self, kind, cfg):
        self.kind = kind
        self.name = kind.capitalize()
        self.url = getattr(cfg, f"{kind}_url")
        self.api_key = getattr(cfg, f"{kind}_api_key")
        self.paths = getattr(cfg, f"{kind}_paths")
        self.timeout = cfg.request_timeout
        self._items = None
        self._loaded = 0
        self._tags = {}
        self._lock = threading.Lock()

    def _request(self, method, path, **kwargs):
        try:
            response = requests.request(method, self.url + path, headers={"X-Api-Key": self.api_key},
                                        timeout=self.timeout, **kwargs)
            response.raise_for_status()
            return response.json() if response.content else None
        except (requests.RequestException, ValueError) as e:
            raise _error(e, self.name)

    def version(self):
        return self._request("GET", "/system/status").get("version", "")

    def items(self):
        """Every movie or series, as {id, folder, title, original (language code or None), tags (ids)}.
        Kept for 10 minutes, as libraries can be big."""
        with self._lock:
            if self._items is None or time.time() - self._loaded > CACHE_SECONDS:
                endpoint = "/movie" if self.kind == "radarr" else "/series"
                self._items = [{"id": i["id"], "folder": i.get("path") or "", "title": i.get("title", ""),
                                "original": original_language(i), "tags": list(i.get("tags") or [])}
                               for i in self._request("GET", endpoint)]
                self._loaded = time.time()
            return self._items

    def unmapped_folders(self):
        """Root folders Radarr or Sonarr keeps films in that Dubarr can't see, as (their path, where Dubarr looked).
        Usually a missing Folder mapping, e.g. /data/media/anime there being /anime here."""
        missing = []
        for folder in self._request("GET", "/rootfolder") or []:
            remote = folder.get("path") or ""
            local = to_local(remote, self.paths)
            if remote and not os.path.isdir(local):
                missing.append((remote, local))
        return missing

    def _match(self, local_path):
        remote = to_remote(local_path, self.paths)
        matches = [item for item in self.items() if item["folder"] and inside(remote, item["folder"])]
        return max(matches, key=lambda m: len(m["folder"])) if matches else None

    def find(self, local_path):
        """The movie or series a file belongs to, as (id, title), or None."""
        match = self._match(local_path)
        return (match["id"], match["title"]) if match else None

    def original_language(self, local_path):
        """The original language of the movie or series a file belongs to, as a code, or None."""
        match = self._match(local_path)
        return match["original"] if match else None

    def _tag_id(self, label):
        """The id of a tag, made if Radarr or Sonarr doesn't have it yet."""
        if label not in self._tags:
            for tag in self._request("GET", "/tag") or []:
                self._tags[tag.get("label", "").lower()] = tag["id"]
        if label not in self._tags:
            self._tags[label] = self._request("POST", "/tag", json={"label": label})["id"]
        return self._tags[label]

    def add_tag(self, local_path, label):
        """Tag the movie or series a file belongs to. Returns its title, or None if it isn't theirs
        or already has the tag."""
        match = self._match(local_path)
        if not match:
            return None
        tag = self._tag_id(label)
        if tag in match["tags"]:
            return None
        if self.kind == "radarr":
            self._request("PUT", "/movie/editor", json={"movieIds": [match["id"]], "tags": [tag], "applyTags": "add"})
        else:
            self._request("PUT", "/series/editor", json={"seriesIds": [match["id"]], "tags": [tag], "applyTags": "add"})
        match["tags"].append(tag)
        return match["title"]

    def rescan(self, local_path):
        """Ask Radarr or Sonarr to read the file again. Returns the title, or None if it isn't theirs."""
        found = self.find(local_path)
        if not found:
            return None
        id, title = found
        if self.kind == "radarr":
            self._request("POST", "/command", json={"name": "RescanMovie", "movieId": id})
        else:
            self._request("POST", "/command", json={"name": "RescanSeries", "seriesId": id})
        return title

    def _file(self, local_path, item_id):
        """Radarr's or Sonarr's record of the file itself, or None."""
        remote = posixpath.normpath(to_remote(local_path, self.paths))
        if self.kind == "radarr":
            files = self._request("GET", "/moviefile", params={"movieId": item_id}) or []
        else:
            files = self._request("GET", "/episodefile", params={"seriesId": item_id}) or []
        return next((f for f in files if posixpath.normpath(f.get("path") or "") == remote), None)

    def _blocklist(self, item_id, episode_ids):
        """Mark the download the file came from as failed, so the same release isn't picked again.
        Returns whether its grab was found in the history."""
        if self.kind == "radarr":
            records = self._request("GET", "/history/movie", params={"movieId": item_id}) or []
        else:
            records = self._request("GET", "/history/series", params={"seriesId": item_id}) or []
            records = [r for r in records if r.get("episodeId") in episode_ids]
        imported = [r for r in records if r.get("eventType") == "downloadFolderImported" and r.get("downloadId")]
        if not imported:
            return False
        latest = max(imported, key=lambda r: r.get("date") or "")
        grabs = [r for r in records if r.get("eventType") == "grabbed" and r.get("downloadId") == latest["downloadId"]]
        if not grabs:
            return False
        self._request("POST", f"/history/failed/{grabs[0]['id']}")
        return True

    def missing(self, local_path):
        """When a file in their folder isn't theirs and they have the film or episode as missing (they didn't import
        it, or lost track of it), the search to run once it's gone: (title, command). None otherwise, e.g. when
        they have another copy, so this one is a leftover."""
        found = self.find(local_path)
        if not found or self._file(local_path, found[0]):
            return None
        item_id, title = found
        if self.kind == "radarr":
            if self._request("GET", "/moviefile", params={"movieId": item_id}):
                return None
            return title, {"name": "MoviesSearch", "movieIds": [item_id]}
        numbers = EPISODE.search(posixpath.basename(local_path))
        if not numbers:
            return None
        season = int(numbers.group(1))
        wanted = {int(n) for n in re.findall(r"[Ee](\d+)", numbers.group(0))}
        episodes = [e for e in self._request("GET", "/episode", params={"seriesId": item_id}) or []
                    if e.get("seasonNumber") == season and e.get("episodeNumber") in wanted]
        if not episodes or any(e.get("episodeFileId") for e in episodes):
            return None
        names = ", ".join(f"S{season:02d}E{e['episodeNumber']:02d}" for e in episodes)
        return f"{title} {names}", {"name": "EpisodeSearch", "episodeIds": [e["id"] for e in episodes]}

    def search(self, command):
        self._request("POST", "/command", json=command)

    def why_not(self, local_path):
        """Why replace() can't do a file, when the film or series is theirs but the file isn't. None otherwise."""
        found = self.find(local_path)
        if found and not self._file(local_path, found[0]):
            return f"{self.name} has {found[1]}, but not this file, e.g. a leftover copy or an extra"
        return None

    def replace(self, local_path):
        """Delete a file through Radarr or Sonarr and have them search for another copy, after blocklisting the
        release it came from when that can be found. Returns (title, blocklisted), or None if it isn't theirs."""
        found = self.find(local_path)
        if not found:
            return None
        item_id, title = found
        record = self._file(local_path, item_id)
        if not record:
            return None
        if self.kind == "radarr":
            episode_ids = []
        else:
            episodes = self._request("GET", "/episode", params={"seriesId": item_id}) or []
            episode_ids = [e["id"] for e in episodes if e.get("episodeFileId") == record["id"]]
            names = [f"S{e.get('seasonNumber', 0):02d}E{e.get('episodeNumber', 0):02d}" for e in episodes
                     if e["id"] in episode_ids]
            if names:
                title = f"{title} {', '.join(names)}"
        try:
            blocklisted = self._blocklist(item_id, episode_ids)
        except ServiceError:
            blocklisted = False  # the history is a nice to have: the file still goes
        if self.kind == "radarr":
            self._request("DELETE", f"/moviefile/{record['id']}")
            self._request("POST", "/command", json={"name": "MoviesSearch", "movieIds": [item_id]})
        else:
            self._request("DELETE", f"/episodefile/{record['id']}")
            if episode_ids:
                self._request("POST", "/command", json={"name": "EpisodeSearch", "episodeIds": episode_ids})
        return title, blocklisted


def original_language(item):
    """Radarr and Sonarr (v4) give it as {"id": 8, "name": "Japanese"}, sometimes with a variant like
    "Portuguese (Brazil)". "Unknown", "Original" and "Any" mean they don't know."""
    language = item.get("originalLanguage") or {}
    label = (language.get("name") if isinstance(language, dict) else str(language)) or ""
    code = normalise(label.split("(")[0])
    return None if code == UNDEFINED else code


BAZARR_DELETED = 0  # the action in Bazarr's history for a subtitle it deleted


class Bazarr:
    """Bazarr knows films by their Radarr id and series by their Sonarr id, so Dubarr finds those first:
    through Radarr or Sonarr when they're connected, otherwise from Bazarr's own list."""

    def __init__(self, cfg):
        self.name = "Bazarr"
        self.url = cfg.bazarr_url
        self.api_key = cfg.bazarr_api_key
        self.paths = cfg.bazarr_paths
        self.timeout = cfg.request_timeout
        self._lists = {}
        self._lock = threading.Lock()   # only around the cache itself, never while Bazarr is asked
        self._fetching = {}             # {list: lock}, so one list is fetched once at a time
        self._loading = set()           # lists being refreshed in the background

    def _request(self, method, path, params=None, slow_ok=False, timeout=None, tries=None):
        """Reading is tried three times: Bazarr busy with a scan or a search can drop or stall a request now and
        then while it's otherwise fine, which made Dubarr say it couldn't reach Bazarr while Test said connected."""
        tries = tries or (len(RETRY_WAITS) + 1 if method == "GET" else 1)
        for attempt in range(tries):
            try:
                response = requests.request(method, self.url + "/api" + path, headers={"X-API-KEY": self.api_key},
                                            params=params, data=params if method != "GET" else None,
                                            timeout=timeout or self.timeout)
                response.raise_for_status()
                return response.json() if response.content else None
            except requests.exceptions.ReadTimeout as e:
                if slow_ok:
                    return None  # Bazarr has it, and only answers once it's done
                error = e
            except (requests.exceptions.ConnectionError, requests.exceptions.ChunkedEncodingError) as e:
                if slow_ok and _dropped(e):
                    return None  # Hung up while working on it: it still has it
                error = e
            except requests.exceptions.HTTPError as e:
                # 5xx can be Bazarr's database busy for a moment; 4xx won't change by asking again
                if e.response is None or e.response.status_code < 500:
                    raise _error(e, self.name)
                error = e
            except (requests.RequestException, ValueError) as e:
                raise _error(e, self.name)
            if attempt + 1 < tries:
                time.sleep(RETRY_WAITS[min(attempt, len(RETRY_WAITS) - 1)])
        raise _error(error, self.name)

    @staticmethod
    def _data(answer):
        return answer.get("data", answer) if isinstance(answer, dict) else answer

    def version(self):
        return (self._data(self._request("GET", "/system/status")) or {}).get("bazarr_version", "")

    def profiles(self):
        """[(profile name, [language codes])] from Bazarr's language profiles."""
        result = []
        for profile in self._data(self._request("GET", "/system/languages/profiles")) or []:
            codes = [item.get("language", "") for item in profile.get("items", [])]
            result.append((profile.get("name", "?"), [c for c in codes if c]))
        return result

    def _list(self, kind):
        return self._cached(kind, lambda: self._pages(f"/{kind}"))

    def _cached(self, key, load, block=True):
        """One of Bazarr's lists, kept for CACHE_SECONDS. Fetching a big list can take minutes, and the cache's
        lock is never held meanwhile, so the web UI isn't held up by it. block=False never waits: it gives what's
        kept, however old (None if nothing yet), and fetches a fresh copy in the background. block=True only waits
        when there's no copy at all, or it's more than twice as old as it should be."""
        with self._lock:
            loaded, value = self._lists.get(key, (0, None))
            if value is not None and time.time() - loaded <= CACHE_SECONDS:
                return value
            # A copy a little past its time still does while a fresh one is fetched in the background: fetching a
            # big history took two minutes, and held up a Re-check of one file all that time
            if not block or (value is not None and time.time() - loaded <= 2 * CACHE_SECONDS):
                if key not in self._loading:
                    self._loading.add(key)
                    threading.Thread(target=self._reload, args=(key, load), daemon=True).start()
                return value
            fetching = self._fetching.setdefault(key, threading.Lock())
        with fetching:
            with self._lock:
                loaded, value = self._lists.get(key, (0, None))
                if value is not None and time.time() - loaded <= CACHE_SECONDS:
                    return value  # fetched while this waited
            value = load()
            with self._lock:
                self._lists[key] = (time.time(), value)
            return value

    def _reload(self, key, load):
        try:
            with self._fetching.setdefault(key, threading.Lock()):
                value = load()
            with self._lock:
                self._lists[key] = (time.time(), value)
        except Exception:
            pass  # the next ask tries again, and a blocking one says why
        finally:
            with self._lock:
                self._loading.discard(key)

    def _pages(self, path, size=250):
        """Every entry of one of Bazarr's lists, a page at a time. Asking for a big history in one go can take
        Bazarr longer than any timeout, while each page comes back quickly. Pages get a minute or more each."""
        entries, start = [], 0
        while True:
            try:
                answer = self._request("GET", path, {"start": start, "length": size}, timeout=max(self.timeout, 60),
                                       tries=2)
            except ServiceError as e:
                if size <= 50 or "in time" not in str(e):
                    raise
                size //= 2  # Smaller pages for a slow Bazarr, from where it got to
                continue
            page = self._data(answer) or []
            entries += page
            total = answer.get("total") if isinstance(answer, dict) else None
            start += len(page)
            if len(page) < size or (total is not None and start >= total) or start > 1_000_000:
                return entries

    def subtitle_sources(self, block=True):
        """{subtitle file Bazarr downloaded, as Dubarr's path: the provider it came from, e.g. "opensubtitlescom"},
        from Bazarr's history: downloaded, upgraded, uploaded, synced, translated or extracted. One whose latest
        entry says Bazarr deleted it isn't counted. Empty if Bazarr's history is empty. block=False is for the web
        UI: it never waits for Bazarr, giving the last copy (or None) while a fresh one is fetched."""
        return self._cached("history", self._history_sources, block=block)

    def _history_sources(self):
        latest, providers = {}, {}
        for kind in ("movies", "episodes"):
            # Newest first
            for entry in self._pages(f"/{kind}/history"):
                if entry.get("subtitles_path"):
                    path = posixpath.normpath(to_local(entry["subtitles_path"].replace("\\", "/"), self.paths))
                    latest.setdefault(path, entry.get("action"))
                    # A sync or translation keeps the provider of the download it started from
                    if entry.get("provider") and entry.get("action") != BAZARR_DELETED:
                        providers.setdefault(path, entry["provider"])
        return {path: providers.get(path, "") for path, action in latest.items() if action != BAZARR_DELETED}

    def downloaded_subtitles(self):
        """The subtitle files Bazarr downloaded, as Dubarr's paths. Empty if Bazarr's history is empty."""
        return frozenset(self.subtitle_sources())

    def locate(self, local_path):
        """("movie", Radarr id) or ("series", Sonarr id) for a file, from Bazarr's own lists, or None."""
        remote = to_remote(local_path, self.paths)
        for movie in self._list("movies"):
            if movie.get("path") and (movie["path"] == remote or inside(remote, movie["path"])):
                return "movie", movie.get("radarrId")
        for show in self._list("series"):
            if show.get("path") and inside(remote, show["path"]):
                return "series", show.get("sonarrSeriesId")
        return None

    def action(self, kind, item_id, action):
        """kind is "movie" or "series"; action is "scan-disk" or "search-missing". Bazarr only answers once it has
        finished, which for a series with many episodes can take minutes, so not hearing back in time is fine."""
        if kind == "movie":
            self._request("PATCH", "/movies", {"radarrid": item_id, "action": action}, slow_ok=True)
        else:
            self._request("PATCH", "/series", {"seriesid": item_id, "action": action}, slow_ok=True)


class Jellyfin:
    kind = "jellyfin"
    name = "Jellyfin"

    def __init__(self, cfg):
        self.url = getattr(cfg, f"{self.kind}_url")
        self.api_key = getattr(cfg, f"{self.kind}_api_key")
        self.paths = getattr(cfg, f"{self.kind}_paths")
        self.timeout = cfg.request_timeout
        self._items = None
        self._loaded = 0
        self._user = None
        self._lock = threading.Lock()

    def _headers(self):
        return {"Authorization": f'MediaBrowser Token="{self.api_key}"'}

    def _request(self, method, path, **kwargs):
        try:
            response = requests.request(method, self.url + path, headers=self._headers(), timeout=self.timeout,
                                        **kwargs)
            response.raise_for_status()
            return response.json() if response.content else None
        except (requests.RequestException, ValueError) as e:
            raise _error(e, self.name)

    def version(self):
        return self._request("GET", "/System/Info").get("Version", "")

    def updated(self, local_path):
        """Tell Jellyfin (or Emby) a file changed, so it reads its tracks again."""
        self._request("POST", "/Library/Media/Updated", json={
            "Updates": [{"Path": to_remote(local_path, self.paths), "UpdateType": "Modified"}]})

    def items(self):
        """Every movie and series, with its path and tags. Kept for 10 minutes."""
        with self._lock:
            if self._items is None or time.time() - self._loaded > CACHE_SECONDS:
                answer = self._request("GET", "/Items", params={
                    "userId": self._admin(), "Recursive": "true", "IncludeItemTypes": "Movie,Series", "Fields": "Path,Tags"}) or {}
                self._items = [{"id": i["Id"], "type": i.get("Type"), "path": i.get("Path") or "",
                                "title": i.get("Name", ""), "tags": list(i.get("Tags") or [])}
                               for i in answer.get("Items", [])]
                self._loaded = time.time()
            return self._items

    def _match(self, local_path):
        """The movie (its own file) or series (its folder) a file belongs to."""
        remote = to_remote(local_path, self.paths)
        matches = [i for i in self.items() if i["path"]
                   and (i["path"] == remote if i["type"] == "Movie" else inside(remote, i["path"]))]
        return max(matches, key=lambda i: len(i["path"])) if matches else None

    def _admin(self):
        """Editing an item goes through a user who can edit metadata: the first administrator."""
        if self._user is None:
            users = self._request("GET", "/Users") or []
            admins = [u for u in users if (u.get("Policy") or {}).get("IsAdministrator")]
            if not admins:
                raise ServiceError("Jellyfin has no administrator to edit tags with")
            self._user = admins[0]["Id"]
        return self._user

    def add_tag(self, local_path, label):
        """Tag the movie or series a file belongs to, so it can be filtered by in Jellyfin.
        Returns its title, or None if Jellyfin doesn't know it or it already has the tag."""
        match = self._match(local_path)
        if not match or any(t.lower() == label for t in match["tags"]):
            return None
        # Jellyfin saves the whole item, so send it back as it is with the tag added
        item = self._request("GET", f"/Users/{self._admin()}/Items/{match['id']}")
        item["Tags"] = list(item.get("Tags") or []) + [label]
        self._request("POST", f"/Items/{match['id']}", json=item)
        match["tags"].append(label)
        return match["title"]


class Emby(Jellyfin):
    """Jellyfin started as a copy of Emby, so telling it about a changed file works the same way. Tags aren't
    set in Emby: it keeps them in a different shape."""
    kind = "emby"
    name = "Emby"

    def _headers(self):
        return {"X-Emby-Token": self.api_key}

    def add_tag(self, local_path, label):
        return None


class Plex:
    """Plex only reads a file's tracks again when a scan finds the file changed: "Refresh metadata" doesn't. So
    after a change Dubarr asks Plex to scan just the folder the file is in."""
    kind = "plex"
    name = "Plex"

    def __init__(self, cfg):
        self.url = cfg.plex_url
        self.token = cfg.plex_api_key
        self.paths = cfg.plex_paths
        self.timeout = cfg.request_timeout
        self._sections = None
        self._loaded = 0
        self._lock = threading.Lock()

    def _request(self, method, path, **kwargs):
        headers = {"X-Plex-Token": self.token, "Accept": "application/json"}
        try:
            response = requests.request(method, self.url + path, headers=headers, timeout=self.timeout, **kwargs)
            response.raise_for_status()
            return response.json() if response.content else None
        except (requests.RequestException, ValueError) as e:
            raise ServiceError(str(_error(e, self.name)).replace("API key", "token"))

    def version(self):
        return ((self._request("GET", "/identity") or {}).get("MediaContainer") or {}).get("version", "")

    def sections(self):
        """Every library, as {key, title, folders}. Kept for 10 minutes."""
        with self._lock:
            if self._sections is None or time.time() - self._loaded > CACHE_SECONDS:
                answer = (self._request("GET", "/library/sections") or {}).get("MediaContainer") or {}
                self._sections = [{"key": str(d.get("key")), "title": d.get("title", ""),
                                   "folders": [loc.get("path") or "" for loc in d.get("Location") or []]}
                                  for d in answer.get("Directory") or []]
                self._loaded = time.time()
            return self._sections

    def _section(self, remote):
        matches = [(len(folder), section) for section in self.sections() for folder in section["folders"]
                   if folder and inside(remote, folder)]
        return max(matches, key=lambda m: m[0])[1] if matches else None

    def holds(self, local_folder):
        """Whether a Plex library covers any of this folder of Dubarr's (or the folder sits inside one)."""
        remote = posixpath.normpath(to_remote(local_folder, self.paths))
        return any(folder and (inside(remote, folder) or inside(folder, remote))
                   for section in self.sections() for folder in section["folders"])

    def folder(self, local_path):
        """The folder a file is in, as Plex sees it: what's scanned after a change."""
        return posixpath.dirname(posixpath.normpath(to_remote(local_path, self.paths)))

    def updated(self, local_path):
        """Ask Plex to scan the folder a changed file is in, so it reads its tracks again. Returns the library's
        name, or None if no Plex library holds that folder."""
        remote = posixpath.normpath(to_remote(local_path, self.paths))
        section = self._section(remote)
        if not section:
            return None
        self._request("GET", f"/library/sections/{section['key']}/refresh", params={"path": posixpath.dirname(remote)})
        return section["title"]

    def _entries(self, path, params=None):
        answer = (self._request("GET", path, params=params) or {}).get("MediaContainer") or {}
        return list(answer.get("Directory") or []) + list(answer.get("Metadata") or [])

    def find_item(self, local_path):
        """Plex's id (ratingKey) for a file, found by walking the library's folders the way Plex's "By folder" view
        does, a folder at a time, so a big library isn't read whole. None if Plex doesn't list it (yet)."""
        remote = posixpath.normpath(to_remote(local_path, self.paths))
        section = self._section(remote)
        if not section:
            return None
        root = max((f for f in section["folders"] if f and inside(remote, f)), key=len)
        names = posixpath.relpath(remote, root).split("/")
        entries = self._entries(f"/library/sections/{section['key']}/folder")
        if len(section["folders"]) > 1:
            # A library with several folders lists each of them first
            top = [e for e in entries if e.get("title") in (root, posixpath.basename(root))]
            if not top:
                return None
            entries = self._entries(top[0]["key"])
        for depth, folder_name in enumerate(names):
            if depth == len(names) - 1:
                for e in entries:
                    files = [part.get("file") for media in e.get("Media") or [] for part in media.get("Part") or []]
                    if e.get("ratingKey") and remote in [posixpath.normpath(f) for f in files if f]:
                        return str(e["ratingKey"])
                return None
            folders = [e for e in entries if e.get("title") == folder_name and "folder" in str(e.get("key", ""))]
            if not folders:
                return None
            entries = self._entries(folders[0]["key"])
        return None

    def analyze(self, local_path):
        """Ask Plex to read a file's audio and subtitle tracks again, as its Analyze menu item does. A folder scan
        doesn't always do this for a file changed under the same name. Returns whether Plex was asked."""
        item = self.find_item(local_path)
        if not item:
            return False
        self._request("PUT", f"/library/metadata/{item}/analyze")
        return True


def webhook_paths(payload: dict, kind: str):
    """The files in a Radarr or Sonarr "On Import" webhook, as they see them."""
    paths = []
    if kind == "radarr":
        movie_file = payload.get("movieFile") or {}
        folder = (payload.get("movie") or {}).get("folderPath", "")
        if movie_file.get("path"):
            paths.append(movie_file["path"])
        elif folder and movie_file.get("relativePath"):
            paths.append(folder.rstrip("/") + "/" + movie_file["relativePath"])
    else:
        folder = (payload.get("series") or {}).get("path", "")
        files = payload.get("episodeFiles") or [payload.get("episodeFile") or {}]
        for episode_file in files:
            if episode_file.get("path"):
                paths.append(episode_file["path"])
            elif folder and episode_file.get("relativePath"):
                paths.append(folder.rstrip("/") + "/" + episode_file["relativePath"])
    return list(dict.fromkeys(paths))
