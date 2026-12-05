import unittest

from match_youtube import Candidate, core_title, evaluate, match_tracks
from spotify_playlist import Track


def result(video_id, title, artists, duration=None, kind="song", video_type=None):
    return {
        "resultType": kind, "videoType": video_type, "videoId": video_id, "title": title,
        "artists": [{"name": name} for name in artists], "duration_seconds": duration,
    }


class TitleTests(unittest.TestCase):
    def test_core_title_strips_features_and_qualifiers(self):
        self.assertEqual(core_title("Get Lucky (feat. Pharrell Williams & Nile Rodgers)"), "get lucky")
        self.assertEqual(core_title("Dreams - 2004 Remaster"), "dreams")
        self.assertEqual(core_title("DESPECHÁ"), "despecha")


class EvaluateTests(unittest.TestCase):
    def test_accepts_same_song_within_duration_tolerance(self):
        track = Track("Dreams - 2004 Remaster", ["Fleetwood Mac"], 257.8)
        candidate = Candidate("v", "Dreams (2004 Remaster)", ["Fleetwood Mac"], 258)
        self.assertTrue(evaluate(track, candidate)[1])

    def test_rejects_unrequested_versions(self):
        track = Track("Yellow", ["Coldplay"], 267)
        for title in ("Yellow (Live in Buenos Aires)", "Yellow - Sped Up", "Yellow (Acoustic)"):
            accepted, reason = evaluate(track, Candidate("v", title, ["Coldplay"], 267))[1:]
            self.assertFalse(accepted)
            self.assertIn("different version", reason)

    def test_keeps_versions_the_playlist_asked_for(self):
        track = Track("Yellow - Live", ["Coldplay"], 300)
        self.assertTrue(evaluate(track, Candidate("v", "Yellow (Live)", ["Coldplay"], 301))[1])

    def test_rejects_wrong_artist_and_duration(self):
        track = Track("Motion Sickness", ["Phoebe Bridgers"], 230)
        self.assertFalse(evaluate(track, Candidate("v", "Motion Sickness", ["DJ Glen"], 230))[1])
        self.assertIn("duration", evaluate(track, Candidate("v", "Motion Sickness", ["Phoebe Bridgers"], 260))[2])

    def test_romanized_artist_needs_exact_title_and_tight_duration(self):
        track = Track("青花瓷", ["Jay Chou"], 237.3)
        self.assertTrue(evaluate(track, Candidate("v", "青花瓷", ["周杰倫"], 240))[1])
        self.assertFalse(evaluate(track, Candidate("v", "青花瓷", ["周杰倫"], 245))[1])
        self.assertFalse(evaluate(track, Candidate("v", "菊花台", ["周杰倫"], 237))[1])
        self.assertFalse(evaluate(Track("Yellow", ["Coldplay"], 267), Candidate("v", "Yellow", ["Someone Else"], 267))[1])

    def test_bilingual_titles_match_either_language(self):
        track = Track("Good bye 안녕", ["HYOLYN"], 220.9)
        self.assertTrue(evaluate(track, Candidate("v", "Good bye", ["HYOLYN"], 220))[1])
        self.assertTrue(evaluate(Track("小幸運", ["Hebe Tien"], 265.5), Candidate("v", "小幸運(我的少女時代電影主題曲)", ["田馥甄"], 266))[1])

    def test_rejects_language_versions_not_requested(self):
        accepted, reason = evaluate(Track("Some", ["BOL4"], 240), Candidate("v", "Some (JP ver.)", ["BOL4"], 241))[1:]
        self.assertFalse(accepted)
        self.assertIn("ver", reason)

    def test_unknown_duration_needs_a_near_exact_title(self):
        track = Track("Too Sweet", ["Hozier"])
        self.assertTrue(evaluate(track, Candidate("v", "Too Sweet", ["Hozier"], 251))[1])
        self.assertFalse(evaluate(track, Candidate("v", "Too Sweet Dreams", ["Hozier"], 251))[1])


class MatchTracksTests(unittest.TestCase):
    def test_picks_the_accepted_candidate_and_skips_duplicates(self):
        responses = {
            "USISRC0001": [],
            "Phoebe Bridgers motion sickness": [
                result("remix", "Motion Sickness (Extended Mix)", ["DJ Glen"], 431),
                result("album", "Motion Sickness", ["Phoebe Bridgers"], 230),
            ],
        }
        tracks = [
            Track("Motion Sickness", ["Phoebe Bridgers"], 229.9, isrc="USISRC0001"),
            Track("Motion Sickness", ["Phoebe Bridgers"], 229.9),
            Track("Unknown", ["Nobody"], 100),
        ]
        searched = []

        def search(query, kind):
            searched.append((query, kind))
            return responses.get(query, []) if kind == "songs" else []

        matches = match_tracks(tracks, search)
        self.assertEqual(searched[:3], [
            ("Phoebe Bridgers motion sickness", "videos"),
            ("USISRC0001", "songs"),
            ("Phoebe Bridgers motion sickness", "songs"),
        ])
        self.assertEqual((matches[0].accepted, matches[0].candidate.video_id), (True, "album"))
        self.assertEqual((matches[1].accepted, matches[1].reason), (False, "duplicate of an earlier track"))
        self.assertEqual((matches[2].accepted, matches[2].reason), (False, "no YouTube Music results"))

    def test_prefers_an_official_video_of_the_same_length(self):
        track = Track("Too Sweet", ["Hozier"], 251)
        videos = [
            result("fan", "Too Sweet (Lyrics)", ["Hozier"], 251, "video", "MUSIC_VIDEO_TYPE_UGC"),
            result("omv", "Too Sweet (Official Video)", ["Hozier"], 252, "video", "MUSIC_VIDEO_TYPE_OMV"),
        ]
        match = match_tracks([track], lambda query, kind: videos if kind == "videos" else [result("atv", "Too Sweet", ["Hozier"], 251)])[0]
        self.assertEqual((match.candidate.video_id, match.candidate.kind), ("omv", "video"))

    def test_falls_back_to_the_album_audio_when_the_video_runs_longer(self):
        track = Track("We Found Love", ["Rihanna"], 215)
        video = result("omv", "We Found Love (feat. Calvin Harris)", ["Rihanna"], 276, "video", "MUSIC_VIDEO_TYPE_OMV")
        match = match_tracks([track], lambda query, kind: [video] if kind == "videos" else [result("atv", "We Found Love", ["Rihanna"], 215)])[0]
        self.assertEqual((match.accepted, match.candidate.video_id, match.candidate.kind), (True, "atv", "song"))


if __name__ == "__main__":
    unittest.main()
