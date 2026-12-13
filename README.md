# Dropbox pictures downloader

Download your photos and videos from Dropbox into local folders grouped by year:

```
dest/
  2019/IMG_0001.jpg
  2020/VID_0042.mp4
  unknown/...
```

It uses the official Dropbox Python SDK, downloads several files in parallel, and can be stopped and re-run at any time.

## Requirements

- Python 3.8 or newer
- A Dropbox account

## Setup

### 1. Install

```bash
git clone https://github.com/lucamarchionni/dropbox_pictures_downloader.git
cd dropbox_pictures_downloader
python3 -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

On Debian/Ubuntu, if creating the venv fails with "ensurepip is not available", install the venv package first: `sudo apt install python3-venv`.

This installs the [Dropbox SDK](https://github.com/dropbox/dropbox-sdk-python) and [ExifRead](https://github.com/ianare/exif-py) (used to read the date a photo was taken).

### 2. Create a Dropbox app

1. Go to <https://www.dropbox.com/developers/apps> and click **Create app**.
2. Choose **Scoped access** and **Full Dropbox** (or **App folder** if your files live in an app folder).
3. On the app's **Permissions** tab, tick `files.metadata.read` and `files.content.read`, then click **Submit**.
4. On the **Settings** tab, copy the **App key**.

### 3. Log in (once)

```bash
python dropbox_by_year.py --app-key YOUR_APP_KEY --login
```

Open the URL it prints, click **Allow**, and paste the code back. A refresh token is saved to `~/.dropbox_by_year_token.json` (readable only by you), so downloads that take many hours won't expire partway through. Keep this file private: it gives read access to your Dropbox.

## Usage

Count first. This shows the number of files per year and the total size, and downloads nothing:

```bash
python dropbox_by_year.py --src "/Camera Uploads" --dest ~/Pictures/Dropbox --dry-run
```

Then download everything, or only some years:

```bash
python dropbox_by_year.py --src "/Camera Uploads" --dest ~/Pictures/Dropbox
python dropbox_by_year.py --src "/Photos" --dest ~/Pictures/Dropbox --years 2018 2019 --workers 8
```

Use `--src ""` to scan your whole Dropbox.

### Deleted files

Add `--include-deleted` to also download files you deleted from Dropbox, as long as Dropbox still keeps them (30 days on Basic and Plus plans, 180 days on Professional and Business plans):

```bash
python dropbox_by_year.py --src "/Camera Uploads" --include-deleted --dry-run
python dropbox_by_year.py --src "/Camera Uploads" --dest ~/Pictures/Dropbox --include-deleted
```

The last saved version of each deleted file is downloaded into the same year folders as the other files. Nothing is restored in your Dropbox. Each deleted file needs one extra request to look up its last version, so listing takes longer when there are many. The dry run shows how many deleted files were found per year.

### Options

| Option | Description |
|---|---|
| `--src` | Dropbox folder to scan, e.g. `"/Camera Uploads"`. `""` means the whole Dropbox. Subfolders are included. |
| `--dest` | Local destination folder (not needed with `--dry-run`). |
| `--years` | Only download these years, e.g. `--years 2019 2020`. |
| `--workers` | Number of parallel downloads (default 6). |
| `--dry-run` | List and count, download nothing. |
| `--include-deleted` | Also download deleted files that Dropbox still keeps (their last version). |
| `--no-exif` | Don't move photos and videos to the year they were taken (EXIF date taken / video recording date). |
| `--login` / `--app-key` | Authorize the script (see Setup). |

## How it works

- **Choosing the year.** It first looks for a date in the filename. That covers Camera Uploads names like `2019-05-03 12.34.56.jpg` and phone names like `IMG_20190503_…` and `PXL_20190503_…`. If there is none, it uses the file's original modified date (`client_modified`). Files with no usable date go to `unknown/`.
- **Date taken.** For photos and videos without a date in the name (like `DSC0042.JPG` or `MVI_0042.MOV`), the modified date may be when the file was uploaded or copied rather than when it was taken. After downloading such a file, the script reads the date it was taken and, if the year differs, moves it to the right year folder:
  - photos: the EXIF "date taken" (JPEG, HEIC, PNG, WebP, TIFF and most raw formats; needs ExifRead)
  - videos: the recording date stored in MP4, MOV, M4V and 3GP files (built in, no extra package)

  Moves are recorded in `dest/.dropbox_by_year_moves.jsonl`, so re-runs find those files in their new place instead of downloading them again; don't delete that file. Files downloaded by an earlier run are checked and moved too, without downloading them again. Turn it off with `--no-exif`.
- **Resuming.** Files already downloaded with the right size are skipped. Downloads are written to a `.part` file first and renamed when complete (a failed download's `.part` file is deleted), so you can stop the script and re-run it at any time.
- **Failures.** Failed files are listed in `dest/failed.txt`; running the script again retries them.
- **Rate limits.** It waits and retries when Dropbox rate-limits it or returns server errors.
- **File dates.** Each local file keeps its original modified date.
- **Same names.** Files with the same name from different Dropbox folders are renamed (`name_1.jpg`, `name_2.jpg`, …) so nothing gets overwritten. Suffixes are assigned in Dropbox path order, so they stay the same across runs. Deleted files come after the others, so `--include-deleted` never renames files you already have.
- **Team accounts.** The team space root is used automatically, so team folders are visible.

Supported extensions include common image (`jpg`, `png`, `heic`, `gif`, `webp`, …), raw (`dng`, `cr2`, `cr3`, `nef`, `arw`, …) and video (`mp4`, `mov`, `avi`, `mkv`, `3gp`, `mts`, …) formats. See `MEDIA_EXT` in the script for the full list.

## Limitations

- Deleted files that Dropbox no longer keeps can't be recovered and are skipped. It hasn't been verified whether every file inside a folder that was deleted as a whole is listed; check the `--dry-run` counts.

- The date taken is only known after a file is downloaded. So on the first run, `--dry-run` counts and the `--years` filter use the filename or modified date; files already moved by an earlier run are counted under the year they were taken.
- The recording date is not read from AVI, MKV, MTS/M2TS, WMV, MPG or WebM videos; without a date in the name they are filed by their modified date. Some cameras store the video recording time in local time rather than UTC, which only matters for videos shot around New Year.
