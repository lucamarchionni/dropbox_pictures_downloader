#!/usr/bin/env python3
"""
Download photos and videos from Dropbox into local folders grouped by year.

    dest/
      2019/IMG_0001.jpg
      2020/VID_0042.mp4
      unknown/...

Year is taken from, in order:
  1. a date in the filename (Dropbox Camera Uploads names files like
     "2019-05-03 12.34.56.jpg"; also matches IMG_20190503_..., PXL_20190503_...)
  2. the file's client_modified date (the original file date when uploaded)
  3. for photos and videos without a date in the name (DSC0042.JPG,
     MVI_0042.MOV, ...), the EXIF "date taken" (photos) or the recording date
     (MP4/MOV/M4V/3GP videos) is read after download, and the file is moved to
     that year if it differs. Moves are remembered in dest/.dropbox_by_year_moves.jsonl
     so re-runs skip those files instead of downloading them again.

Re-running is safe: files already downloaded with the right size are skipped.

Setup (once):
  pip install dropbox exifread
  1. Go to https://www.dropbox.com/developers/apps -> Create app
     - Scoped access, "Full Dropbox" (or "App folder" if files live there)
  2. Permissions tab: tick files.metadata.read and files.content.read -> Submit
  3. Copy the App key from the Settings tab
  4. python dropbox_by_year.py --app-key YOUR_APP_KEY --login
     (opens an auth URL; paste the code back. A refresh token is saved so
      long downloads never expire.)

Usage:
  python dropbox_by_year.py --src "/Camera Uploads" --dest ~/Pictures/Dropbox
  python dropbox_by_year.py --src "/Photos" --dest D:\\Photos --years 2018 2019
  python dropbox_by_year.py --src "" --dry-run                   # whole Dropbox, just count
  python dropbox_by_year.py --src "/Camera Uploads" --dest ~/Pictures/Dropbox --include-deleted
"""

import argparse
import json
import logging
import os
import re
import struct
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from pathlib import Path

import dropbox
from dropbox.exceptions import ApiError, RateLimitError, InternalServerError
from dropbox.files import DeletedMetadata, FileMetadata

try:
    import exifread
    logging.getLogger("exifread").setLevel(logging.ERROR)  # quiet on odd files
except ImportError:
    exifread = None

MEDIA_EXT = {
    # images
    ".jpg", ".jpeg", ".png", ".heic", ".heif", ".gif", ".bmp", ".tif", ".tiff",
    ".webp", ".dng", ".cr2", ".cr3", ".nef", ".arw", ".orf", ".rw2", ".raf",
    # videos
    ".mp4", ".mov", ".m4v", ".avi", ".mkv", ".3gp", ".mts", ".m2ts", ".wmv",
    ".mpg", ".mpeg", ".webm",
}

# Photo formats whose EXIF "date taken" can be read
EXIF_EXT = {
    ".jpg", ".jpeg", ".png", ".heic", ".heif", ".tif", ".tiff", ".webp",
    ".dng", ".cr2", ".cr3", ".nef", ".arw", ".orf", ".rw2", ".raf",
}

# Video formats (ISO base media / QuickTime) whose recording date can be read
MP4_EXT = {".mp4", ".mov", ".m4v", ".3gp"}

TOKEN_FILE = Path.home() / ".dropbox_by_year_token.json"
MOVES_FILE = ".dropbox_by_year_moves.jsonl"  # in dest: files moved by date taken

# 2019-05-03 / 2019_05_03 / 20190503 at a word-ish boundary, years 1990-2039
DATE_RE = re.compile(r"(?<!\d)((?:19|20)\d{2})[-_.]?(0[1-9]|1[0-2])[-_.]?(0[1-9]|[12]\d|3[01])(?!\d)")


# ---------------------------------------------------------------- auth

def login(app_key: str) -> None:
    flow = dropbox.DropboxOAuth2FlowNoRedirect(
        app_key, use_pkce=True, token_access_type="offline"
    )
    print("1. Open this URL and click Allow:\n\n   " + flow.start() + "\n")
    code = input("2. Paste the authorization code here: ").strip()
    res = flow.finish(code)
    TOKEN_FILE.write_text(json.dumps({"app_key": app_key, "refresh_token": res.refresh_token}))
    os.chmod(TOKEN_FILE, 0o600)
    print(f"Saved refresh token to {TOKEN_FILE}")


