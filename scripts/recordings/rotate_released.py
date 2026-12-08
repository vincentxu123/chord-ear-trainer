#!/usr/bin/env python3
"""Refresh the separate Fresh rotation pack from a playlist.

The default source is YouTube Music's RELEASED playlist. With --spotify, the
tracks of a Spotify playlist (or a .txt file of "Artist - Title" lines) are
matched to YouTube Music song uploads first; unmatched tracks are skipped.
Each source video goes through download_youtube.py and the unchanged two-model
song pipeline. The published pack is replaced only after the entire playlist
has been attempted and at least one excerpt has passed validation.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import random
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from analyze_song import DEFAULT_WORK_ROOT
from download_youtube import YOUTUBE_ACCESS_BLOCKED_EXIT_CODE
from export_candidates import library_metadata


ROOT = Path(__file__).resolve().parents[2]
PLAYLIST_ID = "RDCLAK5uy_k5n4srrEB1wgvIjPNTXS9G1ufE9WQxhnA"
PLAYLIST_URL = f"https://music.youtube.com/playlist?list={PLAYLIST_ID}"
PLAYLIST_NAME = "RELEASED"
RELEASED_MINIMUM_VIDEOS = 50
OUTPUT = ROOT / "public" / "rotation-clips"
# Share of playlist sources that must process before the rotation is replaced.
MINIMUM_PROCESSED_SHARE = 0.5
# YouTube shows its bot check after roughly 11-14 downloads in one sitting, so
# a run stops early and the next run (e.g. the next day) resumes the batch.
DEFAULT_MAX_DOWNLOADS = 10


def enough_sources_processed(report: dict[str, Any], source_count: int) -> bool:
    completed = sum(song.get("status") == "completed" for song in report["songs"].values())
    return completed >= math.ceil(source_count * MINIMUM_PROCESSED_SHARE)


def should_process_song(report: dict[str, Any], video_id: str) -> bool:
    return video_id not in report["songs"]


def find_resumable_report(
    work_root: Path,
    batch_key: str,
    source_ids: list[str],
    playlist_url: str | None = None,
    retry_failed: bool = False,
) -> tuple[str, dict[str, Any]] | None:
    """Return (batch name, report) for the unfinished batch to resume, from any day.

    An open batch of exactly these sources wins. Otherwise an open batch of the
    same playlist is reused when at least half of today's sources were already
    in it, so a playlist edit or a slightly different YouTube match does not
    restart the work. Batches stopped by a YouTube block before blocked runs
    stayed open were marked finished with the blocked song recorded as failed;
    they are reopened too. With retry_failed, the latest batch of this playlist
    is reopened even if it finished, with its failed songs forgotten so they
    are attempted again; completed songs stay in its staging folder.
    """
    similar: tuple[str, dict[str, Any]] | None = None
    for path in sorted(work_root.glob("run-report-*.json"), reverse=True):
        report = json.loads(path.read_text(encoding="utf-8"))
        if report.get("blockedReason") and report.get("finishedAt") and not report.get("publishedExcerpts"):
            report.pop("finishedAt")
            report.pop("publishedExcerpts", None)
            report["songs"] = {
                video_id: song for video_id, song in report["songs"].items()
                if song.get("exitCode") != YOUTUBE_ACCESS_BLOCKED_EXIT_CODE
            }
        batch_name = path.stem[len("run-report-"):]
        if retry_failed and (report.get("playlistUrl") == playlist_url if playlist_url else report.get("sourceIds") == source_ids):
            report.pop("finishedAt", None)
            report.pop("publishedExcerpts", None)
            report["songs"] = {
                video_id: song for video_id, song in report["songs"].items() if song.get("status") != "failed"
            }
            return batch_name, report
        if report.get("finishedAt"):
            continue
        if report.get("sourceIds") == source_ids and batch_name.endswith(batch_key):
            return batch_name, report
        overlap = len(set(report.get("sourceIds") or []) & set(source_ids))
        if similar is None and playlist_url and report.get("playlistUrl") == playlist_url and overlap * 2 >= len(source_ids):
            similar = batch_name, report
    return similar


def playlist_videos() -> list[dict[str, str]]:
    from yt_dlp import YoutubeDL

    with YoutubeDL({
        "extract_flat": "in_playlist",
        "skip_download": True,
        "noplaylist": False,
        "ignoreerrors": True,
        "quiet": True,
        "js_runtimes": {"deno": {}, "node": {}},
    }) as downloader:
        playlist = downloader.extract_info(PLAYLIST_URL, download=False)
    if not isinstance(playlist, dict) or playlist.get("_type") != "playlist":
        raise RuntimeError("RELEASED did not resolve to a playlist")
    videos: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in playlist.get("entries") or []:
        if not isinstance(item, dict):
            continue
        video_id = item.get("id")
        if not isinstance(video_id, str) or not video_id or video_id in seen:
            continue
        seen.add(video_id)
        videos.append({
            "id": video_id,
            "title": str(item.get("title") or video_id),
            "url": f"https://www.youtube.com/watch?v={video_id}",
        })
    if not videos:
        raise RuntimeError("RELEASED returned no usable YouTube videos")
    return videos


def track_key(track: Any) -> str:
    return track.spotify_id or f"{track.artist}|{track.title}"


def video_entry(match: Any) -> dict[str, str]:
    return {
        "id": match.candidate.video_id,
        "title": f"{match.track.artist} - {match.track.title}",
        "url": match.candidate.url,
        "artist": match.track.artists[0],
        "trackTitle": match.track.title,
        "kind": match.candidate.kind,
    }


def open_batch_videos(work_root: Path, playlist_url: str) -> dict[tuple[str, str], dict[str, str]]:
    """Videos an unfinished batch of this playlist is already processing, by (artist, title)."""
    for path in sorted(work_root.glob("run-report-*.json"), reverse=True):
        report = json.loads(path.read_text(encoding="utf-8"))
        if report.get("playlistUrl") == playlist_url and not report.get("finishedAt"):
            return {
                (video.get("artist", ""), video.get("trackTitle", "")): video
                for video in report.get("sourceVideos") or []
            }
    return {}


def spotify_videos(
    source: str, client_id: str | None, work_root: Path, rematch: bool = False,
) -> tuple[str, str, list[dict[str, str]], list[dict[str, Any]]]:
    """Match a Spotify playlist to YouTube Music; return name, URL, videos and skipped tracks.

    Matches are saved per playlist so later runs search YouTube Music only for
    tracks added since, and tracks an open batch already uses keep their video.
    """
    from match_youtube import match_tracks
    from spotify_playlist import load_playlist

    playlist = load_playlist(source, client_id)
    cache_path = work_root / f"matches-{hashlib.sha256(playlist.url.encode('utf-8')).hexdigest()[:10]}.json"
    cached: dict[str, Any] = {}
    if cache_path.is_file() and not rematch:
        cached = json.loads(cache_path.read_text(encoding="utf-8")).get("tracks", {})
    in_progress = {} if rematch else open_batch_videos(work_root, playlist.url)
    for track in playlist.tracks:
        video = in_progress.get((track.artists[0], track.title))
        if video and track_key(track) not in cached:
            cached[track_key(track)] = {"video": video}
    pending = [track for track in playlist.tracks if track_key(track) not in cached]
    print(
        f"{playlist.name} contains {len(playlist.tracks)} tracks; "
        f"{len(playlist.tracks) - len(pending)} already matched, searching YouTube Music for {len(pending)}...",
        flush=True,
    )
    for match in match_tracks(pending) if pending else []:
        cached[track_key(match.track)] = {"video": video_entry(match)} if match.accepted and match.candidate else {"skipped": match.to_json()}
    work_root.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps({
        "playlistUrl": playlist.url,
        "tracks": {track_key(track): cached[track_key(track)] for track in playlist.tracks},
    }, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    videos: list[dict[str, str]] = []
    skipped: list[dict[str, Any]] = []
    seen: set[str] = set()
    for track in playlist.tracks:
        entry = cached[track_key(track)]
        if "video" in entry and entry["video"]["id"] not in seen:
            seen.add(entry["video"]["id"])
            videos.append(entry["video"])
        elif "video" in entry:
            skipped.append({"track": track.to_json(), "accepted": False, "reason": "duplicate of an earlier track"})
        else:
            skipped.append(entry["skipped"])
    print(f"Matched {len(videos)} of {len(playlist.tracks)} tracks", flush=True)
    if not videos:
        raise RuntimeError("No playlist tracks matched a YouTube Music upload")
    return playlist.name, playlist.url, videos, skipped


def publish(
    staging: Path,
    output: Path,
    source_count: int,
    refreshed_at: str,
    verify_audio: bool = True,
    playlist_url: str = PLAYLIST_URL,
    playlist_name: str = PLAYLIST_NAME,
) -> int:
    source_manifest = staging / "manifest.json"
    if not source_manifest.is_file():
        return 0
    entries = json.loads(source_manifest.read_text(encoding="utf-8")).get("clips", [])
    if not entries:
        return 0
    output.mkdir(parents=True, exist_ok=True)
    stamp = datetime.fromisoformat(refreshed_at).strftime("%Y%m%dT%H%M%SZ")
    published: list[dict[str, Any]] = []
    for entry in entries:
        if len(entry.get("measureChordCounts", [])) != 4 or len(entry.get("cueTimesSec", [])) != len(entry.get("chords", [])):
            raise RuntimeError(f"Invalid chord cues in {entry['id']}")
        updated = {**entry, "id": f"{stamp}-{entry['id']}"}
        for field in ("file", "instrumentalFile"):
            filename = entry.get(field)
            if not filename:
                raise RuntimeError(f"Missing {field} for {entry['id']}")
            source = staging / filename
            if not source.is_file():
                raise RuntimeError(f"Missing staged audio: {source}")
            target_name = f"{stamp}-{filename}"
            shutil.copy2(source, output / target_name)
            if verify_audio:
                probe = subprocess.run(
                    ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nokey=1:noprint_wrappers=1", str(output / target_name)],
                    check=True, capture_output=True, text=True,
                )
                if float(probe.stdout.strip()) + 0.25 < float(entry["durationSec"]):
                    raise RuntimeError(f"Audio is shorter than the excerpt: {target_name}")
            updated[field] = target_name
        published.append(updated)

    metadata = library_metadata(output, published)
    manifest = {
        **metadata,
        "refreshedAt": refreshed_at,
        "sourceCount": source_count,
        "playlistUrl": playlist_url,
        "playlistName": playlist_name,
        "clips": published,
    }
    temporary = output / "manifest.json.tmp"
    temporary.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    temporary.replace(output / "manifest.json")

    current_files = {entry[field] for entry in published for field in ("file", "instrumentalFile")}
    for old_file in output.glob("*.mp3"):
        if old_file.name not in current_files:
            old_file.unlink()
    return len(published)


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", choices=("cpu", "cuda", "mps"), default="cpu")
    parser.add_argument("--list-only", action="store_true", help="List candidates without downloading audio")
    parser.add_argument("--max-songs", type=int, help="Limit a local trial to the first N songs")
    parser.add_argument(
        "--spotify",
        metavar="PLAYLIST",
        help="Use a Spotify playlist link/URI/ID, or a .txt file of 'Artist - Title' lines, instead of RELEASED",
    )
    parser.add_argument("--client-id", help="Spotify client ID (default: SPOTIFY_CLIENT_ID)")
    parser.add_argument(
        "--retry-failed",
        action="store_true",
        help="Reopen this playlist's latest batch, even if published, and attempt its failed songs again",
    )
    parser.add_argument("--rematch", action="store_true", help="Search YouTube Music again for every Spotify track")
    parser.add_argument("--pause-min", type=float, default=20.0, help="Minimum seconds to wait between downloads")
    parser.add_argument("--pause-max", type=float, default=60.0, help="Maximum seconds to wait between downloads; 0 disables")
    parser.add_argument(
        "--max-downloads",
        type=int,
        default=DEFAULT_MAX_DOWNLOADS,
        help="Stop after this many downloads and leave the batch open for the next run; 0 disables",
    )
    parser.add_argument("--work-root", type=Path, default=DEFAULT_WORK_ROOT / "rotation")
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()
    if args.pause_max > 0 and not 0 <= args.pause_min <= args.pause_max:
        raise SystemExit("--pause-min must be between 0 and --pause-max")
    if args.max_downloads < 0:
        raise SystemExit("--max-downloads must be 0 or more")

    today = datetime.now().astimezone().date()
    work_root = args.work_root.expanduser().resolve()
    skipped: list[dict[str, Any]] = []
    if args.spotify:
        playlist_name, playlist_url, videos, skipped = spotify_videos(args.spotify, args.client_id, work_root, args.rematch)
    else:
        playlist_name, playlist_url = PLAYLIST_NAME, PLAYLIST_URL
        videos = playlist_videos()
        print(f"RELEASED contains {len(videos)} distinct videos", flush=True)
        if not args.list_only and args.max_songs is None and len(videos) < RELEASED_MINIMUM_VIDEOS:
            raise RuntimeError(f"Playlist returned fewer than {RELEASED_MINIMUM_VIDEOS} videos; keeping the current rotation")
    if args.max_songs is not None:
        if args.max_songs < 1:
            raise SystemExit("--max-songs must be positive")
        videos = videos[: args.max_songs]
    if args.list_only:
        for index, video in enumerate(videos, 1):
            print(f"{index:02d}. {video['title']} — {video['url']}")
        for item in skipped:
            track = item["track"]
            print(f"SKIP {', '.join(track['artists'])} - {track['title']}: {item['reason']}")
        return 0

    source_ids = [video["id"] for video in videos]
    batch_key = hashlib.sha256("\n".join(source_ids).encode("utf-8")).hexdigest()[:10]
    resumable = find_resumable_report(work_root, batch_key, source_ids, playlist_url, args.retry_failed)
    batch_name = resumable[0] if resumable else f"{today.isoformat()}-{batch_key}"
    staging = work_root / f"staging-{batch_name}"
    staging.mkdir(parents=True, exist_ok=True)
    log_path = work_root / f"run-report-{batch_name}.json"
    report = {
        "playlistUrl": playlist_url,
        "playlistName": playlist_name,
        "startedAt": datetime.now(timezone.utc).isoformat(),
        "sourceCount": len(videos),
        "sourceVideos": videos,
        "unmatchedTracks": skipped,
        "songs": {},
    }
    if resumable:
        previous_ids = resumable[1].get("sourceIds") or []
        report = {**resumable[1], **{key: value for key, value in report.items() if key not in ("songs", "startedAt")}}
        report["songs"] = {video_id: song for video_id, song in resumable[1]["songs"].items() if video_id in source_ids}
        changed = len(set(previous_ids) ^ set(source_ids))
        note = f"; {changed} sources changed since then" if changed else ""
        print(f"Resuming batch {batch_name} with {len(report['songs'])} songs already attempted{note}", flush=True)
    elif log_path.is_file():
        previous = json.loads(log_path.read_text(encoding="utf-8"))
        if previous.get("sourceIds") == source_ids and previous.get("finishedAt"):
            print("This playlist batch already finished today; leaving its result in place.")
            return 0 if previous.get("publishedExcerpts", 0) > 0 else 1
    report["sourceIds"] = source_ids

    downloads_started = 0
    for index, video in enumerate(videos, 1):
        if not should_process_song(report, video["id"]):
            print(f"[{index}/{len(videos)}] Already attempted: {video['title']}", flush=True)
            continue
        if args.max_downloads and downloads_started >= args.max_downloads:
            remaining = sum(should_process_song(report, item["id"]) for item in videos)
            report["pausedAt"] = datetime.now(timezone.utc).isoformat()
            log_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            completed = sum(song.get("status") == "completed" for song in report["songs"].values())
            print(
                f"Reached {args.max_downloads} downloads for this run; {completed} of {len(videos)} songs done, "
                f"{remaining} left. Run the same command tomorrow to continue this batch.",
                flush=True,
            )
            return 0
        if downloads_started and args.pause_max > 0:
            pause = random.uniform(args.pause_min, args.pause_max)
            print(f"Waiting {pause:.0f}s before the next download...", flush=True)
            time.sleep(pause)
        downloads_started += 1
        print(f"[{index}/{len(videos)}] Processing: {video['title']}", flush=True)
        command = [
            sys.executable, str(Path(__file__).with_name("download_youtube.py")),
            "--url", video["url"], "--device", args.device,
            "--work-root", str(work_root), "--output", str(staging),
        ]
        if video.get("artist") and video.get("trackTitle"):
            command += ["--artist", video["artist"], "--title", video["trackTitle"]]
        # UTF-8 output keeps non-Latin song titles from crashing the child
        # scripts on Windows consoles.
        result = subprocess.run(command, check=False, env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        if result.returncode == YOUTUBE_ACCESS_BLOCKED_EXIT_CODE:
            # Leave the batch open and the blocked song unrecorded so a later
            # run, on any day, resumes from this song.
            report["blockedReason"] = "YouTube denied audio access from this machine"
            report["blockedAt"] = datetime.now(timezone.utc).isoformat()
            log_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            print(
                "YouTube denied audio access. Stopping before attempting more songs; existing rotation remains in place. "
                "Run the same command later to resume from this song.",
                flush=True,
            )
            return 1
        report["songs"][video["id"]] = {
            "title": video["title"], "url": video["url"],
            "status": "completed" if result.returncode == 0 else "failed",
            "exitCode": result.returncode,
        }
        log_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    if not enough_sources_processed(report, len(videos)):
        report["finishedAt"] = datetime.now(timezone.utc).isoformat()
        report["publishedExcerpts"] = 0
        log_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"Fewer than {MINIMUM_PROCESSED_SHARE:.0%} of playlist videos processed successfully; keeping the current rotation.")
        return 1

    count = publish(
        staging,
        args.output.expanduser().resolve(),
        len(videos),
        datetime.now(timezone.utc).isoformat(),
        playlist_url=playlist_url,
        playlist_name=playlist_name,
    )
    report["publishedExcerpts"] = count
    report["finishedAt"] = datetime.now(timezone.utc).isoformat()
    log_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if not count:
        print("No excerpts passed. Existing rotation remains in place.")
        return 1
    print(f"Published {count} rotating excerpts from {len(videos)} source videos")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
