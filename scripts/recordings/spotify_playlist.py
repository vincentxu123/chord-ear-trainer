#!/usr/bin/env python3
"""Read the tracks of a Spotify playlist you own or collaborate on.

Spotify Development Mode only exposes playlist items to the playlist's owner or
collaborators. Authorization uses Authorization Code with PKCE, so only a
public client ID is needed: put SPOTIFY_CLIENT_ID in the gitignored .env at the
repository root (or set the variable, or pass --client-id), and
register http://127.0.0.1:8888/callback as a redirect URI on the Spotify app.
The token is cached under .recordings/spotify/ and refreshed automatically.

A plain text file of "Artist - Title" lines works as a source without Spotify.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import secrets
import sys
import time
import webbrowser
from dataclasses import asdict, dataclass, field
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import Request, urlopen

from analyze_song import DEFAULT_WORK_ROOT


API = "https://api.spotify.com/v1"
AUTHORIZE_URL = "https://accounts.spotify.com/authorize"
TOKEN_URL = "https://accounts.spotify.com/api/token"
REDIRECT_URI = "http://127.0.0.1:8888/callback"
SCOPES = "playlist-read-private playlist-read-collaborative"
TOKEN_PATH = DEFAULT_WORK_ROOT / "spotify" / "token.json"
ENV_FILE = Path(__file__).resolve().parents[2] / ".env"
PLAYLIST_ID = re.compile(r"^[A-Za-z0-9]{22}$")
ARTIST_TITLE = re.compile(r"\s+[-–—]\s+")


@dataclass
class Track:
    title: str
    artists: list[str]
    duration_sec: float | None = None
    isrc: str | None = None
    spotify_id: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def artist(self) -> str:
        return ", ".join(self.artists)

    def to_json(self) -> dict[str, Any]:
        data = asdict(self)
        data.pop("extra")
        return data


@dataclass
class Playlist:
    name: str
    url: str
    tracks: list[Track]


def parse_playlist_id(value: str) -> str:
    value = value.strip()
    if value.startswith("spotify:playlist:"):
        value = value.rsplit(":", 1)[1]
    elif "://" in value:
        parsed = urlparse(value)
        if parsed.hostname not in {"open.spotify.com", "play.spotify.com"}:
            raise ValueError("Provide an open.spotify.com playlist link")
        parts = [part for part in parsed.path.split("/") if part]
        if "playlist" not in parts or parts.index("playlist") == len(parts) - 1:
            raise ValueError("The Spotify link is not a playlist")
        value = parts[parts.index("playlist") + 1]
    if not PLAYLIST_ID.match(value):
        raise ValueError(f"Not a Spotify playlist ID: {value}")
    return value


def track_from_item(entry: dict[str, Any]) -> Track | None:
    """Convert one playlist item; local files, episodes and gaps are skipped."""
    if not isinstance(entry, dict) or entry.get("is_local"):
        return None
    item = entry.get("item") or entry.get("track")
    if not isinstance(item, dict) or item.get("type", "track") != "track" or item.get("is_local"):
        return None
    title = str(item.get("name") or "").strip()
    artists = [str(artist.get("name")).strip() for artist in item.get("artists") or [] if isinstance(artist, dict) and artist.get("name")]
    if not title or not artists:
        return None
    duration_ms = item.get("duration_ms")
    return Track(
        title=title,
        artists=artists,
        duration_sec=round(duration_ms / 1000, 3) if isinstance(duration_ms, (int, float)) and duration_ms > 0 else None,
        isrc=(item.get("external_ids") or {}).get("isrc"),
        spotify_id=item.get("id"),
    )


def read_tracks_file(path: Path) -> Playlist:
    tracks: list[Track] = []
    for line_number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = ARTIST_TITLE.split(line, maxsplit=1)
        if len(parts) != 2 or not all(part.strip() for part in parts):
            raise ValueError(f"{path}:{line_number}: expected 'Artist - Title'")
        artists = [artist.strip() for artist in re.split(r",|\s+&\s+|\s+x\s+", parts[0]) if artist.strip()]
        tracks.append(Track(title=parts[1].strip(), artists=artists))
    if not tracks:
        raise ValueError(f"{path} lists no tracks")
    return Playlist(name=path.stem, url=path.resolve().as_uri(), tracks=tracks)


# --- Spotify OAuth (Authorization Code with PKCE) -------------------------

def _post_form(url: str, data: dict[str, str]) -> dict[str, Any]:
    request = Request(url, data=urlencode(data).encode("ascii"), headers={"Content-Type": "application/x-www-form-urlencoded"})
    with urlopen(request, timeout=30) as response:
        return json.loads(response.read().decode("utf-8"))


def _save_token(token: dict[str, Any], path: Path) -> dict[str, Any]:
    token = {**token, "expires_at": time.time() + int(token.get("expires_in", 3600)) - 60}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(token, indent=2) + "\n", encoding="utf-8")
    return token


def _authorize(client_id: str) -> dict[str, Any]:
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    state = secrets.token_urlsafe(16)
    received: dict[str, str] = {}

    class Callback(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - http.server API
            query = parse_qs(urlparse(self.path).query)
            received.update({key: values[0] for key, values in query.items()})
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"Spotify access granted. You can close this tab.")

        def log_message(self, *args: Any) -> None:
            pass

    redirect = urlparse(REDIRECT_URI)
    server = HTTPServer((redirect.hostname or "127.0.0.1", redirect.port or 8888), Callback)
    url = AUTHORIZE_URL + "?" + urlencode({
        "client_id": client_id,
        "response_type": "code",
        "redirect_uri": REDIRECT_URI,
        "code_challenge_method": "S256",
        "code_challenge": challenge,
        "scope": SCOPES,
        "state": state,
    })
    print(f"Opening Spotify to authorize playlist access:\n{url}", flush=True)
    webbrowser.open(url)
    server.timeout = 300
    server.handle_request()
    server.server_close()
    if received.get("state") != state or "code" not in received:
        raise RuntimeError(f"Spotify authorization failed: {received.get('error', 'no code returned')}")
    return _post_form(TOKEN_URL, {
        "grant_type": "authorization_code",
        "code": received["code"],
        "redirect_uri": REDIRECT_URI,
        "client_id": client_id,
        "code_verifier": verifier,
    })


def access_token(client_id: str, path: Path = TOKEN_PATH) -> str:
    cached: dict[str, Any] = {}
    if path.is_file():
        cached = json.loads(path.read_text(encoding="utf-8"))
        if cached.get("client_id") == client_id and cached.get("expires_at", 0) > time.time():
            return cached["access_token"]
        if cached.get("client_id") == client_id and cached.get("refresh_token"):
            try:
                refreshed = _post_form(TOKEN_URL, {
                    "grant_type": "refresh_token",
                    "refresh_token": cached["refresh_token"],
                    "client_id": client_id,
                })
                refreshed.setdefault("refresh_token", cached["refresh_token"])
                return _save_token({**refreshed, "client_id": client_id}, path)["access_token"]
            except HTTPError:
                pass
    token = _authorize(client_id)
    return _save_token({**token, "client_id": client_id}, path)["access_token"]


# --- Playlist reading ------------------------------------------------------

def _get_json(url: str, token: str) -> dict[str, Any]:
    request = Request(url, headers={"Authorization": f"Bearer {token}"})
    try:
        with urlopen(request, timeout=30) as response:
            return json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        if exc.code == 403:
            raise RuntimeError(
                "Spotify returned 403. Development Mode apps can read only playlists you own or "
                "collaborate on; copy the songs into a playlist of your own and use that link."
            ) from exc
        raise


def fetch_playlist(playlist_id: str, token: str, get_json: Callable[[str, str], dict[str, Any]] = _get_json) -> Playlist:
    meta = get_json(f"{API}/playlists/{playlist_id}?" + urlencode({"fields": "name,external_urls"}), token)
    tracks: list[Track] = []
    seen: set[str] = set()
    url: str | None = f"{API}/playlists/{playlist_id}/items?" + urlencode({"limit": 50, "additional_types": "track"})
    while url:
        page = get_json(url, token)
        for entry in page.get("items") or []:
            track = track_from_item(entry)
            key = track.spotify_id or f"{track.artist}|{track.title}" if track else None
            if track and key not in seen:
                seen.add(key)
                tracks.append(track)
        url = page.get("next")
    if not tracks:
        raise RuntimeError("The Spotify playlist has no playable tracks")
    return Playlist(
        name=str(meta.get("name") or "Spotify playlist"),
        url=(meta.get("external_urls") or {}).get("spotify") or f"https://open.spotify.com/playlist/{playlist_id}",
        tracks=tracks,
    )


def env_file_value(name: str, path: Path = ENV_FILE) -> str | None:
    """Read NAME=value from the repository's gitignored .env file."""
    if not path.is_file():
        return None
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        key, separator, value = line.strip().partition("=")
        if separator and key.strip().removeprefix("export ").strip() == name:
            return value.strip().strip("'\"") or None
    return None


def load_playlist(source: str, client_id: str | None = None) -> Playlist:
    """Load a Spotify playlist link/URI/ID, or a local "Artist - Title" text file."""
    path = Path(source)
    if path.suffix.lower() == ".txt" and path.is_file():
        return read_tracks_file(path)
    playlist_id = parse_playlist_id(source)
    client_id = client_id or os.environ.get("SPOTIFY_CLIENT_ID") or env_file_value("SPOTIFY_CLIENT_ID")
    if not client_id:
        raise SystemExit("Add SPOTIFY_CLIENT_ID=<client id> to .env (or set the variable) to read Spotify playlists")
    return fetch_playlist(playlist_id, access_token(client_id))


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("source", help="Spotify playlist link, URI or ID, or a .txt file of 'Artist - Title' lines")
    parser.add_argument("--client-id")
    args = parser.parse_args()
    playlist = load_playlist(args.source, args.client_id)
    print(f"{playlist.name}: {len(playlist.tracks)} tracks")
    for index, track in enumerate(playlist.tracks, 1):
        print(f"{index:02d}. {track.artist} - {track.title}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
