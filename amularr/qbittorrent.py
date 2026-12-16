"""Emulation of the qBittorrent Web API (v2) on top of aMule.

Sonarr and Radarr talk to this as if it were qBittorrent. Magnet links
produced by ``torznab.py`` are converted back into ed2k links and handed
to aMule; the download list is rebuilt from aMule's queue plus the
bridge's own state file.

A virtual album (see ``albums.py``) is one "torrent" whose files are its
tracks: each track is its own ed2k download, and finished tracks are
gathered (hard link, else copy) in ``<incoming>/<album name>/``.

With an upstream qBittorrent configured, the API is also served under
``/upstream/api/v2/``: there whatever is not an ed2k download is
forwarded to the real qBittorrent and the lists of both are merged. The
plain ``/api/v2/`` stays aMule-only, for apps that already have the real
qBittorrent as another client (they would see its torrents twice).
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import shutil
import threading
import time
from dataclasses import dataclass
from urllib.parse import parse_qs, quote, unquote, urlsplit

from .albums import is_album_hash
from .config import Config
from .ec import ECClient, ECError, QueuedFile
from .ec import codes as C
from .search import SearchService
from .state import BTIH_SUFFIX, Download, State, btih_to_ed2k, ed2k_link
from .upstream import Upstream, UpstreamError
from .web import Response

log = logging.getLogger(__name__)

API_VERSION = "2.9.3"
APP_VERSION = "v4.6.7"
ETA_INFINITE = 8640000
# Seconds to wait before trying again to create an aMule category that
# could not be created or found.
CATEGORY_RETRY_INTERVAL = 600

STATE_DOWNLOADING = "downloading"
STATE_STALLED = "stalledDL"
STATE_PAUSED_DL = "pausedDL"
STATE_QUEUED_DL = "queuedDL"
STATE_CHECKING_DL = "checkingDL"
STATE_COMPLETED = "pausedUP"
STATE_ERROR = "error"
STATE_MISSING = "missingFiles"
STATE_METADATA = "metaDL"
# Seconds a download may show nothing in aMule's queue before it counts
# as missing (aMule takes a moment to list a new link).
MISSING_GRACE = 120

# Routes answered by the upstream qBittorrent alone.
UPSTREAM_ONLY = {"app/version", "app/buildInfo", "app/preferences", "app/setPreferences", "app/defaultSavePath", "transfer/info"}
# Routes applied to both sides.
BOTH_SIDES = {
    "torrents/createCategory",
    "torrents/editCategory",
    "torrents/removeCategories",
    "torrents/createTags",
    "torrents/deleteTags",
}


@dataclass
class Magnet:
    btih: str
    name: str
    size: int


def parse_magnet(link: str) -> Magnet:
    if not link.lower().startswith("magnet:?"):
        raise ValueError("not a magnet link")
    params = parse_qs(urlsplit(link).query, keep_blank_values=True)
    xt = next((v for v in params.get("xt", []) if v.lower().startswith("urn:btih:")), None)
    if xt is None:
        raise ValueError("magnet link without btih")
    btih = xt[len("urn:btih:") :].lower()
    name = unquote(params.get("dn", [""])[0])
    try:
        size = int(params.get("xl", ["0"])[0])
    except ValueError:
        size = 0
    return Magnet(btih, name, size)


class QBittorrentAPI:
    def __init__(self, ec: ECClient, state: State, search: SearchService, config: Config, upstream: Upstream | None = None):
        self.ec = ec
        self.state = state
        self.search = search
        self.config = config
        self.upstream = upstream
        self._sessions: set[str] = set()
        self._category_lock = threading.Lock()
        self._category_failures: dict[str, float] = {}

    # ------------------------------------------------------------------
    # Dispatch
    # ------------------------------------------------------------------

    def handle(
        self,
        method: str,
        path: str,
        query: dict[str, str],
        form: dict[str, str],
        cookies: dict[str, str],
        body: bytes = b"",
        content_type: str = "",
        proxy: bool = False,
    ) -> Response:
        route = path[path.index("/api/v2/") + len("/api/v2/") :].strip("/")
        params = {**query, **form}

        if route == "auth/login":
            return self._login(params)
        if route == "auth/logout":
            return Response.text("")
        if route == "app/webapiVersion":
            return Response.text(API_VERSION)
        if self.config.qbt_auth_enabled and cookies.get("SID") not in self._sessions:
            return Response.text("Forbidden", 403)
        if proxy and self.upstream is not None:
            try:
                return self._proxy(method, route, query, form, params, body, content_type)
            except UpstreamError as exc:
                log.error("upstream qBittorrent: %s", exc)
                if route in UPSTREAM_ONLY:
                    return self._local(method, route, params)
                return Response.text(f"upstream qBittorrent: {exc}", 502)
        return self._local(method, route, params)

    def _local(self, method: str, route: str, params: dict[str, str]) -> Response:
        handler = getattr(self, "_route_" + route.replace("/", "_"), None)
        if handler is None:
            log.debug("unhandled qBittorrent endpoint %s %s", method, route)
            return Response.text("Not Found", 404)
        try:
            return handler(params)
        except ECError as exc:
            log.error("aMule error while serving %s: %s", route, exc)
            return Response.text(f"aMule error: {exc}", 500)

    def _login(self, params: dict[str, str]) -> Response:
        if self.config.qbt_auth_enabled:
            if params.get("username") != self.config.qbt_username or params.get("password") != self.config.qbt_password:
                return Response.text("Fails.", 403)
        sid = secrets.token_urlsafe(24)
        self._sessions.add(sid)
        return Response(200, b"Ok.", "text/plain; charset=utf-8", [("Set-Cookie", f"SID={sid}; Path=/; HttpOnly")])

    # ------------------------------------------------------------------
    # Upstream qBittorrent
    # ------------------------------------------------------------------

    def _is_local_url(self, url: str) -> bool:
        if url.lower().startswith("ed2k://"):
            return True
        try:
            btih = parse_magnet(url).btih
        except ValueError:
            return False
        return btih.endswith(BTIH_SUFFIX) or is_album_hash(btih)

    def _proxy(self, method, route, query, form, params, body, content_type) -> Response:
        up = self.upstream
        assert up is not None
        if route in UPSTREAM_ONLY or not route.startswith(("torrents/", "sync/")):
            return up.request(method, route, params=query, body=body if method == "POST" else None, content_type=content_type)
        if route == "torrents/add":
            return self._proxy_add(method, query, form, params, body, content_type)
        if route == "torrents/info":
            return Response.json(self._local_json(route, params, []) + self._upstream_json("GET", route, params, []))
        if route == "torrents/categories":
            return Response.json({**self._upstream_json("GET", route, params, {}), **self._local_json(route, params, {})})
        if route == "torrents/tags":
            remote = self._upstream_json("GET", route, params, [])
            return Response.json(remote + [t for t in self._local_json(route, params, []) if t not in remote])
        if route == "sync/maindata":
            local = self._local_json(route, params, {})
            remote = self._upstream_json("GET", route, {"rid": "0"}, {})
            local["torrents"] = {**remote.get("torrents", {}), **local.get("torrents", {})}
            local["categories"] = {**remote.get("categories", {}), **local.get("categories", {})}
            local["tags"] = remote.get("tags", []) + [t for t in local.get("tags", []) if t not in remote.get("tags", [])]
            local["server_state"] = remote.get("server_state", local.get("server_state", {}))
            return Response.json(local)
        if route in BOTH_SIDES:
            self._local(method, route, params)
            return up.request(method, route, params=params)
        key = "hashes" if "hashes" in params else "hash" if "hash" in params else None
        if key is None:
            return up.request(method, route, params=params)
        raw = params[key]
        if raw == "all":
            self._local(method, route, params)
            return up.request(method, route, params=params)
        hashes = [h.strip().lower() for h in raw.split("|") if h.strip()]
        mine = [h for h in hashes if self.state.get(h) is not None]
        theirs = [h for h in hashes if h not in mine]
        response = None
        if mine:
            response = self._local(method, route, {**params, key: "|".join(mine)})
        if theirs or response is None:
            response = up.request(method, route, params={**params, key: "|".join(theirs)})
        return response

    def _proxy_add(self, method, query, form, params, body, content_type) -> Response:
        up = self.upstream
        assert up is not None
        if "torrents" in form:
            # A .torrent upload is never an ed2k download.
            return up.request(method, "torrents/add", params=query, body=body, content_type=content_type)
        urls = [u.strip() for u in params.get("urls", "").replace("\r", "").split("\n") if u.strip()]
        local = [u for u in urls if self._is_local_url(u)]
        remote = [u for u in urls if u not in local]
        responses = []
        if local:
            responses.append(self._local(method, "torrents/add", {**params, "urls": "\n".join(local)}))
        if remote or not local:
            responses.append(up.request("POST", "torrents/add", params={**params, "urls": "\n".join(remote)}))
        for response in responses:
            if response.status == 200 and b"Fails" not in response.body:
                return response
        return responses[-1]

    def _local_json(self, route: str, params: dict[str, str], default):
        response = self._local("GET", route, params)
        return json.loads(response.body) if response.status == 200 else default

    def _upstream_json(self, method: str, route: str, params: dict[str, str], default):
        assert self.upstream is not None
        try:
            response = self.upstream.request(method, route, params=params)
        except UpstreamError as exc:
            log.warning("upstream qBittorrent left out of %s: %s", route, exc)
            return default
        if response.status != 200:
            log.warning("upstream qBittorrent answered %s with HTTP %d", route, response.status)
            return default
        try:
            return json.loads(response.body)
        except ValueError:
            return default

    # ------------------------------------------------------------------
    # app/*
    # ------------------------------------------------------------------

    def _route_app_version(self, params) -> Response:
        return Response.text(APP_VERSION)

    def _route_app_buildInfo(self, params) -> Response:
        return Response.json({"qt": "6.4.2", "libtorrent": "2.0.9.0", "boost": "1.81.0", "openssl": "3.0.9", "bitness": 64})

    def _route_app_preferences(self, params) -> Response:
        return Response.json(
            {
                "save_path": self._incoming_dir(),
                "temp_path_enabled": False,
                "max_ratio_enabled": False,
                "max_ratio": -1,
                "max_seeding_time_enabled": False,
                "max_seeding_time": -1,
                "max_inactive_seeding_time_enabled": False,
                "max_inactive_seeding_time": -1,
                "max_ratio_act": 0,
                "queueing_enabled": True,
                "dht": True,
                "pex": False,
                "lsd": False,
                "create_subfolder_enabled": False,
                "torrent_content_layout": "NoSubfolder",
                "start_paused_enabled": False,
                "auto_tmm_enabled": False,
            }
        )

    def _route_app_setPreferences(self, params) -> Response:
        return Response.text("")

    def _route_app_defaultSavePath(self, params) -> Response:
        return Response.text(self._incoming_dir())

    # ------------------------------------------------------------------
    # transfer / sync
    # ------------------------------------------------------------------

    def _route_transfer_info(self, params) -> Response:
        stats = self.ec.stats()
        return Response.json(
            {
                "dl_info_speed": stats["dl_speed"],
                "dl_info_data": 0,
                "up_info_speed": stats["ul_speed"],
                "up_info_data": 0,
                "dl_rate_limit": stats["dl_limit"] * 1024,
                "up_rate_limit": stats["ul_limit"] * 1024,
                "dht_nodes": stats["kad_users"],
                "connection_status": "connected",
            }
        )

    def _route_sync_maindata(self, params) -> Response:
        items = self._items()
        return Response.json(
            {
                "rid": int(time.time()),
                "full_update": True,
                "torrents": {i["hash"]: i for i in items},
                "categories": self._categories(),
                "tags": list(self.state.tags),
                "server_state": {"connection_status": "connected", "dht_nodes": 0},
            }
        )

    # ------------------------------------------------------------------
    # torrents/*
    # ------------------------------------------------------------------

    def _route_torrents_info(self, params) -> Response:
        items = self._items()
        category = params.get("category")
        if category is not None:
            items = [i for i in items if i["category"] == category]
        hashes = self._hashes(params)
        if hashes:
            items = [i for i in items if i["hash"] in hashes]
        tag = params.get("tag")
        if tag is not None:
            # An empty tag selects the untagged torrents, as in qBittorrent.
            items = [i for i in items if (tag in _split_tags(i["tags"]) if tag else not i["tags"])]
        return Response.json(items)

    def _route_torrents_properties(self, params) -> Response:
        item = self._item(params.get("hash", ""))
        if item is None:
            return Response.text("Not Found", 404)
        return Response.json(
            {
                "save_path": item["save_path"],
                "creation_date": item["added_on"],
                "addition_date": item["added_on"],
                "completion_date": item["completion_on"],
                "total_size": item["size"],
                "total_downloaded": item["downloaded"],
                "total_uploaded": 0,
                "dl_speed": item["dlspeed"],
                "up_speed": 0,
                "eta": item["eta"],
                "seeds": item["num_seeds"],
                "seeds_total": item["num_complete"],
                "peers": 0,
                "peers_total": 0,
                "share_ratio": 0,
                "seeding_time": 0,
                "pieces_have": 0,
                "pieces_num": 0,
                "nb_connections": item["num_seeds"],
                "comment": item["magnet_uri"],
            }
        )

    def _route_torrents_files(self, params) -> Response:
        item = self._item(params.get("hash", ""))
        if item is None:
            return Response.text("Not Found", 404)
        dl = self.state.get(item["hash"])
        if dl is not None and dl.is_album:
            queue = self._queue()
            out = []
            for index, track in enumerate(dl.files):
                done = self._track_done_bytes(track, queue)
                out.append(
                    {
                        "index": index,
                        "name": f"{dl.name}/{track['name']}",
                        "size": track["size"],
                        "progress": round(done / track["size"], 4) if track["size"] else 0.0,
                        "priority": 1 if track["wanted"] else 0,
                        "is_seed": bool(track["done"]),
                        "piece_range": [0, 0],
                        "availability": 1 if track["ed2k"] in queue or track["done"] else 0,
                    }
                )
            return Response.json(out)
        return Response.json(
            [
                {
                    "index": 0,
                    "name": item["name"],
                    "size": item["size"],
                    "progress": item["progress"],
                    "priority": 1,
                    "is_seed": item["progress"] >= 1.0,
                    "piece_range": [0, 0],
                    "availability": 1 if item["num_complete"] else 0,
                }
            ]
        )

    def _route_torrents_filePrio(self, params) -> Response:
        dl = self.state.get(params.get("hash", ""))
        if dl is None:
            return Response.text("Not Found", 404)
        if not dl.is_album:
            return Response.text("")  # a single file has nothing to choose
        try:
            ids = {int(i) for i in params.get("id", "").split("|") if i.strip()}
            wanted = int(params.get("priority", "1")) > 0
        except ValueError:
            return Response.text("Bad id or priority", 400)
        if any(i < 0 or i >= len(dl.files) for i in ids):
            return Response.text("Invalid file id", 409)
        queue = self._queue()
        for i in ids:
            track = dl.files[i]
            track["wanted"] = wanted
            qf = queue.get(track["ed2k"])
            if not wanted and qf is not None and not qf.is_complete:
                try:
                    self.ec.delete(track["ed2k"])
                except ECError as exc:
                    log.warning("cannot cancel track %s: %s", track["name"], exc)
        self.state.update(dl)
        if wanted and not dl.paused:
            self._enqueue_tracks(dl)
        return Response.text("")

    # ------------------------------------------------------------------
    # tags
    # ------------------------------------------------------------------

    def _route_torrents_tags(self, params) -> Response:
        return Response.json(list(self.state.tags))

    def _route_torrents_createTags(self, params) -> Response:
        self.state.add_tags(_split_tags(params.get("tags", "")))
        return Response.text("")

    def _route_torrents_deleteTags(self, params) -> Response:
        self.state.delete_tags(_split_tags(params.get("tags", "")))
        return Response.text("")

    def _route_torrents_addTags(self, params) -> Response:
        tags = _split_tags(params.get("tags", ""))
        self.state.add_tags(tags)
        for dl in self._selected(params):
            dl.tags += [t for t in tags if t not in dl.tags]
            self.state.update(dl)
        return Response.text("")

    def _route_torrents_removeTags(self, params) -> Response:
        tags = _split_tags(params.get("tags", ""))
        for dl in self._selected(params):
            dl.tags = [t for t in dl.tags if t not in tags] if tags else []
            self.state.update(dl)
        return Response.text("")

    def _selected(self, params) -> list[Download]:
        """Downloads named by ``hashes`` ("all" or empty = every one)."""
        hashes = self._hashes(params)
        return [dl for dl in self.state.all() if not hashes or dl.hash in hashes]

    def _route_torrents_categories(self, params) -> Response:
        return Response.json(self._categories())

    def _route_torrents_createCategory(self, params) -> Response:
        name = params.get("category", "").strip()
        if not name:
            return Response.text("Category name is empty", 400)
        self.state.add_category(name, params.get("savePath", ""))
        self._amule_category(name)
        return Response.text("")

    def _route_torrents_editCategory(self, params) -> Response:
        return self._route_torrents_createCategory(params)

    def _route_torrents_removeCategories(self, params) -> Response:
        for name in params.get("categories", "").split("\n"):
            if name.strip():
                self.state.remove_category(name.strip())
        return Response.text("")

    def _route_torrents_setCategory(self, params) -> Response:
        category = params.get("category", "")
        if category and category not in self.state.categories:
            return Response.text("Incorrect category name", 409)
        index = self._amule_category(category)
        queue = self._queue()
        for btih in self._hashes(params):
            dl = self.state.get(btih)
            if dl is not None:
                dl.category = category
                self.state.update(dl)
                for ed2k in self._ed2k_hashes(dl):
                    qf = queue.get(ed2k)
                    if qf is not None and not qf.is_complete and qf.category != index:
                        self._set_amule_category(dl, index, ed2k)
        return Response.text("")

    def _route_torrents_add(self, params) -> Response:
        urls = [u.strip() for u in params.get("urls", "").replace("\r", "").split("\n") if u.strip()]
        if not urls:
            return Response.text("Fails.", 415)
        category = params.get("category", "")
        paused = params.get("paused", params.get("stopped", "false")).lower() == "true"
        # Aurral stops a torrent once its metadata is in, picks files, then
        # starts it; an ed2k download has its "metadata" right away.
        paused = paused or params.get("stopCondition", "") == "MetadataReceived"
        tags = _split_tags(params.get("tags", ""))
        added = 0
        for url in urls:
            try:
                self._add_magnet(url, category, paused, tags)
                added += 1
            except (ValueError, ECError) as exc:
                log.error("cannot add %s: %s", url, exc)
        return Response.text("Ok." if added else "Fails.", 200 if added else 415)

    def _add_magnet(self, url: str, category: str, paused: bool, tags: list[str] | None = None) -> None:
        if not url.lower().startswith("ed2k://") and is_album_hash(parse_magnet(url).btih):
            return self._add_album(parse_magnet(url).btih, category, paused, tags or [])
        if url.lower().startswith("ed2k://"):
            dl = self._download_from_ed2k_link(url, category)
        else:
            magnet = parse_magnet(url)
            ed2k = btih_to_ed2k(magnet.btih)
            name, size = magnet.name, magnet.size
            if not name or not size:
                known = self.search.find_known(ed2k)
                if known is None:
                    raise ValueError(f"unknown file {ed2k}: magnet lacks dn/xl and it is not in the search cache")
                name, size = known.name, known.size
            dl = Download(magnet.btih, ed2k, name, size, category)
        if category and category not in self.state.categories:
            self.state.add_category(category)
        index = self._amule_category(category)
        try:
            self.ec.add_link(dl.ed2k_link, index)
        except ECError as exc:
            if "already" not in str(exc).lower():
                raise
            log.info("%s already in aMule queue", dl.name)
            if index:
                self._set_amule_category(dl, index)
        dl.paused = paused
        dl.tags = list(tags or [])
        self.state.add(dl)
        if paused:
            try:
                self.ec.pause(dl.ed2k)
            except ECError as exc:
                log.warning("cannot pause %s: %s", dl.name, exc)
        log.info("added %s (%d bytes, category %r) to aMule", dl.name, dl.size, category)

    def _add_album(self, btih: str, category: str, paused: bool, tags: list[str]) -> None:
        album = self.state.album(btih)
        if album is None:
            raise ValueError(f"unknown virtual album {btih}: not offered by this amularr")
        if self.state.get(btih) is not None:
            raise ValueError(f"{album['name']} is already added")
        files = [{**f, "wanted": True, "done": False} for f in album["files"]]
        dl = Download(btih, "", album["name"], sum(f["size"] for f in files), category, files=files, tags=list(tags), paused=paused)
        if category and category not in self.state.categories:
            self.state.add_category(category)
        self.state.add(dl)
        if not paused:
            self._enqueue_tracks(dl)
        log.info("added album %s (%d tracks, category %r, paused=%s)", dl.name, len(files), category, paused)

    def _enqueue_tracks(self, dl: Download) -> None:
        """Hand the wanted, unfinished tracks of an album to aMule."""
        index = self._amule_category(dl.category)
        queue = self._queue()
        for track in dl.files:
            if not track["wanted"] or track["done"] or track["ed2k"] in queue:
                continue
            try:
                self.ec.add_link(ed2k_link(track["name"], track["size"], track["ed2k"]), index)
            except ECError as exc:
                if "already" not in str(exc).lower():
                    log.error("cannot add track %s: %s", track["name"], exc)

    @staticmethod
    def _download_from_ed2k_link(link: str, category: str) -> Download:
        parts = link.split("|")
        if len(parts) < 5 or parts[1] != "file":
            raise ValueError("malformed ed2k link")
        name, size, ed2k = unquote(parts[2]), int(parts[3]), parts[4].upper()
        from .state import ed2k_to_btih

        return Download(ed2k_to_btih(ed2k), ed2k, name, size, category)

    def _route_torrents_delete(self, params) -> Response:
        delete_files = params.get("deleteFiles", "false").lower() == "true"
        queue = self._queue()
        for btih in self._hashes(params):
            dl = self.state.get(btih)
            if dl is None:
                continue
            for ed2k in self._ed2k_hashes(dl):
                qf = queue.get(ed2k)
                if qf is not None and not qf.is_complete:
                    try:
                        self.ec.delete(ed2k)
                    except ECError as exc:
                        log.warning("cannot cancel %s in aMule: %s", qf.name, exc)
                elif qf is not None and qf.is_complete and self.config.clear_completed_in_amule:
                    try:
                        self.ec.clear_completed([qf.ecid])
                    except ECError as exc:
                        log.debug("cannot clear completed %s: %s", qf.name, exc)
            if delete_files:
                self._delete_local_file(dl)
            self.state.remove(btih)
            log.info("removed %s (deleteFiles=%s)", dl.name, delete_files)
        return Response.text("")

    def _delete_local_file(self, dl: Download) -> None:
        local_dir = self._local_incoming_dir()
        if not local_dir:
            return
        if dl.is_album:
            folder = os.path.join(local_dir, dl.name)
            if os.path.isdir(folder):
                shutil.rmtree(folder, ignore_errors=True)
                log.info("deleted %s", folder)
            for track in dl.files:
                path = os.path.join(local_dir, track["name"])
                if os.path.isfile(path):
                    try:
                        os.remove(path)
                    except OSError as exc:
                        log.warning("cannot delete %s: %s", path, exc)
            return
        path = os.path.join(local_dir, dl.name)
        if os.path.isfile(path):
            try:
                os.remove(path)
                log.info("deleted %s", path)
            except OSError as exc:
                log.warning("cannot delete %s: %s", path, exc)

    def _route_torrents_pause(self, params) -> Response:
        return self._pause_resume(params, True)

    _route_torrents_stop = _route_torrents_pause

    def _route_torrents_resume(self, params) -> Response:
        return self._pause_resume(params, False)

    _route_torrents_start = _route_torrents_resume

    def _pause_resume(self, params, pause: bool) -> Response:
        for btih in self._hashes(params):
            dl = self.state.get(btih)
            if dl is None:
                continue
            queue = self._queue() if dl.is_album else {}
            for ed2k in self._ed2k_hashes(dl):
                if dl.is_album and ed2k not in queue:
                    continue
                try:
                    if pause:
                        self.ec.pause(ed2k)
                    else:
                        self.ec.resume(ed2k)
                except ECError as exc:
                    log.warning("cannot %s %s: %s", "pause" if pause else "resume", dl.name, exc)
            dl.paused = pause
            self.state.update(dl)
            if dl.is_album and not pause:
                self._enqueue_tracks(dl)
        return Response.text("")

    def _route_torrents_setForceStart(self, params) -> Response:
        if params.get("value", "false").lower() == "true":
            return self._pause_resume(params, False)
        return Response.text("")

    # ------------------------------------------------------------------
    # aMule categories
    # ------------------------------------------------------------------

    def _amule_category(self, name: str) -> int:
        """Index of the aMule category titled ``name``, creating it when it
        does not exist. Returns 0 (no category) when categories are
        disabled or aMule cannot provide one: a category problem must never
        make a download fail."""
        if not name or not self.config.amule_categories:
            return 0
        with self._category_lock:
            failed_at = self._category_failures.get(name)
            if failed_at is not None and time.time() - failed_at < CATEGORY_RETRY_INTERVAL:
                return 0
            try:
                index = self._find_amule_category(name)
                if index is None:
                    try:
                        self.ec.create_category(name, self._amule_incoming_dir(), comment="Created by amularr")
                    except ECError as exc:
                        # The core reports OP_FAILED when it dislikes the path
                        # but still creates the category on its incoming dir.
                        log.warning("aMule complained while creating category %r: %s", name, exc)
                    index = self._find_amule_category(name)
                    if index is None:
                        raise ECError("category not found after creating it")
                    log.info("created aMule category %r (#%d)", name, index)
            except ECError as exc:
                log.warning("cannot get aMule category %r: %s", name, exc)
                self._category_failures[name] = time.time()
                return 0
            self._category_failures.pop(name, None)
            return index

    def _find_amule_category(self, name: str) -> int | None:
        categories = self.ec.categories()
        for index, title in categories.items():
            if title == name:
                return index
        folded = name.casefold()
        for index, title in categories.items():
            if title.casefold() == folded:
                return index
        return None

    def _amule_incoming_dir(self) -> str:
        """Incoming directory as aMule sees it. New categories point here,
        so finished files land where Sonarr/Radarr already look."""
        try:
            return self.ec.directories()[0]
        except ECError:
            return ""

    def _set_amule_category(self, dl: Download, index: int, ed2k: str | None = None) -> None:
        try:
            self.ec.set_category(ed2k or dl.ed2k, index)
            log.info("moved %s to aMule category #%d", dl.name, index)
        except ECError as exc:
            log.warning("cannot set aMule category of %s: %s", dl.name, exc)

    # Accepted but meaningless for ed2k.
    def _noop(self, params) -> Response:
        return Response.text("")

    _route_torrents_topPrio = _noop
    _route_torrents_bottomPrio = _noop
    _route_torrents_increasePrio = _noop
    _route_torrents_decreasePrio = _noop
    _route_torrents_setShareLimits = _noop
    _route_torrents_setLocation = _noop
    _route_torrents_rename = _noop
    _route_torrents_recheck = _noop
    _route_torrents_reannounce = _noop
    _route_torrents_setAutoManagement = _noop
    _route_torrents_toggleSequentialDownload = _noop
    _route_torrents_toggleFirstLastPiecePrio = _noop
    _route_torrents_setSuperSeeding = _noop
    _route_torrents_setDownloadLimit = _noop
    _route_torrents_setUploadLimit = _noop

    # ------------------------------------------------------------------
    # Item construction
    # ------------------------------------------------------------------

    def _incoming_dir(self) -> str:
        path = self.config.incoming_dir
        if not path:
            path = self.ec.directories()[0] or "/"
        return path.rstrip("/") + "/"

    def _local_incoming_dir(self) -> str | None:
        return self.config.local_incoming_dir or self.config.incoming_dir

    def _categories(self) -> dict:
        return {name: {"name": name, "savePath": path} for name, path in self.state.categories.items()}

    @staticmethod
    def _hashes(params) -> set[str]:
        raw = params.get("hashes", params.get("hash", ""))
        if raw == "all":
            return set()
        return {h.strip().lower() for h in raw.split("|") if h.strip()}

    def _queue(self) -> dict[str, QueuedFile]:
        try:
            return {f.hash: f for f in self.ec.download_queue()}
        except ECError as exc:
            log.error("cannot read aMule queue: %s", exc)
            return {}

    def _item(self, btih: str) -> dict | None:
        for item in self._items():
            if item["hash"] == btih.lower():
                return item
        return None

    def _items(self) -> list[dict]:
        queue = self._queue()
        incoming = self._incoming_dir()
        local_dir = self._local_incoming_dir()
        now = int(time.time())
        items = []
        for dl in self.state.all():
            if dl.is_album:
                items.append(self._album_item(dl, queue, incoming, local_dir, now))
                continue
            qf = queue.get(dl.ed2k)
            done = dl.size
            speed = 0
            sources = 0
            sources_xfer = 0
            if qf is not None:
                done = qf.done
                speed = qf.speed
                sources = qf.sources
                sources_xfer = qf.sources_xfer
                state = self._state_from_queue(qf, dl)
                if dl.category and qf.category == 0 and not qf.is_complete:
                    # Added before amularr managed aMule categories, or the
                    # category could not be created back then.
                    index = self._amule_category(dl.category)
                    if index:
                        self._set_amule_category(dl, index)
                if qf.name and qf.name != dl.name:
                    dl.name = qf.name
                    self.state.update(dl)
            elif dl.completed_on:
                state = STATE_COMPLETED
            elif local_dir and os.path.isfile(os.path.join(local_dir, dl.name)):
                state = STATE_COMPLETED
            elif now - dl.added_on < 120:
                state = STATE_METADATA
            else:
                state = STATE_MISSING
                done = 0
            if state == STATE_COMPLETED:
                done = dl.size
                if not dl.completed_on:
                    dl.completed_on = now
                    self.state.update(dl)
            progress = (done / dl.size) if dl.size else 0.0
            remaining = max(dl.size - done, 0)
            if state == STATE_COMPLETED:
                eta = 0
            elif speed > 0:
                eta = min(int(remaining / speed), ETA_INFINITE)
            else:
                eta = ETA_INFINITE
            items.append(
                self._torrent(dl, done, speed, sources, sources_xfer, state, eta, incoming, now if speed else dl.completed_on or dl.added_on, now)
            )
        return items

    def _torrent(self, dl, done, speed, sources, sources_xfer, state, eta, incoming, last_activity, now, size=None) -> dict:
        size = dl.size if size is None else size  # an album's size is that of its wanted tracks
        progress = (done / size) if size else 0.0
        remaining = max(size - done, 0)
        return {
            "hash": dl.hash,
            "name": dl.name,
            "size": size,
            "total_size": dl.size,
            "progress": round(progress, 4),
            "dlspeed": speed,
            "upspeed": 0,
            "downloaded": done,
            "uploaded": 0,
            "amount_left": remaining,
            "completed": done,
            "eta": eta,
            "state": state,
            "category": dl.category,
            "tags": ", ".join(dl.tags),
            "save_path": incoming,
            "content_path": incoming + dl.name,
            "download_path": "",
            "added_on": dl.added_on,
            "completion_on": dl.completed_on or -1,
            "last_activity": last_activity,
            "seen_complete": now if sources else 0,
            "num_seeds": sources_xfer,
            "num_complete": sources,
            "num_leechs": 0,
            "num_incomplete": 0,
            "ratio": 0.0,
            "ratio_limit": 0.0,
            "seeding_time": 0,
            "seeding_time_limit": -2,
            "inactive_seeding_time_limit": -2,
            "priority": 0,
            "seq_dl": False,
            "f_l_piece_prio": False,
            "auto_tmm": False,
            "super_seeding": False,
            "force_start": False,
            "tracker": "",
            "trackers_count": 0,
            "magnet_uri": f"magnet:?xt=urn:btih:{dl.hash}&dn={quote(dl.name, safe='')}&xl={dl.size}",
            "availability": 1.0 if sources else 0.0,
            "dl_limit": -1,
            "up_limit": -1,
            "max_ratio": -1,
            "max_seeding_time": -1,
            "max_inactive_seeding_time": -1,
            "time_active": max(now - dl.added_on, 0),
            "infohash_v1": dl.hash,
            "infohash_v2": "",
        }

    # ------------------------------------------------------------------
    # Virtual albums
    # ------------------------------------------------------------------

    @staticmethod
    def _ed2k_hashes(dl: Download) -> list[str]:
        return [t["ed2k"] for t in dl.files] if dl.is_album else [dl.ed2k]

    @staticmethod
    def _track_done_bytes(track: dict, queue: dict[str, QueuedFile]) -> int:
        if track["done"]:
            return track["size"]
        qf = queue.get(track["ed2k"])
        return qf.done if qf is not None else 0

    def _gather_track(self, track: dict, qf: QueuedFile | None, local_dir: str | None, folder: str) -> bool:
        """True once the track sits finished in the album folder, putting it
        there (hard link, else copy) as soon as aMule has completed it. The
        original stays in aMule's incoming dir, shared."""
        if not local_dir:
            return qf is not None and qf.is_complete
        target = os.path.join(local_dir, folder, track["name"])
        if os.path.isfile(target) and os.path.getsize(target) == track["size"]:
            return True
        source = os.path.join(local_dir, track["name"])
        if not os.path.isfile(source) or os.path.getsize(source) != track["size"]:
            return False
        if qf is not None and not qf.is_complete:
            return False
        try:
            os.makedirs(os.path.dirname(target), exist_ok=True)
            try:
                os.link(source, target)
            except OSError:
                shutil.copy2(source, target)
        except OSError as exc:
            log.warning("cannot gather %s into %s: %s", track["name"], folder, exc)
            return False
        log.info("track %s finished (%s)", track["name"], folder)
        return True

    def _album_item(self, dl: Download, queue: dict[str, QueuedFile], incoming: str, local_dir: str | None, now: int) -> dict:
        wanted = [t for t in dl.files if t["wanted"]]
        done = speed = xfer = 0
        sources: int | None = None
        listed = changed = error = False
        missing = []
        for track in wanted:
            qf = queue.get(track["ed2k"])
            listed = listed or qf is not None
            if not track["done"] and self._gather_track(track, qf, local_dir, dl.name):
                track["done"] = changed = True
            if track["done"]:
                done += track["size"]
                continue
            if qf is None:
                missing.append(track)
                sources = 0
                continue
            done += qf.done
            speed += qf.speed
            xfer += qf.sources_xfer
            sources = qf.sources if sources is None else min(sources, qf.sources)
            error = error or qf.status in (C.PS_ERROR, C.PS_INSUFFICIENT)
        size = sum(t["size"] for t in wanted)
        if wanted and all(t["done"] for t in wanted):
            state = STATE_COMPLETED
            if not dl.completed_on:
                dl.completed_on = now
                changed = True
        elif dl.paused:
            state = STATE_PAUSED_DL
        elif error:
            state = STATE_ERROR
        elif not listed and now - dl.added_on < MISSING_GRACE:
            state = STATE_METADATA
        else:
            if missing:
                # aMule lost or never took these tracks (a restart, a full
                # queue): hand them over again.
                self._enqueue_tracks(dl)
            state = STATE_DOWNLOADING if speed > 0 or xfer > 0 else STATE_STALLED
        if changed:
            self.state.update(dl)
        if state == STATE_COMPLETED:
            eta = 0
        elif speed > 0:
            eta = min(int(max(size - done, 0) / speed), ETA_INFINITE)
        else:
            eta = ETA_INFINITE
        # ed2k waits for queue slots for hours: a track with sources counts
        # as activity, or clients that drop torrents idle for an hour
        # (Aurral) would give up on every album.
        active = speed > 0 or bool(sources)
        last_activity = now if active and state != STATE_COMPLETED else dl.completed_on or dl.added_on
        return self._torrent(dl, done, speed, sources or 0, xfer, state, eta, incoming, last_activity, now, size=size)

    @staticmethod
    def _state_from_queue(qf: QueuedFile, dl: Download) -> str:
        status = qf.status
        if status == C.PS_COMPLETE:
            return STATE_COMPLETED
        if status == C.PS_PAUSED or qf.stopped or dl.paused:
            return STATE_PAUSED_DL
        if status in (C.PS_ERROR, C.PS_INSUFFICIENT):
            return STATE_ERROR
        if status in (C.PS_COMPLETING, C.PS_HASHING, C.PS_WAITING_FOR_HASH, C.PS_ALLOCATING):
            return STATE_CHECKING_DL
        if qf.sources_xfer > 0 or qf.speed > 0:
            return STATE_DOWNLOADING
        return STATE_STALLED


def _split_tags(raw: str) -> list[str]:
    return [t.strip() for t in raw.split(",") if t.strip()]
