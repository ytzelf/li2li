import logging
import os
import time
import threading

import requests
from flask import Flask, jsonify

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger(__name__)

# ── Configuration ─────────────────────────────────────────────────────────────
LB_USERNAME       = os.environ["LB_USERNAME"]
LB_TOKEN          = os.environ.get("LB_TOKEN", "")
LIDARR_URL        = os.environ["LIDARR_URL"].rstrip("/")
LIDARR_API_KEY    = os.environ["LIDARR_API_KEY"]
REFRESH_INTERVAL  = int(os.environ.get("REFRESH_INTERVAL", "3600"))
REC_COUNT         = int(os.environ.get("REC_COUNT", "100"))

# These are optional: if unset, the first profile / root folder in Lidarr is used.
LIDARR_QUALITY_PROFILE_ID  = os.environ.get("LIDARR_QUALITY_PROFILE_ID")
LIDARR_METADATA_PROFILE_ID = os.environ.get("LIDARR_METADATA_PROFILE_ID")
LIDARR_ROOT_FOLDER         = os.environ.get("LIDARR_ROOT_FOLDER")

MB_USERAGENT = "li2li/1.0 (listenbrainz-to-lidarr)"

# ── State ─────────────────────────────────────────────────────────────────────
_status: dict = {}
_status_lock = threading.Lock()

app = Flask(__name__)

# ── Lidarr helpers ────────────────────────────────────────────────────────────

def _lidarr(method: str, path: str, **kwargs):
    headers = kwargs.pop("headers", {})
    headers["X-Api-Key"] = LIDARR_API_KEY
    resp = requests.request(
        method,
        f"{LIDARR_URL}/api/v1{path}",
        headers=headers,
        timeout=20,
        **kwargs,
    )
    resp.raise_for_status()
    return resp.json()


# Resolved lazily and cached for the lifetime of the process.
_quality_profile_id: int | None = None
_metadata_profile_id: int | None = None
_root_folder: str | None = None


def get_quality_profile_id() -> int:
    global _quality_profile_id
    if _quality_profile_id is not None:
        return _quality_profile_id
    if LIDARR_QUALITY_PROFILE_ID:
        _quality_profile_id = int(LIDARR_QUALITY_PROFILE_ID)
    else:
        profiles = _lidarr("GET", "/qualityprofile")
        _quality_profile_id = profiles[0]["id"]
        log.info("Using quality profile: %s (id=%d)", profiles[0]["name"], _quality_profile_id)
    return _quality_profile_id


def get_metadata_profile_id() -> int:
    global _metadata_profile_id
    if _metadata_profile_id is not None:
        return _metadata_profile_id
    if LIDARR_METADATA_PROFILE_ID:
        _metadata_profile_id = int(LIDARR_METADATA_PROFILE_ID)
    else:
        profiles = _lidarr("GET", "/metadataprofile")
        _metadata_profile_id = profiles[0]["id"]
        log.info("Using metadata profile: %s (id=%d)", profiles[0]["name"], _metadata_profile_id)
    return _metadata_profile_id


def get_root_folder() -> str:
    global _root_folder
    if _root_folder is not None:
        return _root_folder
    if LIDARR_ROOT_FOLDER:
        _root_folder = LIDARR_ROOT_FOLDER
    else:
        folders = _lidarr("GET", "/rootfolder")
        if not folders:
            raise RuntimeError("No root folders configured in Lidarr and LIDARR_ROOT_FOLDER is not set")
        _root_folder = folders[0]["path"]
        log.info("Using root folder: %s", _root_folder)
    return _root_folder


def lidarr_get_all_artists() -> dict[str, dict]:
    """Returns a dict keyed by foreignArtistId (MusicBrainz artist MBID)."""
    return {a["foreignArtistId"]: a for a in _lidarr("GET", "/artist")}


def lidarr_lookup_artist(artist_mbid: str) -> dict | None:
    """Ask Lidarr to resolve an artist MBID against its metadata source."""
    results = _lidarr("GET", "/artist/lookup", params={"term": f"lidarr:{artist_mbid}"})
    return results[0] if results else None


def lidarr_add_artist(resource: dict) -> dict:
    """Add an artist to Lidarr with no albums monitored initially."""
    resource.update({
        "qualityProfileId": get_quality_profile_id(),
        "metadataProfileId": get_metadata_profile_id(),
        "rootFolderPath": get_root_folder(),
        "monitored": True,
        "monitorNewItems": "none",
        "addOptions": {
            "monitor": "none",          # don't auto-monitor any album
            "searchForMissingAlbums": False,
        },
    })
    return _lidarr("POST", "/artist", json=resource)


def lidarr_get_albums(artist_id: int) -> list[dict]:
    return _lidarr("GET", "/album", params={"artistId": artist_id})


def lidarr_set_monitored(album_ids: list[int], monitored: bool) -> None:
    if album_ids:
        _lidarr("PUT", "/album/monitor", json={"albumIds": album_ids, "monitored": monitored})


# ── ListenBrainz ──────────────────────────────────────────────────────────────

