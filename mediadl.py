#!/usr/bin/env python3
"""
mediadl.py — Unified media downloader

- spotify + yt subcommands
- multiple URLs per invocation, batch files, de-duplication
- dry-run
- archive (yt-dlp) + metadata history
- safe Ctrl+C (first press stops gracefully, second forces exit)
- per-playlist subfolders with index prefixes (01 - title)
- folder structure: Artist/Album or Channel/Date (Channel/Playlist for playlists)
- smart retries: permanent errors (private/removed videos) are never retried,
  and a finished playlist with skipped entries counts as success
"""

from __future__ import annotations

import argparse
import json
import logging
import shutil
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

# ────────────────────────────── Constants ──────────────────────────────

PROG_NAME = "mediadl.py"
VERSION = "2.5.0"

XDG_CONFIG_HOME = Path.home() / ".config"
XDG_DATA_HOME = Path.home() / ".local" / "share"

# Directory names kept as-is so existing configs/archives keep working.
CONFIG_DIR = XDG_CONFIG_HOME / PROG_NAME
DATA_DIR = XDG_DATA_HOME / PROG_NAME
CONFIG_FILE = CONFIG_DIR / "config.json"
ARCHIVE_FILE = DATA_DIR / "archive.txt"  # yt-dlp --download-archive only
METADATA_DB = DATA_DIR / "downloads.json"

LOG_FORMAT = "%(asctime)s [%(levelname)s] %(message)s"
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"

REQUIRED_TOOLS = {"spotify": "spotdl", "yt": "yt-dlp"}

# Prefer mp4/m4a first (fast merge, no re-encode, broad compatibility),
# fall back to whatever's best overall if mp4/m4a isn't available.
QUALITY_PRESETS = {
    "best": "bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo*+bestaudio/best",
    "4k": "bestvideo[height<=2160][ext=mp4]+bestaudio[ext=m4a]/"
    "bestvideo[height<=2160]+bestaudio/best[height<=2160]",
    "1080p": "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/"
    "bestvideo[height<=1080]+bestaudio/best[height<=1080]",
    "720p": "bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/"
    "bestvideo[height<=720]+bestaudio/best[height<=720]",
    "480p": "bestvideo[height<=480][ext=mp4]+bestaudio[ext=m4a]/"
    "bestvideo[height<=480]+bestaudio/best[height<=480]",
    "worst": "worstvideo*+worstaudio/worst",
}

# yt-dlp prints this when it reaches the end of a playlist, even if it
# skipped entries and is going to exit with code 1.
PLAYLIST_DONE_MARKER = "[download] Finished downloading playlist:"

# yt-dlp error text that will never succeed on retry. Matched case-insensitively.
PERMANENT_ERROR_PATTERNS = (
    "private video",
    "video unavailable",
    "this video is unavailable",
    "this video is not available",
    "no longer available",
    "has been removed",
    "has been terminated",
    "account associated with this video",
    "members-only",
    "join this channel",
    "not available in your country",
    "who has blocked it",
    "copyright",
    "confirm your age",
    "age-restricted",
    "this live event will begin",
    "premieres in",
)

logger = logging.getLogger(PROG_NAME)

# ────────────────────────────── Exceptions ──────────────────────────────


class DependencyError(RuntimeError):
    """Missing external dependency."""


class ConfigError(RuntimeError):
    """Invalid configuration."""


class Cancelled(RuntimeError):
    """Raised when the user requested a stop."""


class PermanentDownloadError(RuntimeError):
    """The download failed in a way that retrying cannot fix."""


# ────────────────────────────── Data Models ──────────────────────────────


@dataclass
class DownloadMetadata:
    """Metadata describing a completed download."""

    url: str
    identifier: str
    task_type: str
    download_time: str
    output_dir: str
    files: List[str]


