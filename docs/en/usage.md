# Usage: wiring Prowlarr, Sonarr and Radarr

*[Español](../uso.md) · English*

amularr exposes two facades on one port:

| Path | Speaks | Registered in |
| --- | --- | --- |
| `/api` | Torznab | Prowlarr, as an indexer |
| `/api/v2/...` | qBittorrent Web API v2 | Sonarr and Radarr, as a download client |

Every ed2k result becomes a fake torrent whose info hash embeds the ed2k
hash, so a release "grabbed" from the indexer can be handed back to the
download-client facade, which turns it into an `ed2k://` link for aMule.
Both halves must therefore be registered, and grabs from the amularr indexer
must go to the amularr download client (see *Routing* below).

## 1. Prowlarr: the indexer

*Indexers → Add Indexer → Generic Torznab*:

| Field | Value |
| --- | --- |
| Name | `aMule (amularr)` |
| URL | `http://amularr:8080` (or `http://amularr.<namespace>.svc:8080`) |
| API Path | `/api` |
| API Key | the value of `AMULARR_API_KEY`, or empty |
| Categories | Movies and TV (the caps advertise 2000/2030/2040/2045 and 5000/5030/5040/5045) |
| Sync | *Full Sync* to Sonarr and Radarr |

*Test* runs a search without keywords; amularr answers it with the results
of recent searches or with the `AMULARR_RSS_QUERY` keyword search (`1080p`
by default), so the test never fails on an empty feed.

Searches map like this:

| Prowlarr request | ed2k keyword searches |
| --- | --- |
| `t=tvsearch&q=Dark&season=3&ep=3` | `Dark S03E03`, `Dark 3x03` |
| `t=tvsearch&q=Dark&season=3` | `Dark S03`, `Dark 3x` |
| `t=movie&q=Blade Runner&year=1982` | `Blade Runner 1982`, `Blade Runner` |
| `t=search&q=...` | the query as is |

Sonarr and Radarr send every title they know (original, scene and alternate
titles), so Spanish releases named after the local title are found too.
Results are filtered to video extensions for TV/movie categories, sorted by
number of sources (reported as seeders), and classified into SD/HD/UHD by
their name.

## 2. Sonarr and Radarr: the download client

*Settings → Download Clients → Add → qBittorrent*:

| Field | Value |
| --- | --- |
| Name | `aMule (amularr)` |
| Host / Port | `amularr` / `8080` (no SSL, no URL base) |
| Username / Password | only if `AMULARR_QBT_USERNAME` / `AMULARR_QBT_PASSWORD` are set |
| Category | `tv-sonarr` / `radarr` (any name; see *aMule categories*) |
| Priority | lower than your real torrent client if you have one (see *Routing*) |
| Remove Completed | on: Sonarr/Radarr delete the entry (and the file, if asked) after importing |

The client reports:

- `downloading`, `stalledDL` (no sources), `pausedDL`, `queuedDL` while aMule
  works on the file;
- `pausedUP` with `progress = 1` once the file is complete and sits in
  Incoming, so the *arr app imports it and then removes it;
- `error` when aMule refused or dropped the link.

`content_path` is `AMULARR_INCOMING_DIR/<file name>`; that directory must be
reachable by Sonarr/Radarr at that same path (or through a remote path
mapping for this client).

### aMule categories

The category Sonarr/Radarr send (`tv-sonarr`, `radarr`...) is also created
in aMule the first time it is used, and every download is put in it, so aMule
shows at a glance what belongs to series and what to movies. An existing
category with that title (case ignored) is reused. New categories point at
aMule's Incoming directory, so files end up where Sonarr/Radarr look for
them; if you change a category's path in aMule, fix the paths yourself.

Downloads already queued without a category are moved into theirs on the
next Sonarr/Radarr poll. If aMule cannot create the category the download is
still added, uncategorised, and amularr tries again after 10 minutes.
`torrents/removeCategories` only removes amularr's category, never aMule's.
Turn it off with `AMULARR_AMULE_CATEGORIES=false`.

## 3. Routing: keep amularr grabs away from a real qBittorrent

Sonarr and Radarr choose a download client by *protocol and priority*, not
by indexer. If a real qBittorrent is registered with a better priority,
every magnet from the amularr indexer goes there and stalls in `metaDL`
(those fake hashes end in `00000000`).

