import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from analyze_song import (
    INSTRUMENTAL_AUDIO_NAME,
    MAJOR_KEY_PROFILE,
    MINOR_KEY_PROFILE,
    NORMALIZED_AUDIO_NAME,
    analyze_bar,
    build_bars,
    build_candidates,
    build_ensemble_bars,
    chord_audio_path,
    chord_cache_path,
    chord_family,
    chord_root,
    estimate_key_from_chroma,
    infer_phrase_start_measure,
    infer_tonalities,
    normalize_song_timing,
    select_song_timing,
    snap_playback_starts,
)


class AnalyzeSongTests(unittest.TestCase):
    def test_key_estimation_recovers_rotated_major_and_minor_profiles(self):
        d_major = MAJOR_KEY_PROFILE[-2:] + MAJOR_KEY_PROFILE[:-2]
        a_minor = MINOR_KEY_PROFILE[-9:] + MINOR_KEY_PROFILE[:-9]

        self.assertEqual(
            (estimate_key_from_chroma(d_major)["key"], estimate_key_from_chroma(d_major)["mode"]),
            ("D", "major"),
        )
        self.assertEqual(
            (estimate_key_from_chroma(a_minor)["key"], estimate_key_from_chroma(a_minor)["mode"]),
            ("A", "minor"),
        )

    def test_chord_family_reduces_supported_labels(self):
        self.assertEqual(chord_family("C:maj7"), "maj")
        self.assertEqual(chord_family("A:min7"), "min")
        self.assertEqual(chord_family("B:dim"), "dim")
        self.assertIsNone(chord_family("N"))

    def test_chord_root_treats_enharmonic_spellings_as_equal(self):
        self.assertEqual(chord_root("A#:maj"), chord_root("Bb:maj7"))
        self.assertIsNone(chord_root("N"))

    def test_bar_uses_duration_weighted_majority_and_preserves_other_beats(self):
        bar = analyze_bar(
            1,
            0.0,
            4.0,
            [
                {"start_time": 0.0, "end_time": 1.0, "chord": "G:maj"},
                {"start_time": 1.0, "end_time": 4.0, "chord": "C:maj7"},
            ],
        )
        self.assertEqual(bar.chord, "C:maj")
        self.assertAlmostEqual(bar.dominance, 0.75)
        self.assertEqual([chord.label for chord in bar.chord_sequence], ["G:maj", "C:maj"])

    def test_bar_allows_one_chord_per_beat_and_rejects_boundary_jitter(self):
        bar = analyze_bar(
            1,
            0.0,
            4.0,
            [
                {"start_time": 0.0, "end_time": 2.0, "chord": "G:maj"},
                {"start_time": 2.0, "end_time": 3.0, "chord": "F#:min"},
                {"start_time": 3.0, "end_time": 3.9, "chord": "B:min"},
                {"start_time": 3.9, "end_time": 4.0, "chord": "E:min"},
            ],
        )
        self.assertEqual(bar.chord, "G:maj")
        self.assertEqual(
            [chord.label for chord in bar.chord_sequence],
            ["G:maj", "F#:min", "B:min"],
        )
        self.assertAlmostEqual(sum(chord.occupancy for chord in bar.chord_sequence), 0.975)

    def test_edge_no_chord_does_not_create_a_second_chord(self):
        for no_chord_at_start in (True, False):
            for model_with_no_chord in ("lv-chordia", "btc"):
                with self.subTest(
                    no_chord_at_start=no_chord_at_start,
                    model_with_no_chord=model_with_no_chord,
                ):
                    self._assert_edge_no_chord_agrees(no_chord_at_start, model_with_no_chord)

    def _assert_edge_no_chord_agrees(self, no_chord_at_start, model_with_no_chord):
        if no_chord_at_start:
            first = {"start_time": 0.0, "end_time": 0.5, "chord": "N"}
            second = {"start_time": 0.5, "end_time": 4.0, "chord": "E:min"}
        else:
            first = {"start_time": 0.0, "end_time": 3.5, "chord": "E:min"}
            second = {"start_time": 3.5, "end_time": 4.0, "chord": "N"}
        with_no_chord = [
            first,
            second,
            {"start_time": 4.0, "end_time": 16.0, "chord": "E:min"},
        ]
        without_no_chord = [
            {"start_time": 0.0, "end_time": 16.0, "chord": "E:min"}
        ]
        predictions = {
            model: with_no_chord if model == model_with_no_chord else without_no_chord
            for model in ("lv-chordia", "btc")
        }
        bars = build_ensemble_bars(
            [0.0, 4.0, 8.0, 12.0, 16.0], predictions, "lv-chordia"
        )

        self.assertEqual([piece.label for piece in bars[0].chord_sequence], ["E:min"])
        self.assertEqual(bars[0].sequence_agreement, 1.0)
        self.assertTrue(build_candidates(bars)[0].eligible)

    def test_internal_no_chord_remains_a_disagreement(self):
        bars = build_ensemble_bars(
            [0.0, 4.0],
            {
                "lv-chordia": [
                    {"start_time": 0.0, "end_time": 1.5, "chord": "E:min"},
                    {"start_time": 1.5, "end_time": 2.0, "chord": "N"},
                    {"start_time": 2.0, "end_time": 4.0, "chord": "G:maj"},
                ],
                "btc": [
                    {"start_time": 0.0, "end_time": 2.0, "chord": "E:min"},
                    {"start_time": 2.0, "end_time": 4.0, "chord": "G:maj"},
                ],
            },
            "lv-chordia",
        )

        self.assertEqual([piece.label for piece in bars[0].chord_sequence], ["E:min", "N", "G:maj"])
        self.assertEqual(bars[0].sequence_agreement, 0.5)

    def test_candidate_requires_four_supported_unambiguous_bars(self):
        chords = [
            {"start_time": float(i), "end_time": float(i + 1), "chord": "C:maj"}
            for i in range(4)
        ]
        bars = build_bars([0.0, 1.0, 2.0, 3.0, 4.0], chords)
        candidates = build_candidates(bars)
        self.assertEqual(len(candidates), 1)
        self.assertTrue(candidates[0].eligible)
        self.assertAlmostEqual(candidates[0].local_bpm, 240.0)

    def test_candidates_stay_on_four_measure_phrase_grid(self):
        chords = [
            {"start_time": float(i), "end_time": float(i + 1), "chord": "C:maj"}
            for i in range(12)
        ]
        bars = build_bars([float(i) for i in range(13)], chords)

        candidates = build_candidates(bars)

        self.assertEqual([candidate.index for candidate in candidates], [1, 5, 9])
        self.assertEqual(
            [[bar.index for bar in candidate.bars] for candidate in candidates],
            [[1, 2, 3, 4], [5, 6, 7, 8], [9, 10, 11, 12]],
        )

    def test_candidates_can_start_after_a_pickup_measure(self):
        chords = [
            {"start_time": float(i), "end_time": float(i + 1), "chord": "C:maj"}
            for i in range(9)
        ]
        bars = build_bars([float(i) for i in range(10)], chords)

        candidates = build_candidates(bars, phrase_start_measure=2)

        self.assertEqual([candidate.index for candidate in candidates], [2, 6])
        self.assertEqual(candidates[0].bars[0].index, 2)

    def test_infers_sparse_first_measure_as_pickup(self):
        bars = build_bars(
            [float(i) for i in range(6)],
            [
                {"start_time": 0.0, "end_time": 1.0, "chord": "N"},
                {"start_time": 1.0, "end_time": 5.0, "chord": "C:maj"},
            ],
        )

        inference = infer_phrase_start_measure(bars)

        self.assertEqual(inference["measure"], 2)
        self.assertEqual(inference["method"], "sparse-leading-measure")

    def test_infers_first_measure_with_no_chord_region_despite_high_coverage(self):
        bars = build_bars(
            [float(i) for i in range(6)],
            [
                {"start_time": 0.0, "end_time": 0.8, "chord": "B:maj"},
                {"start_time": 0.8, "end_time": 1.0, "chord": "N"},
                {"start_time": 1.0, "end_time": 5.0, "chord": "E:maj"},
            ],
        )

        inference = infer_phrase_start_measure(bars)

        self.assertEqual(inference["measure"], 2)
        self.assertEqual(inference["method"], "sparse-leading-measure")

    def test_keeps_first_measure_without_strong_pickup_evidence(self):
        bars = build_bars(
            [float(i) for i in range(6)],
            [{"start_time": 0.0, "end_time": 5.0, "chord": "C:maj"}],
        )

        self.assertEqual(infer_phrase_start_measure(bars)["measure"], 1)

    def test_no_chord_region_still_requires_strong_following_measures(self):
        bars = build_bars(
            [float(i) for i in range(6)],
            [
                {"start_time": 0.0, "end_time": 0.8, "chord": "B:maj"},
                {"start_time": 0.8, "end_time": 2.0, "chord": "N"},
                {"start_time": 2.0, "end_time": 5.0, "chord": "E:maj"},
            ],
        )

        self.assertEqual(infer_phrase_start_measure(bars)["measure"], 1)

    def test_detects_sustained_modulation_and_exact_boundary(self):
        first_progression = ["Eb:maj", "C:min", "F:min", "Bb:maj"] * 3
        second_progression = ["F:maj", "D:min", "G:min", "C:maj"] * 3
        labels = first_progression + second_progression
        bars = build_bars(
            [float(i) for i in range(len(labels) + 1)],
            [
                {"start_time": float(i), "end_time": float(i + 1), "chord": label}
                for i, label in enumerate(labels)
            ],
        )

        tonalities = infer_tonalities(bars)

        self.assertEqual(
            [(item["startMeasure"], item["key"], item["mode"]) for item in tonalities],
            [(1, "Eb", "major"), (13, "F", "major")],
        )

    def test_playback_cue_accepts_an_attack_just_before_the_boundary(self):
        bars = build_bars(
            [1.0, 2.0, 3.0, 4.0, 5.0],
            [{"start_time": 1.0, "end_time": 5.0, "chord": "C:maj"}],
        )
        candidate = build_candidates(bars)[0]

        [snapped] = snap_playback_starts([candidate], [0.9, 0.97, 1.05])

        self.assertEqual(snapped.playback_start, 0.97)

    def test_playback_cue_only_snaps_forward_to_nearby_onset(self):
        bars = build_bars(
            [0.0, 1.0, 2.0, 3.0, 4.0],
            [{"start_time": 0.0, "end_time": 4.0, "chord": "C:maj"}],
        )
        candidate = build_candidates(bars)[0]

        [snapped] = snap_playback_starts([candidate], [-0.1, 0.04, 0.2])

        self.assertEqual(snapped.start, 0.0)
        self.assertEqual(snapped.playback_start, 0.04)

    def test_ensemble_reports_root_and_quality_agreement(self):
        bars = build_ensemble_bars(
            [0.0, 4.0],
            {
                "lv-chordia": [{"start_time": 0.0, "end_time": 4.0, "chord": "Bb:maj7"}],
                "btc": [{"start_time": 0.0, "end_time": 4.0, "chord": "A#"}],
            },
            "lv-chordia",
        )
        self.assertEqual(len(bars[0].model_predictions), 2)
        self.assertEqual(bars[0].root_agreement, 1.0)
        self.assertEqual(bars[0].family_agreement, 1.0)
        self.assertEqual(bars[0].sequence_agreement, 1.0)

    def test_candidate_rejects_sequence_disagreement_even_when_winner_agrees(self):
        model_chords = {
            "lv-chordia": [
                {"start_time": 0.0, "end_time": 3.0, "chord": "C:maj"},
                {"start_time": 3.0, "end_time": 4.0, "chord": "G:maj"},
                {"start_time": 4.0, "end_time": 16.0, "chord": "C:maj"},
            ],
            "btc": [{"start_time": 0.0, "end_time": 16.0, "chord": "C:maj"}],
        }
        bars = build_ensemble_bars(
            [0.0, 4.0, 8.0, 12.0, 16.0], model_chords, "lv-chordia"
        )

        candidate = build_candidates(bars)[0]

        self.assertEqual(bars[0].root_agreement, 1.0)
        self.assertEqual(bars[0].sequence_agreement, 0.5)
        self.assertFalse(candidate.eligible)
        self.assertIn("ordered chord sequence", candidate.reasons[0])

    def test_timing_ensemble_prefers_supported_full_bars(self):
        timing, model, reason, _ = select_song_timing(
            {
                "beat-this": [float(i) for i in range(0, 21, 2)],
                "madmom": [float(i) for i in range(0, 21, 4)],
            },
            duration=20.5,
        )

        self.assertEqual(model, "madmom")
        self.assertAlmostEqual(timing.bar_duration, 4.0)
        self.assertIn("half-bar", reason)

    def test_timing_ensemble_averages_same_level_grids(self):
        timing, model, _, _ = select_song_timing(
            {
                "beat-this": [0.0, 4.0, 8.0, 12.0, 16.0],
                "madmom": [0.1, 4.1, 8.1, 12.1, 16.1],
            },
            duration=16.5,
        )

        self.assertEqual(model, "beat-this+madmom")
        self.assertAlmostEqual(timing.downbeats[0], 0.05)

    def test_song_timing_rejects_extra_half_bar_markers(self):
        # The tracker emits half-bar markers at first, then proper full bars.
        detected = [0.3, 2.3, 4.3, 6.3, 10.3, 14.3, 18.3]
        timing = normalize_song_timing(detected, duration=20.5)

        self.assertAlmostEqual(timing.bpm, 60.0)
        self.assertEqual(len(timing.downbeats), 5)
        self.assertEqual(
            [round(value, 1) for value in timing.downbeats],
            [2.3, 6.3, 10.3, 14.3, 18.3],
        )

    def test_chord_caches_are_separate_per_audio_strategy(self):
        with TemporaryDirectory() as directory:
            work_dir = Path(directory)
            mix_lv = chord_cache_path(work_dir, "lv-chordia", "mix")
            mix_btc = chord_cache_path(work_dir, "btc", "mix")
            instrumental_lv = chord_cache_path(work_dir, "lv-chordia", "instrumental")
            instrumental_btc = chord_cache_path(work_dir, "btc", "instrumental")

            self.assertEqual(mix_lv.name, "chords.json")
            self.assertEqual(mix_btc.name, "chords.btc.json")
            self.assertEqual(instrumental_lv.name, "chords.instrumental.json")
            self.assertEqual(instrumental_btc.name, "chords.btc.instrumental.json")
            self.assertNotEqual(mix_lv, instrumental_lv)
            self.assertEqual(chord_audio_path(work_dir, "mix").name, NORMALIZED_AUDIO_NAME)
            self.assertEqual(
                chord_audio_path(work_dir, "instrumental").name,
                INSTRUMENTAL_AUDIO_NAME,
            )


if __name__ == "__main__":
    unittest.main()