@dataclass
class Config:
    """Application configuration."""

    default_music_dir: Path = Path.home() / "Music"
    default_video_dir: Path = Path.home() / "Videos"
    default_workers: int = 4

    # spotdl uses {placeholders}, not yt-dlp style %(...)s
    spotify_template: str = "{artist}/{album}/{track-number} - {title}.{output-ext}"
    # yt-dlp templates
    yt_template: str = (
        "%(uploader,channel)s/%(upload_date>%Y-%m-%d)s/%(title)s [%(id)s].%(ext)s"
    )
    yt_playlist_template: str = (
        "%(uploader,channel)s/%(playlist_title)s/"
        "%(playlist_index)02d - %(title)s [%(id)s].%(ext)s"
    )

    embed_thumbnails: bool = True
    use_archive: bool = True
    max_retries: int = 3
    retry_delay: int = 5

    @classmethod
    def load(cls) -> "Config":
        """Load configuration from disk."""
        if not CONFIG_FILE.exists():
            return cls()
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            raw = json.load(f)
        cfg = cls()
        for k, v in raw.items():
            if not hasattr(cfg, k):
                continue
            current = getattr(cfg, k)
            try:
                if isinstance(current, Path):
                    val = Path(v).expanduser()
                elif isinstance(current, bool):
                    # bool("false") is True in Python, so parse strings by hand
                    # in case someone hand-edits the config with quoted values.
                    if isinstance(v, str):
                        val = v.strip().lower() in ("1", "true", "yes", "on")
                    else:
                        val = bool(v)
                elif isinstance(current, int):
                    val = int(v)
                elif isinstance(current, str):
                    val = str(v)
                else:
                    val = v
            except (TypeError, ValueError) as exc:
                raise ConfigError(
                    f"Invalid value for '{k}' in {CONFIG_FILE}: {v!r}"
                ) from exc
            setattr(cfg, k, val)
        return cfg

    def save(self) -> None:
        """Save configuration to disk."""
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(
                {
                    k: str(v) if isinstance(v, Path) else v
                    for k, v in self.__dict__.items()
                },
                f,
                indent=2,
            )


@dataclass
class DownloadTask:
    """Single download task."""

    url: str
    task_type: str
    output_dir: Path
    options: Dict[str, Any] = field(default_factory=dict)


@dataclass
class RunResult:
    """Outcome of a single subprocess run."""

    returncode: int
    errors: List[str]
    playlist_finished: bool


# ────────────────────────────── Helpers ──────────────────────────────


def is_permanent_error(line: str) -> bool:
    """True if a yt-dlp ERROR line describes something retrying can't fix."""
    low = line.lower()
    return any(p in low for p in PERMANENT_ERROR_PATTERNS)


def looks_like_playlist(url: str) -> bool:
    """True for pure playlist URLs (youtube.com/playlist?list=...)."""
    return "/playlist?" in url or url.rstrip("/").endswith("/playlist")


# ────────────────────────────── Downloader ──────────────────────────────


