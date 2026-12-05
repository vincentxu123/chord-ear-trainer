#!/usr/bin/env python3
"""Match playlist tracks to official YouTube Music song uploads.

Prefers an official music video whose audio matches the track's length, since
those are the same kind of upload as the RELEASED playlist; otherwise falls
back to YouTube Music's "songs" results (the auto-generated album audio
uploads). A candidate is accepted only when the title, artist and (when known)
duration agree. Uncertain tracks stay unmatched instead of guessing; the report
lists the best rejected candidate for review.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import unicodedata
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Callable, Iterable

from spotify_playlist import Track, load_playlist


TITLE_THRESHOLD = 0.82
ARTIST_THRESHOLD = 0.8
DURATION_TOLERANCE_SEC = 4.0
UNKNOWN_DURATION_TITLE_THRESHOLD = 0.92
VERSION_WORDS = (
    "live", "remix", "mix", "acoustic", "instrumental", "karaoke", "cover", "sped up",
    "slowed", "reverb", "nightcore", "8d", "demo", "edit", "version", "ver", "remaster", "mashup",
)
# Spotify often romanizes artists (Jay Chou) that YouTube Music writes natively
# (周杰倫). Across scripts the artist cannot be compared, so the title and a
# tight duration must carry the match.
CROSS_SCRIPT_DURATION_TOLERANCE_SEC = 3.0
FEATURE = re.compile(r"\s*[\(\[（]?\s*(?:feat\.?|ft\.?|featuring|with)\s+[^\)\]）]*[\)\]）]?", re.IGNORECASE)
BRACKETS = re.compile(r"\s*[\(\[（【][^\)\]）】]*[\)\]）】]")
DASH_SUFFIX = re.compile(r"\s+[-–—]\s+.*$")
# Label-uploaded music videos. Fan uploads (UGC) and auto-generated album audio
# (ATV) are not treated as official videos.
OFFICIAL_VIDEO_TYPE = "MUSIC_VIDEO_TYPE_OMV"
NON_WORD = re.compile(r"[^\w\s]")
SPACE = re.compile(r"\s+")


@dataclass
class Candidate:
    video_id: str
    title: str
    artists: list[str]
    duration_sec: float | None
    album: str | None = None
    kind: str = "song"

    @property
    def url(self) -> str:
        return f"https://www.youtube.com/watch?v={self.video_id}"


@dataclass
class Match:
    track: Track
    candidate: Candidate | None
    score: float
    accepted: bool
    reason: str

    def to_json(self) -> dict[str, Any]:
        return {
            "track": self.track.to_json(),
            "accepted": self.accepted,
            "reason": self.reason,
            "score": round(self.score, 3),
            "candidate": None if self.candidate is None else {
                "videoId": self.candidate.video_id,
                "url": self.candidate.url,
                "title": self.candidate.title,
                "artists": self.candidate.artists,
                "durationSec": self.candidate.duration_sec,
                "album": self.candidate.album,
                "kind": self.candidate.kind,
            },
        }


def fold(value: str) -> str:
    value = unicodedata.normalize("NFKD", value)
    value = "".join(char for char in value if not unicodedata.combining(char))
    value = NON_WORD.sub(" ", value.lower().replace("&", " and "))
    return SPACE.sub(" ", value).strip()


def core_title(value: str) -> str:
    """Strip featured artists, bracketed qualifiers and " - Remastered"-style suffixes."""
    value = FEATURE.sub("", value)
    value = BRACKETS.sub("", value)
    value = DASH_SUFFIX.sub("", value)
    return fold(value)


def version_words(value: str) -> set[str]:
    folded = f" {fold(value)} "
    return {word for word in VERSION_WORDS if f" {word} " in folded}


def similarity(left: str, right: str) -> float:
    if not left or not right:
        return 0.0
    if left == right:
        return 1.0
    return SequenceMatcher(None, left, right).ratio()


def is_latin(char: str) -> bool:
    return ord(char) < 0x250


def uses_non_latin(value: str) -> bool:
    return any(char.isalpha() and not is_latin(char) for char in value)


def script_parts(value: str) -> list[str]:
    """The whole folded title plus its Latin-only and non-Latin-only parts.

    Bilingual titles such as "Good bye 안녕" then match an upload titled "Good bye".
    """
    latin = SPACE.sub(" ", "".join(char if is_latin(char) else " " for char in value)).strip()
    other = SPACE.sub(" ", "".join(" " if is_latin(char) and char != " " else char for char in value)).strip()
    return [part for part in dict.fromkeys((value, latin, other)) if part]


def title_score(track_title: str, candidate_title: str) -> float:
    left, right = core_title(track_title), core_title(candidate_title)
    return max(similarity(a, b) for a in script_parts(left) or [""] for b in script_parts(right) or [""])


def scripts_differ(track_artists: Iterable[str], candidate_artists: Iterable[str]) -> bool:
    track = " ".join(track_artists)
    candidate = " ".join(candidate_artists)
    return bool(track and candidate) and uses_non_latin(track) != uses_non_latin(candidate)


def artist_score(track_artists: Iterable[str], candidate_artists: Iterable[str]) -> float:
    """Best similarity between any track artist and any candidate artist."""
    candidates = [fold(artist) for artist in candidate_artists]
    best = 0.0
    for artist in track_artists:
        folded = fold(artist)
        for candidate in candidates:
            best = max(best, similarity(folded, candidate))
            if folded and candidate and (folded in candidate.split(" and ") or candidate in folded.split(" and ")):
                best = 1.0
    return best


def evaluate(track: Track, candidate: Candidate) -> tuple[float, bool, str]:
    title = title_score(track.title, candidate.title)
    artist = artist_score(track.artists, candidate.artists)
    unexpected = version_words(candidate.title) - version_words(track.title)
    duration_gap = (
        abs(track.duration_sec - candidate.duration_sec)
        if track.duration_sec is not None and candidate.duration_sec is not None
        else None
    )
    score = 0.55 * title + 0.35 * artist
    if duration_gap is not None:
        score += 0.10 * max(0.0, 1 - duration_gap / 20)
    if unexpected:
        return score, False, f"different version ({', '.join(sorted(unexpected))})"
    if artist < ARTIST_THRESHOLD:
        if (
            scripts_differ(track.artists, candidate.artists)
            and title >= UNKNOWN_DURATION_TITLE_THRESHOLD
            and duration_gap is not None
            and duration_gap <= CROSS_SCRIPT_DURATION_TOLERANCE_SEC
        ):
            return score, True, f"title and duration match (±{duration_gap:.0f}s); artist written in another script"
        return score, False, f"artist mismatch ({artist:.2f})"
    if duration_gap is None:
        if title < UNKNOWN_DURATION_TITLE_THRESHOLD:
            return score, False, f"title mismatch ({title:.2f}) without a duration to confirm"
        return score, True, "title and artist match; duration unknown"
    if title < TITLE_THRESHOLD:
        return score, False, f"title mismatch ({title:.2f})"
    if duration_gap > DURATION_TOLERANCE_SEC:
        return score, False, f"duration differs by {duration_gap:.0f}s"
    return score, True, f"title, artist and duration match (±{duration_gap:.0f}s)"


def parse_results(results: Iterable[dict[str, Any]]) -> list[Candidate]:
    candidates: list[Candidate] = []
    for result in results:
        video_id = result.get("videoId")
        kind = result.get("resultType", "song")
        if not video_id or kind not in ("song", "video"):
            continue
        if kind == "video" and result.get("videoType") != OFFICIAL_VIDEO_TYPE:
            continue
        artists = [artist.get("name") for artist in result.get("artists") or [] if isinstance(artist, dict) and artist.get("name")]
        candidates.append(Candidate(
            video_id=video_id,
            title=str(result.get("title") or ""),
            artists=artists,
            duration_sec=result.get("duration_seconds"),
            album=(result.get("album") or {}).get("name") if isinstance(result.get("album"), dict) else None,
            kind=kind,
        ))
    return candidates


Search = Callable[[str, str], list[dict[str, Any]]]


def youtube_music_search() -> Search:
    from ytmusicapi import YTMusic

    client = YTMusic()
    return lambda query, kind: client.search(query, filter=kind, limit=10)


def best_of(track: Track, results: Iterable[dict[str, Any]], best: Match | None) -> Match | None:
    for candidate in parse_results(results):
        score, accepted, reason = evaluate(track, candidate)
        if best is None or (accepted, score) > (best.accepted, best.score):
            best = Match(track, candidate, score, accepted, reason)
    return best


def match_track(track: Track, search: Search) -> Match:
    text_query = f"{track.artists[0]} {core_title(track.title) or track.title}"
    best = best_of(track, search(text_query, "videos"), None)
    if best is not None and best.accepted:
        return best
    for query in ([track.isrc] if track.isrc else []) + [text_query]:
        best = best_of(track, search(query, "songs"), best)
        if best is not None and best.accepted:
            return best
    return best or Match(track, None, 0.0, False, "no YouTube Music results")


def match_tracks(tracks: Iterable[Track], search: Search | None = None) -> list[Match]:
    search = search or youtube_music_search()
    matches: list[Match] = []
    seen_videos: set[str] = set()
    for track in tracks:
        match = match_track(track, search)
        if match.accepted and match.candidate and match.candidate.video_id in seen_videos:
            match = Match(track, match.candidate, match.score, False, "duplicate of an earlier track")
        if match.accepted and match.candidate:
            seen_videos.add(match.candidate.video_id)
        matches.append(match)
    return matches


def print_matches(matches: list[Match]) -> None:
    for index, match in enumerate(matches, 1):
        track = f"{match.track.artist} - {match.track.title}"
        if match.accepted and match.candidate:
            print(f"{index:02d}. OK   {track}\n         -> {match.candidate.kind} {match.candidate.url}  ({match.reason})")
        else:
            found = f" [best: {', '.join(match.candidate.artists)} - {match.candidate.title}]" if match.candidate else ""
            print(f"{index:02d}. SKIP {track}\n         {match.reason}{found}")
    accepted = sum(match.accepted for match in matches)
    print(f"Matched {accepted} of {len(matches)} tracks")


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", help="Spotify playlist link, URI or ID, or a .txt file of 'Artist - Title' lines")
    parser.add_argument("--client-id")
    parser.add_argument("--report", type=Path, help="Write the full match report as JSON")
    args = parser.parse_args()
    playlist = load_playlist(args.source, args.client_id)
    print(f"{playlist.name}: {len(playlist.tracks)} tracks", flush=True)
    matches = match_tracks(playlist.tracks)
    print_matches(matches)
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps({
            "playlist": {"name": playlist.name, "url": playlist.url},
            "matches": [match.to_json() for match in matches],
        }, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
