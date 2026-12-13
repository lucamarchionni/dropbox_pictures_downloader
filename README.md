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

### Options

| Option | Description |
|---|---|
| `--src` | Dropbox folder to scan, e.g. `"/Camera Uploads"`. `""` means the whole Dropbox. Subfolders are included. |
| `--dest` | Local destination folder. |
| `--years` | Only download these years, e.g. `--years 2019 2020`. |
| `--workers` | Number of parallel downloads (default 6). |
| `--dry-run` | List and count, download nothing. |
| `--login` / `--app-key` | Authorize the script (see Setup). |

## How it works

- **Choosing the year.** It first looks for a date in the filename. That covers Camera Uploads names like `2019-05-03 12.34.56.jpg` and phone names like `IMG_20190503_…` and `PXL_20190503_…`. If there is none, it uses the file's original modified date (`client_modified`). Files with no usable date go to `unknown/`.
- **Resuming.** Files already downloaded with the right size are skipped. Downloads are written to a `.part` file first and renamed when complete, so you can stop the script and re-run it at any time.
- **Failures.** Failed files are listed in `dest/failed.txt`; running the script again retries them.
- **Rate limits.** It waits and retries when Dropbox rate-limits it or returns server errors.
- **File dates.** Each local file keeps its original modified date.
- **Same names.** Files with the same name from different Dropbox folders are renamed (`name_1.jpg`, `name_2.jpg`, …) so nothing gets overwritten.
- **Team accounts.** The team space root is used automatically, so team folders are visible.

Supported extensions include common image (`jpg`, `png`, `heic`, `gif`, `webp`, …), raw (`dng`, `cr2`, `cr3`, `nef`, `arw`, …) and video (`mp4`, `mov`, `avi`, `mkv`, `3gp`, `mts`, …) formats. See `MEDIA_EXT` in the script for the full list.

## Limitations

- A camera-named file like `DSC0042.JPG` that was uploaded long after it was taken may be filed under its upload year, because the script does not read the EXIF "date taken".
- When several files share a name within the same year, which one gets the `_1` suffix depends on the order Dropbox lists them, which can vary between runs.