def lb_get_recommendations() -> list[dict]:
    headers = {"Authorization": f"Token {LB_TOKEN}"} if LB_TOKEN else {}
    resp = requests.get(
        f"https://api.listenbrainz.org/1/cf/recommendation/user/{LB_USERNAME}/recording",
        params={"count": REC_COUNT},
        headers=headers,
        timeout=15,
    )
    if resp.status_code == 204:
        log.warning("No recommendations available yet for '%s'", LB_USERNAME)
        return []
    resp.raise_for_status()
    return resp.json()["payload"]["mbids"]


# ── MusicBrainz ───────────────────────────────────────────────────────────────

def mb_resolve_recording(recording_mbid: str) -> tuple[list[str], set[str]]:
    """
    Resolve a recording MBID to:
      - artist_mbids    : list of MusicBrainz artist IDs (from artist-credit)
      - rg_mbids        : set of release-group IDs the recording appears on
                          (filtered to primary-type "Album"; falls back to any type)
    """
    resp = requests.get(
        f"https://musicbrainz.org/ws/2/recording/{recording_mbid}",
        params={"inc": "releases+release-groups+artist-credits", "fmt": "json"},
        headers={"User-Agent": MB_USERAGENT},
        timeout=15,
    )
    resp.raise_for_status()
    data = resp.json()

    artist_mbids = [
        ac["artist"]["id"]
        for ac in data.get("artist-credit", [])
        if isinstance(ac, dict) and "artist" in ac
    ]

    # Prefer release groups whose primary type is "Album"
    rg_mbids: set[str] = set()
    all_rg_mbids: set[str] = set()
    for release in data.get("releases", []):
        rg = release.get("release-group", {})
        rg_id = rg.get("id")
        if not rg_id:
            continue
        all_rg_mbids.add(rg_id)
        if rg.get("primary-type") == "Album":
            rg_mbids.add(rg_id)

    return artist_mbids, rg_mbids or all_rg_mbids


# ── Sync logic ────────────────────────────────────────────────────────────────

def sync() -> None:
    log.info("Sync started for '%s'", LB_USERNAME)

    # 1. Fetch recording recommendations from ListenBrainz
    recordings = lb_get_recommendations()
    if not recordings:
        return
    log.info("  %d recording recommendations", len(recordings))

    # 2. Resolve each recording → {artist_mbid → set of release-group MBIDs}
    #    via MusicBrainz (rate-limited to 1 req/s)
    artist_to_rgs: dict[str, set[str]] = {}
    for i, item in enumerate(recordings):
        try:
            artist_mbids, rg_mbids = mb_resolve_recording(item["recording_mbid"])
            for mbid in artist_mbids:
                artist_to_rgs.setdefault(mbid, set()).update(rg_mbids)
        except Exception as exc:
            log.warning("  Cannot resolve recording %s: %s", item["recording_mbid"], exc)
        if i < len(recordings) - 1:
            time.sleep(1)

    log.info("  Resolved to %d unique artists", len(artist_to_rgs))

    # 3. Fetch all artists already in Lidarr (single call, keyed by MBID)
    existing_artists = lidarr_get_all_artists()

    # 4. For each artist: add if missing, then monitor the target albums
    added = total_monitored = 0
    for artist_mbid, target_rg_mbids in artist_to_rgs.items():
        try:
            if artist_mbid in existing_artists:
                artist = existing_artists[artist_mbid]
            else:
                resource = lidarr_lookup_artist(artist_mbid)
                if not resource:
                    log.warning("  Artist %s not found in Lidarr metadata — skipping", artist_mbid)
                    continue
                artist = lidarr_add_artist(resource)
                added += 1
                log.info("  Added artist: %s", artist.get("artistName", artist_mbid))
                # Give Lidarr a moment to index albums after addition
                time.sleep(3)

            albums = lidarr_get_albums(artist["id"])
            target_ids = [
                a["id"] for a in albums
                if a.get("foreignAlbumId") in target_rg_mbids
            ]
            lidarr_set_monitored(target_ids, True)
            total_monitored += len(target_ids)

            if target_ids:
                names = [a.get("title", a["id"]) for a in albums if a["id"] in target_ids]
                log.info(
                    "  %s — monitoring %d album(s): %s",
                    artist.get("artistName", artist_mbid),
                    len(target_ids),
                    ", ".join(names),
                )

        except Exception as exc:
            log.error("  Error syncing artist %s: %s", artist_mbid, exc)

    log.info(
        "Sync complete — %d artist(s) added, %d album(s) set to monitored",
        added, total_monitored,
    )
    with _status_lock:
        _status.update({
            "last_sync_ts": time.time(),
            "artists_added": added,
            "albums_monitored": total_monitored,
        })


def refresh_loop() -> None:
    while True:
        try:
            sync()
        except Exception as exc:
            log.error("Sync failed: %s", exc)
        log.info("Next sync in %ds", REFRESH_INTERVAL)
        time.sleep(REFRESH_INTERVAL)


# ── HTTP (health / status only) ───────────────────────────────────────────────

@app.route("/healthz")
def healthz():
    with _status_lock:
        return jsonify({"status": "ok", **_status})


if __name__ == "__main__":
    threading.Thread(target=refresh_loop, daemon=True).start()
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8080")))
