import json
import os
import xml.etree.ElementTree as ET

import pytest

from amularr.albums import group_albums, is_album_hash, split_track
from amularr.config import Config
from amularr.ec import codes as C
from amularr.qbittorrent import QBittorrentAPI
from amularr.search import SearchService
from amularr.state import State
from amularr.torznab import TorznabAPI
from amularr.web import Response

from .fakes import FakeEC, make_queued, make_result


def h(n: int) -> str:
    return f"{n:032X}"


TRACKS = [
    make_result(h(1), "Dua Lipa - Future Nostalgia - 01 - Future Nostalgia.flac", 100, sources=9),
    make_result(h(2), "Dua Lipa - Future Nostalgia - 02 - Don't Start Now.flac", 200, sources=4),
    make_result(h(3), "Dua Lipa - Future Nostalgia - 03 - Cool.flac", 300, sources=6),
    # Same track under another hash, fewer sources: dropped.
    make_result(h(4), "Dua Lipa - Future Nostalgia - 03 - Cool (1).flac", 300, sources=1),
    # The MP3 rip is another album.
    make_result(h(5), "Dua Lipa - Future Nostalgia - 01 - Future Nostalgia.mp3", 10, sources=20),
    make_result(h(6), "Dua Lipa - Future Nostalgia - 02 - Don't Start Now.mp3", 20, sources=20),
    # No track number, or another album: not grouped.
    make_result(h(7), "Dua Lipa - Levitating.flac", 50, sources=30),
    make_result(h(8), "Dua Lipa - Club Future Nostalgia - 01 - Intro.flac", 50, sources=3),
]


def test_split_track_prefers_the_number_after_the_album_title():
    assert split_track("Adele - 21 - 05 - Rumour Has It", {"21"}) == ("Adele - 21 - ", 5)
    assert split_track("Artist - Album - 05. Title", set())[1] == 5
    assert split_track("Song 2 Remix", set()) is None  # bare space: not a track number
    assert split_track("05 - Title", set()) is None  # nothing before the number


def test_group_albums_by_prefix_and_extension():
    albums = group_albums(TRACKS, artist="Dua Lipa", album="Future Nostalgia", min_tracks=2)
    by_ext = {a.extension: a for a in albums}
    assert set(by_ext) == {"flac", "mp3"}
    flac = by_ext["flac"]
    assert flac.name == "Dua Lipa - Future Nostalgia [FLAC]"
    assert [f.hash for f in flac.files] == [h(1), h(2), h(3)]
    assert flac.sources == 4 and flac.size == 600
    assert is_album_hash(flac.btih)
    assert group_albums(TRACKS, artist="Dua Lipa", album="Future Nostalgia", min_tracks=4) == []


def test_group_albums_from_a_plain_query_adds_artist_and_year():
    tracks = [make_result(h(i), f"Future Nostalgia (2020) - {i:02d} - Song {i}.flac", 10) for i in range(1, 4)]
    # A plain query must be the whole context outside brackets.
    assert group_albums(tracks, query="Dua Lipa Future Nostalgia") == []
    [album] = group_albums(tracks, query="Future Nostalgia")
    assert album.name == "Future Nostalgia (2020) [FLAC]"
    [album] = group_albums(tracks, artist="Dua Lipa", album="Future Nostalgia")
    assert album.name == "Dua Lipa - Future Nostalgia (2020) [FLAC]"


@pytest.fixture
def env(tmp_path):
    ec = FakeEC()
    cfg = Config(
        ec_password="x",
        state_file=str(tmp_path / "state.json"),
        incoming_dir="/amule/incoming",
        local_incoming_dir=str(tmp_path / "incoming"),
        search_poll_interval=0,
        search_timeout=0.05,
        album_min_tracks=2,
    )
    os.makedirs(cfg.local_incoming_dir)
    state = State(cfg.state_file)
    search = SearchService(ec, cfg)
    torznab = TorznabAPI(search, cfg, state=state)
    api = QBittorrentAPI(ec, state, search, cfg)
    return api, torznab, ec, state, cfg


def call(api, route, method="GET", **params):
    query = params if method == "GET" else {}
    form = params if method == "POST" else {}
    proxy = getattr(api, "_test_proxy", False)
    return api.handle(method, ("/upstream" if proxy else "") + "/api/v2/" + route, query, form, {}, proxy=proxy)


