import tempfile
import unittest
from pathlib import Path

from spotify_playlist import env_file_value, fetch_playlist, parse_playlist_id, read_tracks_file, track_from_item


PLAYLIST = "37i9dQZF1DXcBWIGoYBM5M"


def spotify_track(name, artists, duration_ms=200000, isrc="USABC1234567", track_id="t1"):
    return {
        "type": "track", "id": track_id, "name": name, "duration_ms": duration_ms,
        "artists": [{"name": artist} for artist in artists], "external_ids": {"isrc": isrc},
    }


class ParsePlaylistIdTests(unittest.TestCase):
    def test_accepts_links_uris_and_ids(self):
        for value in (
            f"https://open.spotify.com/playlist/{PLAYLIST}?si=abc123",
            f"https://open.spotify.com/intl-de/playlist/{PLAYLIST}",
            f"spotify:playlist:{PLAYLIST}",
            PLAYLIST,
        ):
            self.assertEqual(parse_playlist_id(value), PLAYLIST)

    def test_rejects_other_links(self):
        for value in (
            f"https://open.spotify.com/album/{PLAYLIST}",
            f"https://example.com/playlist/{PLAYLIST}",
            "not-a-playlist",
        ):
            with self.assertRaises(ValueError):
                parse_playlist_id(value)


class PlaylistItemTests(unittest.TestCase):
    def test_reads_item_and_deprecated_track_keys(self):
        current = track_from_item({"item": spotify_track("luther", ["Kendrick Lamar", "SZA"])})
        legacy = track_from_item({"track": spotify_track("Yellow", ["Coldplay"])})
        self.assertEqual((current.title, current.artists, current.duration_sec, current.isrc), ("luther", ["Kendrick Lamar", "SZA"], 200.0, "USABC1234567"))
        self.assertEqual(legacy.title, "Yellow")

    def test_skips_local_files_episodes_and_gaps(self):
        self.assertIsNone(track_from_item({"is_local": True, "item": spotify_track("Local", ["Me"])}))
        self.assertIsNone(track_from_item({"item": {**spotify_track("Pod", ["Host"]), "type": "episode"}}))
        self.assertIsNone(track_from_item({"item": None}))

    def test_fetch_follows_pages_and_drops_duplicates(self):
        pages = {
            "meta": {"name": "Mine", "external_urls": {"spotify": f"https://open.spotify.com/playlist/{PLAYLIST}"}},
            "page1": {"items": [{"item": spotify_track("A", ["X"], track_id="a")}, {"item": None}], "next": "page2"},
            "page2": {"items": [{"item": spotify_track("B", ["Y"], track_id="b")}, {"item": spotify_track("A", ["X"], track_id="a")}], "next": None},
        }
        requested = []

        def get_json(url, token):
            requested.append(url)
            if "/items" in url:
                return pages["page1"]
            return pages["page2"] if url == "page2" else pages["meta"]

        playlist = fetch_playlist(PLAYLIST, "token", get_json)
        self.assertEqual(playlist.name, "Mine")
        self.assertEqual([track.title for track in playlist.tracks], ["A", "B"])
        self.assertIn(f"/playlists/{PLAYLIST}/items?", requested[1])


class TracksFileTests(unittest.TestCase):
    def test_reads_artist_title_lines(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "mine.txt"
            path.write_text("# comment\nKendrick Lamar, SZA - luther\n\nFleetwood Mac – Dreams - 2004 Remaster\n", encoding="utf-8")
            playlist = read_tracks_file(path)
        self.assertEqual(playlist.name, "mine")
        self.assertEqual([(track.artists, track.title) for track in playlist.tracks], [
            (["Kendrick Lamar", "SZA"], "luther"),
            (["Fleetwood Mac"], "Dreams - 2004 Remaster"),
        ])

    def test_rejects_lines_without_artist(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bad.txt"
            path.write_text("Just a title\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Artist - Title"):
                read_tracks_file(path)


class EnvFileTests(unittest.TestCase):
    def test_reads_a_value_from_the_env_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".env"
            self.assertIsNone(env_file_value("SPOTIFY_CLIENT_ID", path))
            path.write_text('OTHER=x\n# comment\nexport SPOTIFY_CLIENT_ID="abc123"\n', encoding="utf-8")
            self.assertEqual(env_file_value("SPOTIFY_CLIENT_ID", path), "abc123")
            self.assertIsNone(env_file_value("MISSING", path))


if __name__ == "__main__":
    unittest.main()
