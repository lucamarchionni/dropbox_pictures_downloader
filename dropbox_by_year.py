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

Re-running is safe: files already downloaded with the right size are skipped.

Setup (once):
  pip install dropbox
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
  python dropbox_by_year.py --src "" --dest ./out --dry-run      # whole Dropbox, just count
"""

import argparse
import json
import os
import re
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import dropbox
from dropbox.exceptions import ApiError, RateLimitError, InternalServerError
from dropbox.files import FileMetadata

MEDIA_EXT = {
    # images
    ".jpg", ".jpeg", ".png", ".heic", ".heif", ".gif", ".bmp", ".tif", ".tiff",
    ".webp", ".dng", ".cr2", ".cr3", ".nef", ".arw", ".orf", ".rw2", ".raf",
    # videos
    ".mp4", ".mov", ".m4v", ".avi", ".mkv", ".3gp", ".mts", ".m2ts", ".wmv",
    ".mpg", ".mpeg", ".webm",
}

TOKEN_FILE = Path.home() / ".dropbox_by_year_token.json"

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


def year_of(md: FileMetadata) -> str:
    m = DATE_RE.search(md.name)
    if m:
        return m.group(1)
    if md.client_modified:
        return str(md.client_modified.year)
    return "unknown"


def list_media(dbx: dropbox.Dropbox, src: str):
    res = with_retry(dbx.files_list_folder, src, recursive=True, limit=2000)
    while True:
        for e in res.entries:
            if isinstance(e, FileMetadata) and Path(e.name).suffix.lower() in MEDIA_EXT:
                yield e
        if not res.has_more:
            break
        res = with_retry(dbx.files_list_folder_continue, res.cursor)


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


def download(md: FileMetadata, target: Path) -> str:
    if target.exists() and target.stat().st_size == md.size:
        return "skipped"
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".part")
    try:
        with_retry(thread_client().files_download_to_file, str(tmp), md.id)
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

    dbx = make_client()
    print(f"Listing {src or '/'} ...")
    files = []
    for md in list_media(dbx, src):
        y = year_of(md)
        if a.years and y not in a.years:
            continue
        files.append((y, md))
        if len(files) % 1000 == 0:
            print(f"  {len(files)} media files found so far")

    per_year = Counter(y for y, _ in files)
    total_gb = sum(md.size for _, md in files) / 1e9
    print(f"\n{len(files)} files, {total_gb:.1f} GB")
    for y in sorted(per_year):
        print(f"  {y}: {per_year[y]}")
    if a.dry_run or not files:
        return

    dest = a.dest.expanduser()
    # Sort by Dropbox path so same-name files get the same _1, _2 suffix on every run
    files.sort(key=lambda f: (f[0], f[1].path_lower))
    taken, lock = set(), threading.Lock()
    jobs = [(md, unique_target(dest / y, md, taken, lock)) for y, md in files]

    stats, failed = Counter(), []
    done_bytes, t0 = 0, time.time()
    with ThreadPoolExecutor(max_workers=a.workers) as pool:
        futs = {pool.submit(download, md, tgt): (md, tgt) for md, tgt in jobs}
        for i, f in enumerate(as_completed(futs), 1):
            md, tgt = futs[f]
            try:
                stats[f.result()] += 1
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