The fix is on the **indexer**: in Sonarr/Radarr *Settings → Indexers*, open
`aMule (amularr) (Prowlarr)` and set *Download Client* to `aMule (amularr)`.
Prowlarr keeps that field across syncs. Do not use download-client tags for
this: they match series/movie tags, not indexers.

With the API, that is `downloadClientId` on `/api/v3/indexer/<id>`.

## 4. Preferring aMule over torrents

Sonarr/Radarr decide in this order: quality, custom-format score, protocol,
(Sonarr) episode count, indexer priority, seeders. Indexer priority only
breaks ties: a torrent season pack always beats single episodes from aMule,
and no custom-format condition can tell indexers apart. **Indexer flags**
can, and amularr sends `downloadvolumefactor=0.25` with every result, which
Sonarr/Radarr turn into the `Freeleech75` flag (public trackers send `0`,
i.e. `Freeleech`, so the flag is unique to amularr).

In Sonarr and Radarr, *Settings → Custom Formats → +*:

| Field | Value |
| --- | --- |
| Name | `aMule` |
| Condition | *Indexer Flag* = `Freeleech75` (Radarr: `G Freeleech75`), *Required* |

Then give it a high score in every quality profile (say `500`). An aMule
release of the same quality now beats any torrent, packs included. Note
that if the profile's minimum score is what enforces your language, those
+500 pass it on their own; reject unwanted languages with a negative format
instead of relying on the minimum. Raise
*Minimum Custom Format Score Increment* (`minUpgradeFormatScore`) above that
score too, or Sonarr/Radarr will re-download from aMule what you already got
through torrents.

`AMULARR_DOWNLOAD_VOLUME_FACTOR` and `AMULARR_UPLOAD_VOLUME_FACTOR` change
the values sent (`0.5` → `Halfleech`, upload `2` → `DoubleUpload`) if a
private tracker of yours already uses `Freeleech75`.

### Music (Lidarr)

amularr advertises `music-search` (`artist`, `album`) and the categories
`3000 Audio`, `3010 Audio/MP3` and `3040 Audio/Lossless`, so Prowlarr syncs
it to Lidarr too. A music search runs `<artist> <album>` on ed2k with type
`Audio` and returns audio files only (flac, ape, wav and wv go to Lossless,
the rest to MP3). `.rar`/`.zip` files are dropped because Lidarr does not
unpack them.

In Lidarr's download client the category goes in *Music Category* (for
example `lidarr`), and Lidarr must see aMule's Incoming directory at the
same path as Sonarr and Radarr.

#### Virtual albums

On ed2k music is shared track by track, while Lidarr and Aurral ask for
whole records. So, besides single tracks, amularr offers **virtual albums**:
results sharing the prefix before the track number and the extension
(`Dua Lipa - Future Nostalgia - 05 - Levitating.flac`) are gathered into one
release, `Dua Lipa - Future Nostalgia [FLAC]`, with an info hash of its own
(ending in `a1b00000`). The prefix must hold the searched album title; a
track shared under several hashes keeps the best seeded one, and the album's
seeders are those of its rarest track.

Once grabbed, each track is an aMule download and the "torrent" lists one
file per track (`torrents/files`). Finished tracks are gathered (hard link,
else copy) in `<Incoming>/<album name>/`, the `content_path` the client sees;
the original stays shared in Incoming. Tracks can be picked with
`torrents/filePrio` (priority 0 = skip), and `stopCondition=MetadataReceived`
is honoured: nothing reaches aMule before `start`. A track aMule loses (a
restart) is handed over again.

| Variable | Default | What it does |
|---|---|---|
| `AMULARR_ALBUM_MIN_TRACKS` | `3` | Fewest tracks for a virtual album (`0` turns them off) |

amularr must be able to write to Incoming (`AMULARR_LOCAL_INCOMING_DIR`) to
gather the tracks.

### Aurral and a real qBittorrent behind