def make_client() -> dropbox.Dropbox:
    if not TOKEN_FILE.exists():
        sys.exit("Not logged in. Run once with --app-key YOUR_KEY --login")
    t = json.loads(TOKEN_FILE.read_text())
    dbx = dropbox.Dropbox(
        oauth2_refresh_token=t["refresh_token"], app_key=t["app_key"], timeout=300
    )
    # Team accounts: make the team space root visible
    try:
        root_ns = dbx.users_get_current_account().root_info.root_namespace_id
        dbx = dbx.with_path_root(dropbox.common.PathRoot.root(root_ns))
    except Exception:
        pass
    return dbx


_local = threading.local()

def thread_client() -> dropbox.Dropbox:
    if not hasattr(_local, "dbx"):
        _local.dbx = make_client()
    return _local.dbx


# ---------------------------------------------------------------- helpers

def with_retry(fn, *args, tries=6, **kwargs):
    for attempt in range(tries):
        try:
            return fn(*args, **kwargs)
        except RateLimitError as e:
            time.sleep(e.backoff or 5 * (attempt + 1))
        except (InternalServerError, ConnectionError, OSError) as e:
            if attempt == tries - 1:
                raise
            time.sleep(2 ** attempt)
    return fn(*args, **kwargs)


def year_of(md: FileMetadata):
    """(year, from_name): from_name is False when the year is only a guess
    from the file date, so the EXIF date taken is worth checking."""
    m = DATE_RE.search(md.name)
    if m:
        return m.group(1), True
    if md.client_modified:
        return str(md.client_modified.year), False
    return "unknown", False


def exif_year(path: Path):
    """Year from the photo's EXIF date taken, or None."""
    try:
        with open(path, "rb") as f:
            tags = exifread.process_file(f, details=False, extract_thumbnail=False)
    except Exception:
        return None
    for key in ("EXIF DateTimeOriginal", "EXIF DateTimeDigitized"):
        m = re.match(r"\s*((?:19|20)\d{2})[:\-]", str(tags.get(key, "")))
        if m and int(m.group(1)) <= time.localtime().tm_year:
            return m.group(1)
    return None


def _find_box(f, start: int, end: int, name: bytes):
    """Find an MP4/QuickTime box between start and end; return its payload
    (start, end) offsets, or None. Skips over boxes without reading them."""
    pos = start
    while pos + 8 <= end:
        f.seek(pos)
        size, typ = struct.unpack(">I4s", f.read(8))
        hdr = 8
        if size == 1:  # 64-bit size
            size, hdr = struct.unpack(">Q", f.read(8))[0], 16
        elif size == 0:  # box runs to the end
            size = end - pos
        if size < hdr:
            return None
        if typ == name:
            return pos + hdr, pos + size
        pos += size
    return None


def mp4_year(path: Path):
    """Year from an MP4/MOV video's recording date (moov/mvhd creation time,
    seconds since 1904 in UTC), or None."""
    try:
        with open(path, "rb") as f:
            moov = _find_box(f, 0, os.fstat(f.fileno()).st_size, b"moov")
            mvhd = moov and _find_box(f, *moov, b"mvhd")
            if not mvhd:
                return None
            f.seek(mvhd[0])
            data = f.read(12)
        if data[0] == 1:  # version 1: 64-bit times
            secs = struct.unpack(">Q", data[4:12])[0]
        else:
            secs = struct.unpack(">I", data[4:8])[0]
        if secs == 0:  # not set
            return None
        year = (datetime(1904, 1, 1) + timedelta(seconds=secs)).year
    except (OSError, struct.error, OverflowError, IndexError):
        return None
    return str(year) if 1990 <= year <= time.localtime().tm_year else None


def date_taken_year(path: Path):
    """Year the photo was taken or the video recorded, or None."""
    ext = path.suffix.lower()
    if ext in MP4_EXT:
        return mp4_year(path)
    if ext in EXIF_EXT and exifread is not None:
        return exif_year(path)
    return None


def load_moves(dest: Path) -> dict:
    """Dropbox file id -> path relative to dest, for files moved by date taken."""
    moves, f = {}, dest / MOVES_FILE
    if f.exists():
        for line in f.read_text().splitlines():
            try:
                d = json.loads(line)
                moves[d["id"]] = d["path"]
            except (ValueError, KeyError):
                pass
    return moves