def album_magnet(torznab, ec):
    ec.results = list(TRACKS)
    resp = torznab.handle({"t": "music", "artist": "Dua Lipa", "album": "Future Nostalgia", "cat": "3040"})
    ns = {"torznab": "http://torznab.com/schemas/2015/feed"}
    for item in ET.fromstring(resp.body).iter("item"):
        if item.findtext("title") == "Dua Lipa - Future Nostalgia [FLAC]":
            assert item.findtext("guid").startswith("amularr-album:")
            seeders = [a.get("value") for a in item.findall("torznab:attr", ns) if a.get("name") == "seeders"]
            assert seeders == ["4"]
            return item.findtext("link")
    raise AssertionError("album not in the feed")


def test_album_flow_like_aurral(env):
    api, torznab, ec, state, cfg = env
    magnet = album_magnet(torznab, ec)
    # Aurral: add stopped after metadata, with its tag.
    resp = call(api, "torrents/add", "POST", urls=magnet, category="aurral", tags="aurral-x", stopCondition="MetadataReceived")
    assert resp.body == b"Ok."
    assert ec.added_links == []  # nothing goes to aMule before the files are picked
    [item] = json.loads(call(api, "torrents/info", tag="aurral-x").body)
    assert item["state"] == "pausedDL" and item["tags"] == "aurral-x"
    assert json.loads(call(api, "torrents/tags").body) == ["aurral-x"]
    files = json.loads(call(api, "torrents/files", hash=item["hash"]).body)
    assert [f["name"] for f in files] == [f"Dua Lipa - Future Nostalgia [FLAC]/{t.name}" for t in TRACKS[:3]]
    # Keep only track 2, then start.
    call(api, "torrents/filePrio", "POST", hash=item["hash"], id="0|2", priority="0")
    call(api, "torrents/start", "POST", hashes=item["hash"])
    assert len(ec.added_links) == 1 and h(2) in ec.added_links[0]
    [item] = json.loads(call(api, "torrents/info").body)
    assert item["size"] == 200 and item["total_size"] == 600 and item["progress"] == 0
    # aMule finishes the track: it is gathered in the album folder.
    ec.queue[h(2)] = make_queued(h(2), TRACKS[1].name, 200, done=200, status=C.PS_COMPLETE)
    with open(os.path.join(cfg.local_incoming_dir, TRACKS[1].name), "wb") as fh:
        fh.write(b"x" * 200)
    [item] = json.loads(call(api, "torrents/info").body)
    assert item["state"] == "pausedUP" and item["progress"] == 1
    assert item["content_path"] == "/amule/incoming/Dua Lipa - Future Nostalgia [FLAC]"
    assert os.path.isfile(os.path.join(cfg.local_incoming_dir, "Dua Lipa - Future Nostalgia [FLAC]", TRACKS[1].name))
    # Delete with files: folder and aMule copy go.
    call(api, "torrents/delete", "POST", hashes=item["hash"], deleteFiles="true")
    assert not os.path.exists(os.path.join(cfg.local_incoming_dir, "Dua Lipa - Future Nostalgia [FLAC]"))
    assert not os.path.exists(os.path.join(cfg.local_incoming_dir, TRACKS[1].name))
    assert json.loads(call(api, "torrents/info").body) == []


def test_album_added_running_like_lidarr_and_requeued(env):
    api, torznab, ec, state, cfg = env
    magnet = album_magnet(torznab, ec)
    call(api, "torrents/add", "POST", urls=magnet, category="lidarr")
    assert len(ec.added_links) == 3
    [item] = json.loads(call(api, "torrents/info", category="lidarr").body)
    assert item["state"] in ("stalledDL", "metaDL")
    # aMule dropped a track: listed again on the next poll past the grace.
    ec.queue.pop(h(3))
    dl = state.get(item["hash"])
    dl.added_on -= 3600
    call(api, "torrents/info")
    assert len(ec.added_links) == 4 and h(3) in ec.added_links[-1]


def test_album_unknown_after_restart_is_refused(env):
    api, torznab, ec, state, cfg = env
    magnet = album_magnet(torznab, ec)
    # The album list survives a restart (state file).
    assert State(cfg.state_file).album(magnet.split("btih:")[1][:40]) is not None
    bogus = "magnet:?xt=urn:btih:" + "f" * 32 + "a1b00000&dn=x&xl=1"
    assert call(api, "torrents/add", "POST", urls=bogus).status == 415


def test_tags_on_single_files(env):
    api, torznab, ec, state, cfg = env
    link = TRACKS[6].ed2k_link
    call(api, "torrents/add", "POST", urls=link, tags="a,b")
    [item] = json.loads(call(api, "torrents/info").body)
    assert item["tags"] == "a, b"
    call(api, "torrents/removeTags", "POST", hashes=item["hash"], tags="a")
    call(api, "torrents/addTags", "POST", hashes=item["hash"], tags="c")
    assert json.loads(call(api, "torrents/info", tag="c").body)[0]["tags"] == "b, c"
    call(api, "torrents/deleteTags", "POST", tags="b,c")
    assert json.loads(call(api, "torrents/info", tag="").body)[0]["tags"] == ""
    assert json.loads(call(api, "torrents/tags").body) == ["a"]