Aurral takes a single qBittorrent. With `AMULARR_QBT_UPSTREAM_URL` amularr
also serves the qBittorrent API under `/upstream` (in Aurral, URL
`http://amularr:8080/upstream`), and there it acts as a proxy: ed2k work (`ed2k://` links, amularr magnets) stays with it,
and everything else (other magnets, `.torrent` files, calls on their hashes,
version, preferences) goes to the real qBittorrent. Lists (`torrents/info`,
`sync/maindata`, categories, tags) merge both. The plain URL (without
`/upstream`) stays aMule-only: Sonarr, Radarr and Lidarr, which already have
the real qBittorrent as another client, would see its torrents twice.

| Variable | Default | What it does |
|---|---|---|
| `AMULARR_QBT_UPSTREAM_URL` | | URL of the real qBittorrent (`http://qbittorrent:8080`) |
| `AMULARR_QBT_UPSTREAM_USERNAME` / `AMULARR_QBT_UPSTREAM_PASSWORD` | | Its login, if it asks for one |

Tags (`tags`, `addTags`, `removeTags`, `createTags`, `deleteTags` and the
`tag` filter of `torrents/info`) work on aMule downloads too: Aurral tracks
its downloads with them. Aurral must see Incoming at the same path amularr
reports (`AMULARR_INCOMING_DIR`).

## 5. Wanted-list searches (automatic grabs)

ed2k/Kad has no "recent releases" feed, so the RSS answer alone can never
surface a freshly aired episode, and Sonarr/Radarr only grab automatically
what shows up in their RSS sync. To make automatic grabs work, give amularr
read access to the *arr apps:

```
AMULARR_SONARR_URL=http://sonarr:8989   AMULARR_SONARR_API_KEY=<Settings → General → API Key>
AMULARR_RADARR_URL=http://radarr:7878   AMULARR_RADARR_API_KEY=<Settings → General → API Key>
```

With those set, every RSS request from Sonarr/Radarr makes amularr, in the
background:

1. read *Wanted → Missing* (monitored items aired, released or added within
   `AMULARR_WANTED_DAYS`, default 7);
2. run the same keyword searches the *arr app would (`Show S01E05` and
   `Show 1x05` for every known title; `Movie 2022` for the title, the
   original title and the alternate titles in `AMULARR_WANTED_TITLE_LANGUAGES`);
3. keep the hits in the feed until the item is no longer wanted.

The next RSS sync (every 15 minutes by default in Sonarr/Radarr) then sees
the release and grabs it if it passes the quality profile. A wanted item is
searched again every `AMULARR_WANTED_RESEARCH_INTERVAL` seconds (6 hours),
so a release that appears on the network a day later is still picked up.
Each refresh runs at most `AMULARR_WANTED_MAX_SEARCHES` keyword searches (30),
and each search takes up to `AMULARR_SEARCH_TIMEOUT` seconds, so a large
backlog is worked through over several syncs.

The log shows what happened:

```
wanted tv: Lanterns S01E05 -> 6 results (Lanterns S01E05, Lanterns 1x05, Linternas S01E05, Linternas 1x05)
wanted tv: 1 items wanted, 1 searched now (6 hits), 0 postponed
```

## 6. Watching it work

- `GET /health` → aMule version, ed2k/Kad connection state, `ok`.
- Logs: every Torznab request with its query, categories and result count;
  every EC search with duration and result count; every add/delete sent to
  aMule.
- Sonarr/Radarr *Activity → Queue* shows the aMule downloads with aMule's
  progress and source count.

## Troubleshooting

**Prowlarr test fails / empty feed.** Check `/health`; if aMule is not
connected to ed2k or Kad every search returns nothing. Set `AMULARR_RSS_QUERY`
to something common in your language if the default `1080p` finds nothing.

**Grabs land in the real qBittorrent.** See *Routing*. Delete the fake
entries there (hash suffix `00000000`) after fixing the indexer's download
client.

**Sonarr imports nothing after aMule finishes.** `content_path` is not
reachable from Sonarr: mount Incoming at the same path or add a remote path
mapping. The Sonarr queue shows the exact path it tried.

**The download disappears from the queue after an aMule restart.** aMule
forgets completed files on restart. amularr keeps its own state file and
checks Incoming on disk, but that file must survive restarts
(`AMULARR_STATE_FILE` on a volume).

**Sonarr warns "rss sync didn't cover the period".** Items carry the time
they were first seen as `pubDate` since 0.2.0, which stops the warning;
older versions dated every item "now".
