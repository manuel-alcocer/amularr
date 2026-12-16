"""Virtual albums built from ed2k music results.

ed2k shares music file by file ("Artist - Album - 05 - Title.flac"),
while Lidarr and Aurral grab whole albums. Results that share the part
of the name before the track number, and the same extension, are offered
as one release: a virtual album whose fake info hash amularr remembers,
and which it downloads as one ed2k download per track.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from dataclasses import dataclass

from .ec import SearchResult

# Tail of a virtual album's fake info hash; single files end in 00000000.
ALBUM_SUFFIX = "a1b00000"

# A track number after some text. The separator after it must be a dash,
# a dot or an underscore ("05 - Title", "05. Title", "05_Title"): a bare
# space would also match numbers inside titles ("Song 2 Remix").
_RE_TRACK = re.compile(r"(?:^|(?<=[\s\-_.\[(]))(\d{1,3})(?:\s*-\s*|\.\s*|_|\s+-)(?=\S)")
# A track number leading the name ("01 - Artist - Album - Title").
_RE_LEADING = re.compile(r"^(\d{1,3})(?:\s*[-._]\s*|\s+)(?=\D)")
# Release-group tags in front of a name ("[kad emule-qt.org] ...").
_RE_JUNK = re.compile(r"^\s*(?:\[[^\]]*\]\s*)+")
_RE_YEAR = re.compile(r"(?<![\d])((?:19|20)\d{2})(?![\d])")
_RE_BRACKETS = re.compile(r"[(\[][^)\]]*[)\]]")
_UNSAFE = re.compile(r'[\\/:*?"<>|]+')

@dataclass
class Album:
    btih: str
    name: str  # also the folder the tracks are gathered in
    files: list[SearchResult]  # one per track, in track order

    @property
    def size(self) -> int:
        return sum(f.size for f in self.files)

    @property
    def sources(self) -> int:
        # The album is only as available as its rarest track.
        return min(f.sources for f in self.files)

    @property
    def extension(self) -> str:
        return self.files[0].name.rsplit(".", 1)[-1].lower()


def words(text: str) -> list[str]:
    text = unicodedata.normalize("NFKD", text.casefold())
    text = "".join(c for c in text if not unicodedata.combining(c))
    return re.findall(r"[^\W_]+", text)


def _significant(tokens: list[str]) -> set[str]:
    # Years and stray numbers do not tell albums apart from the query.
    return {t for t in tokens if not t.isdigit()}


def split_track(stem: str, album_words: set[str]) -> tuple[str, int] | None:
    """Return (context, track number) of a file name without extension:
    the context is the name without its track number and title, as in
    "Artist - Album - 05 - Title" or "05 - Artist - Album - Title". None
    when there is no track number. With a known album title, the first
    number whose context holds the whole title wins ("Adele - 21 - 05 -
    Rumour Has It" is track 5, not 21)."""
    stem = _RE_JUNK.sub("", stem).strip()
    candidates = [(stem[: m.start()], int(m.group(1))) for m in _RE_TRACK.finditer(stem)]
    candidates = [(p, n) for p, n in candidates if words(p) and n > 0]
    leading = _RE_LEADING.match(stem)
    if leading and int(leading.group(1)) > 0:
        rest = stem[leading.end() :]
        parts = re.split(r"\s+-\s+", rest)
        if len(parts) < 2:
            parts = rest.split("-")
        if len(parts) >= 2 and words(parts[-1]):
            candidates.append((" - ".join(parts[:-1]), int(leading.group(1))))
    if not candidates:
        return None
    if album_words:
        for context, number in candidates:
            if album_words <= set(words(context)):
                return context, number
    return candidates[0]


def _relevant(prefix_words: list[str], artist: str, album: str, query: str) -> bool:
    prefix = set(prefix_words)
    if album:
        return _significant(words(album)) <= prefix
    wanted = _significant(words(query or artist))
    if not wanted:
        return False
    # Either the prefix holds the whole query, or it is a part of it with
    # at least two words ("Future Nostalgia" for "Dua Lipa Future Nostalgia").
    significant = _significant(prefix_words)
    return wanted <= prefix or (len(significant) >= 2 and significant <= wanted)


def album_hash(files: list[SearchResult]) -> str:
    digest = hashlib.md5("|".join(sorted(f.hash.upper() for f in files)).encode()).hexdigest()
    return digest[:32] + ALBUM_SUFFIX


def is_album_hash(btih: str) -> bool:
    return len(btih) == 40 and btih.lower().endswith(ALBUM_SUFFIX)


def _display_name(prefix: str, artist: str, extension: str, years: set[str]) -> str:
    name = prefix.strip(" -_.([")
    if artist and not _significant(words(artist)) <= set(words(name)):
        name = f"{artist} - {name}"
    if len(years) == 1 and not _RE_YEAR.search(name):
        name = f"{name} ({years.pop()})"
    name = _UNSAFE.sub(" ", f"{name} [{extension.upper()}]").replace("_", " ")
    name = re.sub(r"(?:\s*-\s*)+-\s*|\s*-\s*(?=\s*\()", " - ", name)  # "a- -b", "a - (Edition)"
    name = re.sub(r"(?<=\w)-(?=\w)", " - ", name) if " - " not in name else name
    return " ".join(name.split()).replace(" - (", " (")


def group_albums(
    results: list[SearchResult],
    artist: str = "",
    album: str = "",
    query: str = "",
    min_tracks: int = 3,
) -> list[Album]:
    """Virtual albums among ``results`` (audio files already filtered).

    With a known album (Lidarr and Aurral send artist and album), every
    track whose context is just that artist and album, in any spelling
    ("Extremoduro_Agila", "Extremoduro - Agila (1996)"), joins one album
    per extension; contexts with other words (a remix album, a "CD2") make
    albums of their own. Without one, the literal context is the key."""
    album_words = _significant(words(album))
    known = album_words | _significant(words(artist))
    query_words = _significant(words(query or artist))
    groups: dict[tuple[str, str], dict[int, tuple[SearchResult, str]]] = {}
    for result in results:
        if "." not in result.name:
            continue
        stem, extension = result.name.rsplit(".", 1)
        split = split_track(stem, album_words)
        if split is None:
            continue
        context, number = split
        context_words = words(context)
        if not _relevant(context_words, artist, album, query):
            continue
        # Only words in brackets may come on top of artist and album (or of
        # the query): an edition or a disc ("(The Moonlight Edition)",
        # "(CD2)"). "Another Brick in the Wall Part 1 - The Wall" is no album.
        outside = _significant(words(_RE_BRACKETS.sub(" ", context)))
        if outside - (known if album_words else query_words):
            continue
        if not album_words and outside != query_words:
            continue
        key = " ".join(sorted(_significant(context_words) - (known if album_words else query_words)))
        tracks = groups.setdefault((key, extension.lower()), {})
        current = tracks.get(number)
        # The same track shared under several hashes: keep the best seeded.
        if current is None or result.sources > current[0].sources:
            tracks[number] = (result, context)
    albums: list[Album] = []
    for (key, extension), tracks in groups.items():
        if len(tracks) < max(min_tracks, 1):
            continue
        ordered = [tracks[n] for n in sorted(tracks)]
        files = [r for r, _ in ordered]
        # The year comes from the contexts only: a title may carry one too
        # ("Sucede - Versión 2004").
        years = {y for _, context in ordered for y in _RE_YEAR.findall(context)}
        best = max(ordered, key=lambda pair: pair[0].sources)[1]
        if album_words:
            title = f"{artist} - {album}" if artist else album
        else:
            # The query is just words: the best seeded name spells them.
            title = _RE_YEAR.sub(" ", _RE_BRACKETS.sub(" ", best))
        title += "".join(f" {b}" for b in _RE_BRACKETS.findall(best) if not _RE_YEAR.fullmatch(b.strip("()[]")))
        albums.append(Album(album_hash(files), _display_name(title, artist, extension, years), files))
    return albums