def is_media(name: str) -> bool:
    return Path(name).suffix.lower() in MEDIA_EXT


def list_media(dbx: dropbox.Dropbox, src: str, include_deleted: bool = False):
    """Yield FileMetadata for live media files, and DeletedMetadata for deleted
    ones when include_deleted is set."""
    res = with_retry(dbx.files_list_folder, src, recursive=True, limit=2000,
                     include_deleted=include_deleted)
    while True:
        for e in res.entries:
            if isinstance(e, (FileMetadata, DeletedMetadata)) and is_media(e.name):
                yield e
        if not res.has_more:
            break
        res = with_retry(dbx.files_list_folder_continue, res.cursor)


def last_revision(d: DeletedMetadata):
    """The last saved version of a deleted file (FileMetadata with rev, size and
    date), or None if Dropbox no longer keeps it."""
    try:
        res = with_retry(thread_client().files_list_revisions, d.path_lower, limit=1)
    except ApiError:
        return None
    return res.entries[0] if res.entries else None


def resolve_deleted(deleted: list, workers: int) -> list:
    """Look up the last revision of each deleted file, in parallel."""
    found = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for i, rev in enumerate(pool.map(last_revision, deleted), 1):
            if rev is not None and is_media(rev.name):
                found.append(rev)
            if i % 100 == 0 or i == len(deleted):
                print(f"\r  looked up {i}/{len(deleted)} deleted files", end="", flush=True)
    print()
    return found


def unique_target(folder: Path, md: FileMetadata, taken: set, lock: threading.Lock) -> Path:
    """Same filename from different Dropbox folders -> add a suffix."""
    with lock:
        target = folder / md.name
        stem, suf = target.stem, target.suffix
        n = 1
        while str(target).lower() in taken:
            target = folder / f"{stem}_{n}{suf}"
            n += 1
        taken.add(str(target).lower())
        return target


def download(md: FileMetadata, target: Path, deleted: bool = False) -> str:
    if target.exists() and target.stat().st_size == md.size:
        return "skipped"
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".part")
    source = f"rev:{md.rev}" if deleted else md.id
    try:
        with_retry(thread_client().files_download_to_file, str(tmp), source)
        tmp.replace(target)
    except BaseException:
        tmp.unlink(missing_ok=True)  # don't leave half-downloaded files behind
        raise
    if md.client_modified:  # keep original date on the local file
        ts = md.client_modified.timestamp()
        os.utime(target, (ts, ts))
    return "downloaded"


# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--app-key", help="Dropbox app key (only needed with --login)")
    ap.add_argument("--login", action="store_true", help="authorize this script once")
    ap.add_argument("--src", default="", help='Dropbox folder, e.g. "/Camera Uploads" ("" = whole Dropbox)')
    ap.add_argument("--dest", type=Path, help="local destination folder")
    ap.add_argument("--years", nargs="*", help="only these years, e.g. 2019 2020")
    ap.add_argument("--workers", type=int, default=6, help="parallel downloads (default 6)")
    ap.add_argument("--dry-run", action="store_true", help="list and count, download nothing")
    ap.add_argument("--include-deleted", action="store_true",
                    help="also download deleted files that Dropbox still keeps (last version)")
    ap.add_argument("--no-exif", action="store_true",
                    help="don't move photos and videos to the year they were taken "
                         "(EXIF date taken / video recording date)")
    a = ap.parse_args()

    if a.login:
        if not a.app_key:
            sys.exit("--login needs --app-key")
        login(a.app_key)
        return
    if not a.dest and not a.dry_run:
        sys.exit("--dest is required (unless --dry-run)")

    src = a.src.rstrip("/")
    if src and not src.startswith("/"):
        src = "/" + src

    dest = a.dest.expanduser() if a.dest else None
    moves = load_moves(dest) if dest else {}
    use_exif = not a.no_exif
    date_ext = (EXIF_EXT | MP4_EXT) if exifread else MP4_EXT
    if use_exif and exifread is None:
        print("Note: exifread is not installed, so photo EXIF dates are not used "
              "(pip install exifread).")

    def add(md, is_deleted):
        y, from_name = year_of(md)
        if md.id in moves:  # moved by EXIF date on an earlier run
            y = Path(moves[md.id]).parts[0]
        if not a.years or y in a.years:
            files.append((y, is_deleted, md, from_name))

    dbx = make_client()
    print(f"Listing {src or '/'} ...")
    files, deleted, seen = [], [], 0  # files: (year, is_deleted, metadata, from_name)
    for md in list_media(dbx, src, a.include_deleted):
        seen += 1
        if seen % 1000 == 0:
            print(f"  {seen} media entries found so far")
        if isinstance(md, DeletedMetadata):
            deleted.append(md)
        else:
            add(md, False)

    if deleted:
        print(f"Looking up the last version of {len(deleted)} deleted files ...")
        for md in resolve_deleted(deleted, a.workers):
            add(md, True)

    n_deleted = sum(1 for f in files if f[1])
    per_year = Counter(f[0] for f in files)
    del_per_year = Counter(f[0] for f in files if f[1])
    total_gb = sum(f[2].size for f in files) / 1e9
    print(f"\n{len(files)} files, {total_gb:.1f} GB"
          + (f" (of which {n_deleted} deleted)" if a.include_deleted else ""))
    for y in sorted(per_year):
        extra = f"  ({del_per_year[y]} deleted)" if del_per_year[y] else ""
        print(f"  {y}: {per_year[y]}{extra}")
    if use_exif:
        n_check = sum(1 for f in files if not f[3] and f[2].id not in moves
                      and Path(f[2].name).suffix.lower() in date_ext)
        if n_check:
            print(f"{n_check} photos/videos have no date in their name; their date taken "
                  "is checked after download and may move them to another year.")
    if a.dry_run or not files:
        return

    # Sort by Dropbox path so same-name files get the same _1, _2 suffix on every
    # run; live files first, so --include-deleted never renames them
    files.sort(key=lambda f: (f[0], f[1], f[2].path_lower))
    taken, lock = set(), threading.Lock()
    taken.update(str(dest / rel).lower() for rel in moves.values())
    jobs = []
    for y, d, md, from_name in files:
        if md.id in moves:
            tgt, check = dest / moves[md.id], False
        else:
            tgt = unique_target(dest / y, md, taken, lock)
            check = (use_exif and not from_name
                     and Path(md.name).suffix.lower() in date_ext)
        jobs.append((md, d, tgt, y, check))

    def move_to_year(md, tgt, year):
        """Move a downloaded file into another year folder and remember it."""
        with lock:
            new = dest / year / md.name
            n = 1
            while str(new).lower() in taken or new.exists():
                new = dest / year / f"{Path(md.name).stem}_{n}{Path(md.name).suffix}"
                n += 1
            taken.add(str(new).lower())
            new.parent.mkdir(parents=True, exist_ok=True)
            tgt.replace(new)
            rel = new.relative_to(dest).as_posix()
            with open(dest / MOVES_FILE, "a") as f:
                f.write(json.dumps({"id": md.id, "path": rel}) + "\n")

    def process(md, tgt, d, y, check):
        result = download(md, tgt, d)
        if check:
            ey = date_taken_year(tgt)
            if ey and ey != y:
                move_to_year(md, tgt, ey)
                return result, True
        return result, False

    stats, failed = Counter(), []
    done_bytes, t0 = 0, time.time()
    with ThreadPoolExecutor(max_workers=a.workers) as pool:
        futs = {pool.submit(process, md, tgt, d, y, check): (md, tgt)
                for md, d, tgt, y, check in jobs}
        for i, f in enumerate(as_completed(futs), 1):
            md, tgt = futs[f]
            try:
                result, moved = f.result()
                stats[result] += 1
                if moved:
                    stats["moved by date taken"] += 1
                done_bytes += md.size
            except (ApiError, Exception) as e:
                stats["failed"] += 1
                failed.append(f"{md.path_display}\t{e}")
            if i % 25 == 0 or i == len(jobs):
                mbps = done_bytes / 1e6 / max(time.time() - t0, 1)
                print(f"\r[{i}/{len(jobs)}] {dict(stats)}  {done_bytes/1e9:.1f} GB  {mbps:.1f} MB/s", end="", flush=True)

    print()
    if failed:
        dest.mkdir(parents=True, exist_ok=True)
        log = dest / "failed.txt"
        log.write_text("\n".join(failed))
        print(f"{len(failed)} failures logged to {log}; re-run to retry them.")


if __name__ == "__main__":
    main()
