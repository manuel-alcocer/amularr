"""Persistent bookkeeping of downloads handed to aMule by the *arr apps.

aMule forgets finished files from its download list (and loses the
mapping between the fake torrent hash and the ed2k hash), so the bridge
keeps its own record of every download it was asked to manage.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time
from dataclasses import asdict, dataclass, field

log = logging.getLogger(__name__)

BTIH_SUFFIX = "00000000"
# Virtual albums offered by the Torznab feed, kept so a grab can be served
# after a restart. Only the most recently seen ones are kept.
MAX_ALBUMS = 1000


def ed2k_to_btih(ed2k_hash: str) -> str:
    """Fake 40-hex BitTorrent info hash carrying the 32-hex ed2k hash."""
    ed2k_hash = ed2k_hash.lower()
    if len(ed2k_hash) != 32:
        raise ValueError("ed2k hash must be 32 hex chars")
    return ed2k_hash + BTIH_SUFFIX


def btih_to_ed2k(btih: str) -> str:
    btih = btih.lower()
    if len(btih) != 40 or not btih.endswith(BTIH_SUFFIX):
        raise ValueError("not an amularr info hash")
    return btih[:32].upper()


@dataclass
class Download:
    hash: str  # fake btih, lowercase
    ed2k: str  # ed2k hash, uppercase
    name: str
    size: int
    category: str = ""
    added_on: int = field(default_factory=lambda: int(time.time()))
    completed_on: int = 0
    paused: bool = False
    # Virtual album: one entry per track, {"ed2k", "name", "size", "wanted",
    # "done"}; empty for a single file. ``ed2k`` is then "" and ``name`` is
    # the folder the finished tracks are gathered in.
    files: list[dict] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)

    @property
    def is_album(self) -> bool:
        return bool(self.files)

    @property
    def ed2k_link(self) -> str:
        return ed2k_link(self.name, self.size, self.ed2k)


def ed2k_link(name: str, size: int, ed2k: str) -> str:
    from urllib.parse import quote

    return f"ed2k://|file|{quote(name, safe='')}|{size}|{ed2k.upper()}|/"


class State:
    def __init__(self, path: str | None):
        self.path = path
        self._lock = threading.RLock()
        self.downloads: dict[str, Download] = {}
        self.categories: dict[str, str] = {}  # name -> save path ("" = default)
        self.tags: list[str] = []
        self.albums: dict[str, dict] = {}  # btih -> {"name", "files", "seen"}
        self._load()

    # ------------------------------------------------------------------

    def _load(self) -> None:
        if not self.path or not os.path.exists(self.path):
            return
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
        except (OSError, ValueError) as exc:
            log.error("cannot read state file %s: %s", self.path, exc)
            return
        for item in raw.get("downloads", []):
            try:
                dl = Download(**item)
            except TypeError as exc:
                log.warning("skipping malformed download record %r: %s", item, exc)
                continue
            self.downloads[dl.hash] = dl
        self.categories = dict(raw.get("categories", {}))
        self.tags = list(raw.get("tags", []))
        self.albums = dict(raw.get("albums", {}))
        log.info("loaded %d downloads and %d categories from %s", len(self.downloads), len(self.categories), self.path)

    def save(self) -> None:
        if not self.path:
            return
        with self._lock:
            data = {
                "downloads": [asdict(d) for d in self.downloads.values()],
                "categories": self.categories,
                "tags": self.tags,
                "albums": self.albums,
            }
            directory = os.path.dirname(os.path.abspath(self.path))
            os.makedirs(directory, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=".amularr-", suffix=".json", dir=directory)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(data, fh, indent=2, ensure_ascii=False)
                os.replace(tmp, self.path)
            except OSError:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise

    # ------------------------------------------------------------------

    def add(self, download: Download) -> Download:
        with self._lock:
            existing = self.downloads.get(download.hash)
            if existing is not None:
                if download.category:
                    existing.category = download.category
                for tag in download.tags:
                    if tag not in existing.tags:
                        existing.tags.append(tag)
                self.save()
                return existing
            self.downloads[download.hash] = download
            if download.category and download.category not in self.categories:
                self.categories[download.category] = ""
            for tag in download.tags:
                if tag not in self.tags:
                    self.tags.append(tag)
            self.save()
            return download

    def get(self, btih: str) -> Download | None:
        return self.downloads.get(btih.lower())

    def by_ed2k(self, ed2k: str) -> Download | None:
        ed2k = ed2k.upper()
        for dl in self.downloads.values():
            if dl.ed2k == ed2k:
                return dl
        return None

    # ------------------------------------------------------------------
    # Virtual albums

    def remember_albums(self, albums: list) -> None:
        """Record the virtual albums a feed offered (albums.Album)."""
        now = int(time.time())
        with self._lock:
            changed = False
            for album in albums:
                entry = self.albums.get(album.btih)
                if entry is None:
                    self.albums[album.btih] = {
                        "name": album.name,
                        "files": [{"ed2k": f.hash.upper(), "name": f.name, "size": f.size} for f in album.files],
                        "seen": now,
                    }
                    changed = True
                elif now - entry.get("seen", 0) > 3600:
                    entry["seen"] = now
                    changed = True
            if len(self.albums) > MAX_ALBUMS:
                newest = sorted(self.albums.items(), key=lambda kv: -kv[1].get("seen", 0))[:MAX_ALBUMS]
                self.albums = dict(newest)
                changed = True
            if changed:
                self.save()

    def album(self, btih: str) -> dict | None:
        with self._lock:
            return self.albums.get(btih.lower())

    # ------------------------------------------------------------------
    # Tags

    def add_tags(self, tags: list[str]) -> None:
        with self._lock:
            new = [t for t in tags if t and t not in self.tags]
            if new:
                self.tags.extend(new)
                self.save()

    def delete_tags(self, tags: list[str]) -> None:
        with self._lock:
            self.tags = [t for t in self.tags if t not in tags]
            for dl in self.downloads.values():
                dl.tags = [t for t in dl.tags if t not in tags]
            self.save()

    def remove(self, btih: str) -> Download | None:
        with self._lock:
            dl = self.downloads.pop(btih.lower(), None)
            if dl is not None:
                self.save()
            return dl

    def update(self, download: Download) -> None:
        with self._lock:
            self.downloads[download.hash] = download
            self.save()

    def all(self) -> list[Download]:
        with self._lock:
            return list(self.downloads.values())

    def add_category(self, name: str, save_path: str = "") -> None:
        with self._lock:
            self.categories[name] = save_path
            self.save()

    def remove_category(self, name: str) -> None:
        with self._lock:
            self.categories.pop(name, None)
            for dl in self.downloads.values():
                if dl.category == name:
                    dl.category = ""
            self.save()
