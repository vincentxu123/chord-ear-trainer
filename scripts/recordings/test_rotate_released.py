import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from download_youtube import YOUTUBE_ACCESS_BLOCKED_EXIT_CODE
from match_youtube import Candidate, Match
from rotate_released import enough_sources_processed, find_resumable_report, main, publish, should_process_song, spotify_videos
from spotify_playlist import Playlist, Track
from verify_rotation_pack import verify_pack


class RotationTests(unittest.TestCase):
    def test_partial_source_failure_does_not_replace_rotation(self):
        report = {"songs": {str(index): {"status": "completed" if index < 37 else "failed"} for index in range(75)}}
        self.assertFalse(enough_sources_processed(report, 75))
        report["songs"]["37"]["status"] = "completed"
        self.assertTrue(enough_sources_processed(report, 75))

    def test_resume_skips_failed_and_completed_sources(self):
        report = {"songs": {"one": {"status": "failed"}, "two": {"status": "completed"}}}
        self.assertFalse(should_process_song(report, "one"))
        self.assertFalse(should_process_song(report, "two"))
        self.assertTrue(should_process_song(report, "three"))

    def test_publish_replaces_only_rotation_audio_after_staging_is_complete(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            staging = root / "staging"
            output = root / "output"
            staging.mkdir()
            output.mkdir()
            (output / "old.mp3").write_bytes(b"old")
            (output / "manifest.json").write_text('{"clips": []}', encoding="utf-8")
            (staging / "new.mp3").write_bytes(b"original")
            (staging / "new-instrumental.mp3").write_bytes(b"instrumental")
            (staging / "manifest.json").write_text(json.dumps({"clips": [{
                "id": "new", "file": "new.mp3", "instrumentalFile": "new-instrumental.mp3",
                "measureChordCounts": [1, 1, 1, 1], "chords": [{"rootPc": 0, "quality": "maj"}],
                "cueTimesSec": [0], "durationSec": 1,
            }]}), encoding="utf-8")

            count = publish(staging, output, 75, "2026-10-04T09:00:00+00:00", verify_audio=False)
            manifest = json.loads((output / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(count, 1)
            self.assertEqual(manifest["sourceCount"], 75)
            self.assertTrue((output / manifest["clips"][0]["file"]).is_file())
            self.assertTrue((output / manifest["clips"][0]["instrumentalFile"]).is_file())
            self.assertFalse((output / "old.mp3").exists())
            self.assertEqual(verify_pack(output), (1, len(b"original") + len(b"instrumental")))
            (output / manifest["clips"][0]["file"]).write_bytes(b"tampered")
            with self.assertRaisesRegex(ValueError, "version or totalBytes"):
                verify_pack(output)

    def test_empty_staging_keeps_current_rotation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            staging = root / "staging"
            output = root / "output"
            staging.mkdir()
            output.mkdir()
            (output / "old.mp3").write_bytes(b"old")
            self.assertEqual(publish(staging, output, 75, "2026-10-04T09:00:00+00:00"), 0)
            self.assertTrue((output / "old.mp3").exists())

    def test_youtube_access_block_stops_batch_and_a_later_run_resumes_at_that_song(self):
        videos = [
            {"id": "first", "title": "First", "url": "https://www.youtube.com/watch?v=first"},
            {"id": "second", "title": "Second", "url": "https://www.youtube.com/watch?v=second"},
            {"id": "third", "title": "Third", "url": "https://www.youtube.com/watch?v=third"},
        ]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            work = root / "work"
            output = root / "output"
            output.mkdir()
            (output / "manifest.json").write_text('{"clips": []}', encoding="utf-8")
            argv = ["rotate_released.py", "--max-songs", "3", "--work-root", str(work), "--output", str(output)]
            blocked = Mock(returncode=YOUTUBE_ACCESS_BLOCKED_EXIT_CODE)
            with patch("rotate_released.playlist_videos", return_value=videos), \
                 patch("rotate_released.subprocess.run", side_effect=[Mock(returncode=0), blocked]) as run, \
                 patch("rotate_released.time.sleep") as sleep, \
                 patch("sys.argv", argv):
                self.assertEqual(main(), 1)
            self.assertEqual(run.call_count, 2)
            self.assertEqual(sleep.call_count, 1)
            self.assertTrue(20 <= sleep.call_args.args[0] <= 60)
            report_path = next(work.glob("run-report-*.json"))
            report = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual(list(report["songs"]), ["first"])
            self.assertNotIn("finishedAt", report)
            self.assertIn("blockedAt", report)

            # A later day finds the open batch instead of starting over.
            key = report_path.stem.rsplit("-", 1)[1]
            report_path.rename(work / f"run-report-2026-01-01-{key}.json")
            next(work.glob("staging-*")).rename(work / f"staging-2026-01-01-{key}")
            with patch("rotate_released.playlist_videos", return_value=videos), \
                 patch("rotate_released.subprocess.run", return_value=Mock(returncode=0)) as run, \
                 patch("rotate_released.time.sleep"), \
                 patch("sys.argv", argv):
                self.assertEqual(main(), 1)  # no staged excerpts in this test
            self.assertEqual([call.args[0][call.args[0].index("--url") + 1] for call in run.call_args_list], [
                "https://www.youtube.com/watch?v=second", "https://www.youtube.com/watch?v=third",
            ])
            self.assertEqual(len(list(work.glob("run-report-*.json"))), 1)
            self.assertEqual((output / "manifest.json").read_text(encoding="utf-8"), '{"clips": []}')

    def test_download_cap_leaves_the_batch_open_for_the_next_run(self):
        videos = [{"id": name, "title": name, "url": f"https://www.youtube.com/watch?v={name}"} for name in ("a", "b", "c")]
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory) / "work"
            argv = ["rotate_released.py", "--max-songs", "3", "--max-downloads", "2", "--work-root", str(work), "--output", str(Path(directory) / "out")]
            with patch("rotate_released.playlist_videos", return_value=videos),                  patch("rotate_released.subprocess.run", return_value=Mock(returncode=0)) as run,                  patch("rotate_released.time.sleep"),                  patch("sys.argv", argv):
                self.assertEqual(main(), 0)
            self.assertEqual(run.call_count, 2)
            report = json.loads(next(work.glob("run-report-*.json")).read_text(encoding="utf-8"))
            self.assertEqual(list(report["songs"]), ["a", "b"])
            self.assertIn("pausedAt", report)
            self.assertNotIn("finishedAt", report)

    def test_spotify_matches_are_saved_and_open_batches_keep_their_videos(self):
        url = "https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M"
        tracks = [Track("One", ["A"], 200, spotify_id="1"), Track("Two", ["B"], 200, spotify_id="2"), Track("Three", ["C"], 200, spotify_id="3")]

        def matched(pending, search=None):
            return [Match(track, Candidate(f"new-{track.title}", track.title, track.artists, 200, kind="video"), 1.0, True, "ok") for track in pending]

        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            # An open batch already downloading track One from its album audio.
            (work / "run-report-2026-12-04-old.json").write_text(json.dumps({
                "playlistUrl": url,
                "sourceVideos": [{"id": "old-one", "title": "A - One", "url": "u", "artist": "A", "trackTitle": "One"}],
                "songs": {},
            }), encoding="utf-8")
            with patch("spotify_playlist.load_playlist", return_value=Playlist("Mine", url, tracks[:2])),                  patch("match_youtube.match_tracks", side_effect=matched) as search:
                _, _, videos, _ = spotify_videos(url, None, work)
            self.assertEqual([video["id"] for video in videos], ["old-one", "new-Two"])
            self.assertEqual([track.title for track in search.call_args.args[0]], ["Two"])

            # The next run searches only the track added since.
            with patch("spotify_playlist.load_playlist", return_value=Playlist("Mine", url, tracks)),                  patch("match_youtube.match_tracks", side_effect=matched) as search:
                _, _, videos, _ = spotify_videos(url, None, work)
            self.assertEqual([video["id"] for video in videos], ["old-one", "new-Two", "new-Three"])
            self.assertEqual([track.title for track in search.call_args.args[0]], ["Three"])

    def test_retry_failed_reopens_the_latest_published_batch(self):
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            (work / "run-report-2026-12-04-abc.json").write_text(json.dumps({
                "playlistUrl": "list", "sourceIds": ["one", "two"], "finishedAt": "x", "publishedExcerpts": 3,
                "songs": {"one": {"status": "completed"}, "two": {"status": "failed", "exitCode": 1}},
            }), encoding="utf-8")
            self.assertIsNone(find_resumable_report(work, "abc", ["one", "two"], "list"))
            batch_name, report = find_resumable_report(work, "abc", ["one", "two"], "list", retry_failed=True)
            self.assertEqual((batch_name, list(report["songs"])), ("2026-12-04-abc", ["one"]))
            self.assertNotIn("finishedAt", report)
            self.assertIsNone(find_resumable_report(work, "abc", ["one", "two"], "other", retry_failed=True))

    def test_reopens_batches_closed_by_an_earlier_block(self):
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            (work / "run-report-2026-12-04-abc.json").write_text(json.dumps({
                "sourceIds": ["one", "two"], "finishedAt": "x", "publishedExcerpts": 0, "blockedReason": "blocked",
                "songs": {"one": {"status": "completed", "exitCode": 0}, "two": {"status": "failed", "exitCode": YOUTUBE_ACCESS_BLOCKED_EXIT_CODE}},
            }), encoding="utf-8")
            batch_name, report = find_resumable_report(work, "abc", ["one", "two"])
            self.assertEqual(batch_name, "2026-12-04-abc")
            self.assertEqual(list(report["songs"]), ["one"])
            self.assertNotIn("finishedAt", report)
            self.assertIsNone(find_resumable_report(work, "abc", ["other"]))

    def test_resumes_an_open_batch_of_the_same_playlist_after_small_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            (work / "run-report-2026-12-04-old.json").write_text(json.dumps({
                "playlistUrl": "list", "sourceIds": ["a", "b", "c", "d"],
                "songs": {"a": {"status": "completed"}, "d": {"status": "completed"}},
            }), encoding="utf-8")
            batch_name, report = find_resumable_report(work, "new", ["a", "b", "c", "e"], "list")
            self.assertEqual(batch_name, "2026-12-04-old")
            self.assertIsNone(find_resumable_report(work, "new", ["a", "b", "c", "e"], "other-list"))
            self.assertIsNone(find_resumable_report(work, "new", ["a", "x", "y", "z", "w"], "list"))

    def test_spotify_source_passes_track_metadata_and_names_the_playlist(self):
        url = "https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M"
        videos = [{
            "id": "vid", "title": "Hozier - Too Sweet", "url": "https://www.youtube.com/watch?v=vid",
            "artist": "Hozier", "trackTitle": "Too Sweet",
        }]
        skipped = [{"track": {"title": "Gone", "artists": ["Nobody"]}, "reason": "no YouTube Music song results"}]

        def fake_run(command, check, **kwargs):
            if command[0] == "ffprobe":
                return Mock(stdout="1.0\n")
            staging = Path(command[command.index("--output") + 1])
            (staging / "a.mp3").write_bytes(b"original")
            (staging / "a-instrumental.mp3").write_bytes(b"instrumental")
            (staging / "manifest.json").write_text(json.dumps({"clips": [{
                "id": "a", "file": "a.mp3", "instrumentalFile": "a-instrumental.mp3",
                "measureChordCounts": [1, 1, 1, 1], "chords": [{"rootPc": 0, "quality": "maj"}],
                "cueTimesSec": [0], "durationSec": 1,
            }]}), encoding="utf-8")
            return Mock(returncode=0)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "output"
            argv = ["rotate_released.py", "--spotify", url, "--work-root", str(root / "work"), "--output", str(output)]
            with patch("rotate_released.spotify_videos", return_value=("Mine", url, videos, skipped)), \
                 patch("rotate_released.playlist_videos") as released, \
                 patch("rotate_released.subprocess.run", side_effect=fake_run) as run, \
                 patch("sys.argv", argv):
                self.assertEqual(main(), 0)
            released.assert_not_called()
            command = run.call_args_list[0].args[0]
            self.assertEqual(command[command.index("--artist") + 1], "Hozier")
            self.assertEqual(command[command.index("--title") + 1], "Too Sweet")
            manifest = json.loads((output / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual((manifest["playlistName"], manifest["playlistUrl"], manifest["sourceCount"]), ("Mine", url, 1))
            report = json.loads(next((root / "work").glob("run-report-*.json")).read_text(encoding="utf-8"))
            self.assertEqual(report["unmatchedTracks"], skipped)
            self.assertEqual(verify_pack(output), (1, len(b"original") + len(b"instrumental")))


if __name__ == "__main__":
    unittest.main()