class FakeUpstream:
    def __init__(self):
        self.calls = []
        self.torrents = [{"hash": "b" * 40, "name": "real torrent", "tags": "aurral-y"}]

    def request(self, method, route, params=None, body=None, content_type=None):
        self.calls.append((method, route, dict(params or {}), body))
        if route == "torrents/info":
            return Response.json(self.torrents)
        if route == "torrents/categories":
            return Response.json({"aurral": {"name": "aurral", "savePath": "/downloads"}})
        if route == "app/version":
            return Response.text("v5.2.3")
        if route == "torrents/add" and "dupe" in (params or {}).get("urls", ""):
            return Response.text("Conflict", 409)
        return Response.text("Ok." if route == "torrents/add" else "")


@pytest.fixture
def proxied(env):
    api, torznab, ec, state, cfg = env
    api.upstream = FakeUpstream()
    api._test_proxy = True
    return api, torznab, ec, state, api.upstream


def test_plain_api_ignores_the_upstream(env):
    api, torznab, ec, state, cfg = env
    api.upstream = FakeUpstream()
    assert json.loads(call(api, "torrents/info").body) == []
    assert api.upstream.calls == []


def test_proxy_splits_adds_and_merges_lists(proxied):
    api, torznab, ec, state, up = proxied
    real = "magnet:?xt=urn:btih:" + "c" * 40 + "&dn=Real"
    resp = call(api, "torrents/add", "POST", urls=f"{TRACKS[6].ed2k_link}\n{real}", category="aurral", tags="t")
    assert resp.body == b"Ok."
    assert len(ec.added_links) == 1
    [(method, route, params, _)] = [c for c in up.calls if c[1] == "torrents/add"]
    assert params["urls"] == real and params["category"] == "aurral" and params["tags"] == "t"
    names = [t["name"] for t in json.loads(call(api, "torrents/info").body)]
    assert names == [TRACKS[6].name, "real torrent"]
    assert set(json.loads(call(api, "torrents/categories").body)) == {"aurral"}
    assert call(api, "app/version").body == b"v5.2.3"
    assert call(api, "torrents/add", "POST", urls="magnet:?xt=urn:btih:" + "d" * 40 + "&dn=dupe").status == 409


def test_proxy_routes_hashes_to_their_owner(proxied):
    api, torznab, ec, state, up = proxied
    call(api, "torrents/add", "POST", urls=TRACKS[6].ed2k_link)
    mine = state.all()[0].hash
    up.calls.clear()
    call(api, "torrents/delete", "POST", hashes=f"{mine}|{'b' * 40}", deleteFiles="true")
    assert state.all() == []
    [(_, route, params, _)] = up.calls
    assert route == "torrents/delete" and params["hashes"] == "b" * 40
    up.calls.clear()
    call(api, "torrents/files", hash="b" * 40)
    assert up.calls[0][1] == "torrents/files"


def test_proxy_forwards_torrent_files_raw(proxied):
    api, torznab, ec, state, up = proxied
    api.handle("POST", "/upstream/api/v2/torrents/add", {}, {"torrents": "d8:announce..."}, {}, b"RAW", "multipart/form-data; boundary=x", proxy=True)
    [(method, route, params, body)] = up.calls
    assert route == "torrents/add" and body == b"RAW"


def test_real_ed2k_names():
    names = [
        "Extremoduro_Agila_01_Buscando una luna.flac",
        "02 - Extremoduro - Agila - Prometeo.flac",
        "Extremoduro - Agila - 03 - Sucede.flac",
        "[kad emule-qt.org] 04 - Extremoduro - Agila - So payaso.flac",
        "Extremoduro_Agila_14_Sucede - Versión 2004.flac",
        "05 - Extremoduro;Albert Plá - Agila - El día de la bestia.flac",
        "Pink Floyd - Another Brick in the Wall Part 1 - Agila (CD1) - 1979 - 3.flac",
        "Pink Floyd - Another Brick in the Wall Part 2 - Agila (CD1) - 1979 - 5.flac",
        "Pink Floyd - Another Brick in the Wall Part 3 - Agila (CD1) - 1979 - 12.flac",
    ]
    tracks = [make_result(h(i), n, 10) for i, n in enumerate(names, 1)]
    [album] = group_albums(tracks, artist="Extremoduro", album="Agila")
    assert album.name == "Extremoduro - Agila [FLAC]"  # no year from "Versión 2004"
    assert [f.name for f in album.files] == names[:5]
