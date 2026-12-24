#!/usr/bin/env python3
"""
Download Organizer: Auto-organize downloads by file type.

Standard library only. Optional overrides go in ~/.download_organizer_config.json.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import signal
import sys
import threading
import time
from dataclasses import dataclass
from logging.handlers import RotatingFileHandler
from pathlib import Path

CONFIG_PATH = Path.home() / ".download_organizer_config.json"

DEFAULT_EXTENSIONS = {
    "Pictures": "jpg jpeg png gif bmp webp avif svg ico tiff heic heif raw cr2 nef orf arw dng",
    "Videos": "mp4 mkv mov avi webm flv m4v mpg mpeg wmv mts m2ts 3gp 3g2 ogv dv",
    "Documents": "pdf docx doc txt md odt rtf epub mobi tex xlsx xls csv pptx ppt ods odp json yaml yml",
    "Archives": "zip tar gz 7z rar xz bz2 tgz tar.gz tar.xz tar.bz2 tar.zst cbz cbr lz lz4 zst",
    "Music": "mp3 wav flac ogg m4a aac wma opus aiff mid midi alac",
    "Code": "py cpp c h hpp js ts tsx jsx html css sh rb go rs java php toml ini lua kt dart scala",
    "Diffs": "diff patch",
    "Bin": "bin o obj so a dylib dll pyd wasm",
    "Applications": "deb rpm exe msi pkg appimage flatpak snap apk jar xpi whl nupkg rpmnew dmg",
    "Img": "iso img vdi vmdk qcow2 vhd qcow vhdx",
}

DEFAULT_TEMP_EXTENSIONS = (
    ".part .crdownload .tmp .download .!qb .aria2 .qldkpe .opdownload"
).split()

DEFAULT_LOG = (
    Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    / "download_organizer.log"
)

logger = logging.getLogger("DownloadOrganizer")


class ConfigError(Exception):
    """The config file exists but cannot be used."""


@dataclass(frozen=True)
class Config:
    downloads: Path
    dirs: dict[str, Path]
    extensions: dict[str, str]  # extension -> category
    temp_extensions: frozenset[str]
    log_file: Path
    quiet_seconds: float
    scan_interval: float


def _path(value: str) -> Path:
    path = Path(os.path.expandvars(value)).expanduser()
    if not path.is_absolute():
        raise ConfigError(f"paths must be absolute or start with ~: {value!r}")
    return path


def _strings(value: object) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ConfigError(f"expected a list of strings, got {value!r}")
    return value


def load_config(path: Path = CONFIG_PATH) -> Config:
    """Build a fresh config: defaults, overridden by the JSON file if present."""
    try:
        try:
            raw = json.loads(path.read_text(encoding="utf-8-sig"))
        except FileNotFoundError:
            raw = {}

        dirs = {name: f"~/{name}" for name in [*DEFAULT_EXTENSIONS, "Other"]}
        dirs.update(raw.get("dirs", {}))

        categories: dict[str, list[str]] = {
            k: v.split() for k, v in DEFAULT_EXTENSIONS.items()
        }
        custom = {k: _strings(v) for k, v in raw.get("extensions", {}).items()}
        categories.update(custom)

        # Later entries win, so your own lists override the defaults.
        order = [c for c in categories if c not in custom] + list(custom)
        extensions = {
            ext.lower().lstrip("."): category
            for category in order
            for ext in categories[category]
        }
        for category in categories:
            dirs.setdefault(category, f"~/{category}")

        temp = _strings(raw.get("temp_extensions", DEFAULT_TEMP_EXTENSIONS))
        quiet = float(raw.get("quiet_seconds", 10))
        interval = float(raw.get("scan_interval", 5))
        if quiet < 0 or interval <= 0:
            raise ConfigError("quiet_seconds must be >= 0 and scan_interval > 0")

        return Config(
            downloads=_path(raw.get("downloads_dir", "~/Downloads")),
            dirs={k: _path(v) for k, v in dirs.items()},
            extensions=extensions,
            temp_extensions=frozenset("." + t.lower().lstrip(".") for t in temp),
            log_file=_path(raw.get("log_file", str(DEFAULT_LOG))),
            quiet_seconds=quiet,
            scan_interval=interval,
        )
    except (OSError, ValueError, TypeError, AttributeError) as e:
        raise ConfigError(f"{path}: {e}") from e


def setup_logging(log_file: Path) -> None:
    logger.setLevel(logging.INFO)
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()

    handlers: list[logging.Handler] = [logging.StreamHandler()]
    error = None
    try:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(
            RotatingFileHandler(
                log_file, maxBytes=1_000_000, backupCount=3, encoding="utf-8"
            )
        )
    except OSError as e:
        error = e

    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    for handler in handlers:
        handler.setFormatter(formatter)
        logger.addHandler(handler)
    if error:
        logger.warning("Cannot write log file %s: %s", log_file, error)


def split_name(name: str, config: Config) -> tuple[str, str]:
    """Split into (stem, suffix), keeping compound suffixes like .tar.gz whole."""
    lower = name.lower()
    for ext in sorted(config.extensions, key=len, reverse=True):
        if "." in ext and lower.endswith("." + ext):
            cut = len(name) - len(ext) - 1
            if cut > 0:
                return name[:cut], name[cut:]
    path = Path(name)
    return path.stem, path.suffix


def get_category(file: Path, config: Config) -> str:
    suffix = split_name(file.name, config)[1]
    return config.extensions.get(suffix.lower().lstrip("."), "Other")


def is_ignored(file: Path, config: Config) -> bool:
    """Hidden files, Office lock files, partial downloads, links, non-files."""
    if file.name.startswith((".", "~$")):
        return True
    if file.suffix.lower() in config.temp_extensions:
        return True
    return file.is_symlink() or not file.is_file()


def is_ready(file: Path, names: set[str], config: Config) -> bool:
    """True if the file is non-empty, has no partial sibling and has settled."""
    # Firefox and aria2 keep "name.part" / "name.aria2" next to "name".
    lower = file.name.lower()
    if any(lower + temp in names for temp in config.temp_extensions):
        return False
    st = file.stat()
    changed = max(st.st_mtime, st.st_ctime)
    return st.st_size > 0 and time.time() - changed >= config.quiet_seconds


def candidates(target_dir: Path, name: str, config: Config):
    """Yield target paths: name, name_1, name_2, ..."""
    yield target_dir / name
    stem, suffix = split_name(name, config)
    counter = 1
    while True:
        yield target_dir / f"{stem}_{counter}{suffix}"
        counter += 1


def transfer(source: Path, target: Path) -> None:
    """Move source to target, raising FileExistsError instead of overwriting."""
    try:
        os.link(source, target)  # instant, and never replaces a file
    except FileExistsError:
        raise
    except OSError:
        pass  # other drive, or no hard link support: copy instead
    else:
        try:
            source.unlink()
        except OSError:
            target.unlink()
            raise
        return

    before = source.stat()
    with open(source, "rb") as src, open(target, "xb") as dst:
        try:
            shutil.copyfileobj(src, dst, 1024 * 1024)
            dst.flush()
            os.fsync(dst.fileno())
        except BaseException:
            dst.close()
            target.unlink()
            raise
    try:
        try:
            shutil.copystat(source, target)
        except OSError:
            pass  # some filesystems reject metadata
        after = source.stat()
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise OSError("file changed while being copied")
        source.unlink()
    except BaseException:
        target.unlink()
        raise


def move_file(file: Path, config: Config, dry_run: bool = False) -> Path | None:
    """Move one file into its category folder. Returns the destination."""
    category = get_category(file, config)
    target_dir = config.dirs.get(category) or config.dirs["Other"]

    if target_dir.resolve() == file.parent.resolve():
        return None  # this category is configured to stay where it is

    if not dry_run:
        target_dir.mkdir(parents=True, exist_ok=True)

    for target in candidates(target_dir, file.name, config):
        if os.path.lexists(target):
            continue
        if not dry_run:
            try:
                transfer(file, target)
            except FileExistsError:
                continue
        verb = "Would move" if dry_run else "Moved"
        logger.info("%s %s -> %s", verb, file.name, target)
        return target


def sweep(
    config: Config,
    dry_run: bool = False,
    reported: set | None = None,
    stop: threading.Event | None = None,
) -> tuple[int, int]:
    """Process the downloads folder once. Returns (moved, not ready or failed)."""
    reported = set() if reported is None else reported
    files = sorted(config.downloads.iterdir())
    names = {f.name.lower() for f in files}
    moved = waiting = 0

    for file in files:
        if stop is not None and stop.is_set():
            break
        try:
            if is_ignored(file, config):
                continue
            if not is_ready(file, names, config):
                waiting += 1
                continue
            if dry_run and file in reported:
                continue
            if move_file(file, config, dry_run):
                moved += 1
                if dry_run:
                    reported.add(file)
        except OSError as e:
            waiting += 1
            if file not in reported:  # log each stuck file once
                logger.error("Failed to move %s: %s", file.name, e)
                reported.add(file)

    reported.intersection_update(files)
    return moved, waiting


def watch(config: Config, dry_run: bool) -> None:
    """Rescan until stopped, reloading the config on each pass."""
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())  # finish the current file first

    logger.info("Watching %s", config.downloads)
    reported: set = set()
    last_error = None

    while not stop.is_set():
        try:
            new = load_config()
            if new.log_file != config.log_file:
                setup_logging(new.log_file)
            if new != config:
                logger.info("Configuration reloaded; watching %s", new.downloads)
                reported.clear()
                config = new
            sweep(config, dry_run, reported, stop)
            last_error = None
        except (ConfigError, OSError) as e:
            if str(e) != last_error:  # keep the last good config and carry on
                logger.error("%s", e)
                last_error = str(e)
        stop.wait(config.scan_interval)

    logger.info("Stopped")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Download Organizer: Auto-organize downloads by file type."
    )
    parser.add_argument(
        "-o", "--organize", action="store_true", help="organize existing files once"
    )
    parser.add_argument(
        "-d", "--daemon", action="store_true", help="keep watching for new files"
    )
    parser.add_argument(
        "-n", "--dry-run", action="store_true", help="show moves without making them"
    )
    args = parser.parse_args()

    if not args.organize and not args.daemon:
        parser.print_help()
        return 0

    try:
        config = load_config()
    except ConfigError as e:
        print(f"Config error: {e}", file=sys.stderr)
        return 1

    setup_logging(config.log_file)
    if not config.downloads.is_dir():
        logger.error("Downloads directory does not exist: %s", config.downloads)
        return 1

    if args.organize:
        moved, waiting = sweep(config, args.dry_run)
        logger.info(
            "%s %d file(s); %d not ready or failed",
            "Would move" if args.dry_run else "Moved",
            moved,
            waiting,
        )

    if args.daemon:
        watch(config, args.dry_run)

    return 0


if __name__ == "__main__":
    sys.exit(main())