class MediaDownloader:
    """Unified Spotify / YouTube downloader."""

    def __init__(self, config: Config, dry_run: bool, verbose: bool):
        self.config = config
        self.dry_run = dry_run
        self.verbose = verbose
        self.stop_event = threading.Event()
        self._procs: Set[subprocess.Popen] = set()
        self._procs_lock = threading.Lock()

    # ───── Stop handling ─────

    def request_stop(self) -> None:
        """Signal all workers to stop and terminate running subprocesses."""
        self.stop_event.set()
        with self._procs_lock:
            for proc in list(self._procs):
                if proc.poll() is None:
                    proc.terminate()

    def _check_stop(self) -> None:
        if self.stop_event.is_set():
            raise Cancelled("Cancelled (stop requested)")

    # ───── Utility ─────

    def _record_metadata(self, task: DownloadTask) -> None:
        """Append a completed-download record to the metadata DB."""
        record = DownloadMetadata(
            url=task.url,
            identifier=task.url,
            task_type=task.task_type,
            download_time=time.strftime(DATE_FORMAT),
            output_dir=str(task.output_dir),
            files=[],
        )
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        history: List[Dict[str, Any]] = []
        if METADATA_DB.exists():
            try:
                with open(METADATA_DB, "r", encoding="utf-8") as f:
                    history = json.load(f)
            except (json.JSONDecodeError, OSError):
                logger.warning("Could not read %s, starting fresh", METADATA_DB)
        history.append(record.__dict__)
        # Write to a temp file then rename so a crash can't corrupt the history.
        tmp = METADATA_DB.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(history, f, indent=2)
        tmp.replace(METADATA_DB)

    @staticmethod
    def _ensure_tool(name: str) -> None:
        """Verify required tool is installed."""
        if not shutil.which(name):
            raise DependencyError(f"Required tool '{name}' not found")

    # ───── Subprocess execution ─────

    def _run_once(self, cmd: List[str]) -> RunResult:
        """Run a command once, streaming its output live."""
        if self.verbose:
            logger.info("Running: %s", " ".join(cmd))

        errors: List[str] = []
        playlist_finished = False

        proc = subprocess.Popen(  # pylint: disable=consider-using-with
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        with self._procs_lock:
            self._procs.add(proc)
        try:
            if self.stop_event.is_set():  # stop arrived between checks
                proc.terminate()
            assert proc.stdout is not None
            for line in proc.stdout:
                print(line, end="", flush=True)
                if line.startswith("ERROR:"):
                    errors.append(line.strip())
                elif PLAYLIST_DONE_MARKER in line:
                    playlist_finished = True
            proc.wait()
        finally:
            with self._procs_lock:
                self._procs.discard(proc)

        return RunResult(proc.returncode, errors, playlist_finished)

    def _run_with_retry(
        self,
        cmd: List[str],
        max_retries: int = 0,
        allow_partial_playlist: bool = False,
    ) -> None:
        """Run a command with retries.

        - Exit code 0 -> success.
        - Playlist that ran to the end where every error is permanent
          (private / removed / blocked videos) -> success, entries skipped.
        - Single download whose errors are all permanent -> fail immediately.
        - Anything else -> retry. Re-running a playlist is cheap because
          already-downloaded items are skipped (archive / --no-overwrites).
        """
        max_retries = max(1, max_retries or self.config.max_retries)

        for attempt in range(1, max_retries + 1):
            self._check_stop()
            result = self._run_once(cmd)
            if result.returncode == 0:
                return
            self._check_stop()

            permanent = [e for e in result.errors if is_permanent_error(e)]
            transient = [e for e in result.errors if not is_permanent_error(e)]

            if allow_partial_playlist and result.playlist_finished:
                if not transient:
                    logger.warning(
                        "Playlist completed; %d unavailable entr%s skipped.",
                        len(permanent),
                        "y" if len(permanent) == 1 else "ies",
                    )
                    return
                if attempt == max_retries:
                    logger.warning(
                        "Playlist finished but %d entr%s still failing after "
                        "%d attempts; skipped. Re-run later to retry them.",
                        len(transient),
                        "y" if len(transient) == 1 else "ies",
                        max_retries,
                    )
                    for err in transient:
                        logger.warning("  %s", err)
                    return
            elif result.errors and not transient:
                # Not a playlist: nothing to gain from retrying.
                raise PermanentDownloadError(permanent[0])

            if attempt < max_retries:
                logger.warning(
                    "Download failed (attempt %d/%d), retrying in %ds...",
                    attempt,
                    max_retries,
                    self.config.retry_delay,
                )
                # Interruptible sleep: returns early if a stop is requested.
                self.stop_event.wait(self.config.retry_delay)
            else:
                logger.error("Download failed after %d attempts", max_retries)
                raise subprocess.CalledProcessError(result.returncode, cmd)

    # ───── Spotify ─────

    def download_spotify(self, task: DownloadTask) -> None:
        """Download from Spotify using spotdl."""
        if not self.dry_run:
            self._ensure_tool(REQUIRED_TOOLS["spotify"])

        template_str = self.config.spotify_template
        if "%(" in template_str:
            # Old yt-dlp style template (from an earlier version's config).
            default = Config().spotify_template
            logger.warning(
                "spotify_template uses yt-dlp syntax, which spotdl ignores; "
                "using %r instead. Update your config.",
                default,
            )
            template_str = default

        # spotdl skips files that already exist by default, so no archive needed.
        cmd = [
            "spotdl",
            "download",
            task.url,
            "--output",
            str(task.output_dir / template_str),
        ]

        if self.dry_run:
            print("[DRY-RUN]", " ".join(cmd))
            return

        self._run_with_retry(cmd)

    # ───── YouTube ─────

    def download_yt(self, task: DownloadTask) -> None:
        """Download from YouTube using yt-dlp."""
        if not self.dry_run:
            self._ensure_tool(REQUIRED_TOOLS["yt"])

        audio_only = task.options.get("audio_only", False)
        playlist = task.options.get("playlist", False)
        quality = task.options.get("quality", "best")

        template = str(
            task.output_dir
            / (
                self.config.yt_playlist_template
                if playlist
                else self.config.yt_template
            )
        )

        cmd = [
            "yt-dlp",
            "--no-overwrites",
            "--continue",
            "--newline",
            "--ignore-errors",
            "-o",
            template,
            "--yes-playlist" if playlist else "--no-playlist",
            "--embed-metadata",
        ]

        if self.config.embed_thumbnails:
            cmd.extend(["--embed-thumbnail", "--convert-thumbnails", "jpg"])

        if audio_only:
            if quality != "best":
                logger.warning(
                    "--quality %r has no effect with --audio-only; ignoring", quality
                )
            cmd.extend(
                [
                    "-x",
                    "--audio-format",
                    "mp3",
                    "--audio-quality",
                    "0",
                    "--parse-metadata",
                    "%(uploader)s:%(meta_artist)s",
                ]
            )
        else:
            # Resolve preset name to a format string, or pass a raw one through.
            cmd.extend(
                [
                    "-f",
                    QUALITY_PRESETS.get(quality, quality),
                    "--merge-output-format",
                    "mp4",
                ]
            )

        if self.config.use_archive:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            ARCHIVE_FILE.touch(exist_ok=True)
            cmd.extend(["--download-archive", str(ARCHIVE_FILE)])

        # Cookies support for restricted content
        cookies_file = CONFIG_DIR / "cookies.txt"
        if cookies_file.exists():
            cmd.extend(["--cookies", str(cookies_file)])

        cmd.append(task.url)

        if self.dry_run:
            print("[DRY-RUN]", " ".join(cmd))
            return

        self._run_with_retry(cmd, allow_partial_playlist=playlist)

    # ───── Batch Processor ─────

    def _run_task(self, task: DownloadTask) -> None:
        """Worker entry point (checks for stop before starting)."""
        self._check_stop()
        if task.task_type == "spotify":
            self.download_spotify(task)
        else:
            self.download_yt(task)

    def process(self, tasks: List[DownloadTask], workers: int) -> int:
        """Process download tasks with a thread pool. Returns the failure count."""
        if not tasks:
            logger.warning("No tasks to process")
            return 0

        workers = max(1, workers)
        logger.info("Processing %d task(s) with %d worker(s)", len(tasks), workers)

        if workers > 1 and any(t.task_type == "spotify" for t in tasks):
            logger.warning(
                "Running multiple spotdl processes in parallel (--workers %d) can "
                "trigger Spotify/YouTube rate limiting; consider -w 1 for spotify "
                "batches if you see failures.",
                workers,
            )

        completed = failed = cancelled = 0

        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(self._run_task, t): t for t in tasks}
            for future in as_completed(futures):
                task = futures[future]
                try:
                    future.result()
                except Cancelled:
                    cancelled += 1
                except PermanentDownloadError as exc:
                    failed += 1
                    logger.error("Failed (not retryable): %s - %s", task.url, exc)
                except Exception as exc:  # pylint: disable=broad-exception-caught
                    failed += 1
                    logger.error("Failed: %s - %s", task.url, exc)
                else:
                    completed += 1
                    logger.info("Completed: %s", task.url)
                    if not self.dry_run:
                        self._record_metadata(task)

        summary = f"Done: {completed} succeeded, {failed} failed"
        if cancelled:
            summary += f", {cancelled} cancelled"
        logger.info(summary)
        return failed


# ────────────────────────────── CLI ──────────────────────────────


def build_parser() -> argparse.ArgumentParser:
    """Build argument parser."""
    parser = argparse.ArgumentParser(
        prog=PROG_NAME, description="Unified media downloader"
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Verbose output")
    parser.add_argument("--version", action="version", version=f"{PROG_NAME} {VERSION}")

    sub = parser.add_subparsers(dest="command", required=True)

    # Spotify subcommand
    spotify_parser = sub.add_parser("spotify", help="Download from Spotify")
    spotify_parser.add_argument("urls", nargs="*", help="Spotify URLs")
    spotify_parser.add_argument(
        "-b", "--batch", help="File containing URLs (one per line)"
    )
    spotify_parser.add_argument(
        "-n", "--dry-run", action="store_true", help="Show what would be done"
    )
    spotify_parser.add_argument(
        "-w", "--workers", type=int, help="Number of parallel downloads"
    )

    # YouTube subcommand
    yt_parser = sub.add_parser("yt", help="Download from YouTube")
    yt_parser.add_argument("urls", nargs="*", help="YouTube URLs")
    yt_parser.add_argument("-b", "--batch", help="File containing URLs (one per line)")
    yt_parser.add_argument(
        "-a", "--audio-only", action="store_true", help="Extract audio only"
    )
    yt_parser.add_argument(
        "-p",
        "--playlist",
        action="store_true",
        help="Download entire playlist (auto-enabled for /playlist URLs)",
    )
    yt_parser.add_argument(
        "-q",
        "--quality",
        default="best",
        help=(
            "Video quality: "
            + ", ".join(QUALITY_PRESETS)
            + ", or a raw yt-dlp format string (default: best)"
        ),
    )
    yt_parser.add_argument(
        "--list-formats",
        action="store_true",
        help="List available formats for each URL and exit (no download)",
    )
    yt_parser.add_argument(
        "-n", "--dry-run", action="store_true", help="Show what would be done"
    )
    yt_parser.add_argument(
        "-w", "--workers", type=int, help="Number of parallel downloads"
    )

    # Config subcommand
    cfg_parser = sub.add_parser("config", help="Manage configuration")
    cfg_parser.add_argument(
        "--show", action="store_true", help="Show current configuration"
    )
    cfg_parser.add_argument(
        "--init",
        action="store_true",
        help="Write the default configuration file",
    )

    return parser


def collect_urls(args: argparse.Namespace) -> List[str]:
    """Gather URLs from the command line and batch file, de-duplicated in order."""
    urls = list(args.urls or [])
    if getattr(args, "batch", None):
        with open(args.batch, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#"):
                    urls.append(line)
    return list(dict.fromkeys(urls))


# ────────────────────────────── Main ──────────────────────────────


def main(argv: Optional[List[str]] = None) -> int:
    """Main entry point."""
    args = build_parser().parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format=LOG_FORMAT,
        datefmt=DATE_FORMAT,
    )

    try:
        config = Config.load()
    except (ConfigError, json.JSONDecodeError) as exc:
        logger.error("Could not load config: %s", exc)
        return 1

    if args.command == "config":
        if args.init:
            config.save()
            logger.info("Configuration saved to %s", CONFIG_FILE)
            return 0
        # --show, or no flag at all
        print(json.dumps(config.__dict__, indent=2, default=str))
        return 0

    dry_run = getattr(args, "dry_run", False)
    downloader = MediaDownloader(config, dry_run=dry_run, verbose=args.verbose)

    def sigint_handler(_signum: int, _frame: Any) -> None:
        """First Ctrl+C stops gracefully; second one aborts immediately."""
        if downloader.stop_event.is_set():
            raise KeyboardInterrupt
        logger.warning("Ctrl+C received, stopping… (press again to force quit)")
        downloader.request_stop()

    signal.signal(signal.SIGINT, sigint_handler)

    # Collect URLs
    try:
        urls = collect_urls(args)
    except FileNotFoundError:
        logger.error("Batch file not found: %s", args.batch)
        return 1

    if not urls:
        logger.error("No URLs provided")
        return 1

    # Fail fast on missing tools
    if not dry_run or getattr(args, "list_formats", False):
        try:
            MediaDownloader._ensure_tool(REQUIRED_TOOLS[args.command])
        except DependencyError as exc:
            logger.error("%s", exc)
            return 1
    if args.command == "yt" and not shutil.which("ffmpeg"):
        logger.warning(
            "ffmpeg not found: merging, audio extraction and thumbnail "
            "embedding will fail"
        )

    if args.command == "yt" and getattr(args, "list_formats", False):
        for url in urls:
            print(f"\n=== {url} ===")
            subprocess.run(["yt-dlp", "-F", url], check=False)
        return 0

    # Build tasks
    tasks: List[DownloadTask] = []
    for url in urls:
        opts: Dict[str, Any] = {}
        if args.command == "yt":
            playlist = args.playlist or looks_like_playlist(url)
            if playlist and not args.playlist:
                logger.info("Playlist URL detected, enabling playlist mode: %s", url)
            opts["audio_only"] = args.audio_only
            opts["playlist"] = playlist
            opts["quality"] = args.quality

        is_music = args.command == "spotify" or (
            args.command == "yt" and args.audio_only
        )
        out = config.default_music_dir if is_music else config.default_video_dir
        tasks.append(
            DownloadTask(url=url, task_type=args.command, output_dir=out, options=opts)
        )

    workers = getattr(args, "workers", None) or config.default_workers

    try:
        failed = downloader.process(tasks, workers)
        if downloader.stop_event.is_set():
            return 130
        return 1 if failed else 0
    except KeyboardInterrupt:
        downloader.request_stop()
        logger.info("Interrupted by user")
        return 130
    except Exception as exc:  # pylint: disable=broad-exception-caught
        logger.error("Fatal error: %s", exc)
        if args.verbose:
            import traceback  # pylint: disable=import-outside-toplevel

            traceback.print_exc()
        return 1


if __name__ == "__main__":
    sys.exit(main())
