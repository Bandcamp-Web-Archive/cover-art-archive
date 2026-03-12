# cover-art-archive

Archives cover art from music services, uploads to [jpg6.su](https://jpg6.su), and publishes a browsable gallery via GitHub Pages.

## Repos

| Repo | Purpose |
|------|---------|
| `cover-art-archive` | This repo — scraping, compression, uploading |
| `covers` | GitHub Pages repo — only `data.json` is ever updated by this script |

## Setup

```bash
pip install -r requirements.txt
cp .env.example .env
# Fill in .env with your jpg6.su credentials and the path to your covers repo
```

## Usage

```bash
# Full discography
python run.py bandcamp https://artist.bandcamp.com

# Single album
python run.py bandcamp https://artist.bandcamp.com/album/album-name

# Include unique per-track covers (fetches every track page — slower)
python run.py bandcamp https://artist.bandcamp.com --track-covers
```

After the run completes, push the updated `data.json` to the pages repo:

```bash
cd ../covers
git add data.json
git commit -m "Update gallery"
git push
```

## Pipeline

```
run.py bandcamp <url>
 │
 ├─ [1/4] services/bandcamp/metadata.py
 │         Discovers all releases, downloads covers to work/bandcamp/<slug>/raw/
 │         Skips tracks whose art_id matches the album (no unique art)
 │         SHA-256 deduplicates downloaded files
 │
 ├─ [2/4] pipeline/compress.py
 │         Converts any image format → progressive JPEG ≤ 14 MB
 │         Starts at quality 92, steps down only as far as needed
 │         Output: work/bandcamp/<slug>/compressed/
 │
 ├─ [3/4] pipeline/upload.py
 │         Logs into jpg6.su via session simulation (no API key)
 │         SHA-256 deduplicates at upload time — reuses URLs for identical files
 │         Deletes raw/ and compressed/ after each successful upload
 │
 └─ [4/4] pipeline/generate.py
           Scans all work/*/metadata.json across every service and artist
           Writes a single ../covers/data.json
```

After a completed run, only `work/<service>/<slug>/metadata.json` and `jpg6_hash_index.json` remain on disk.

## Resuming interrupted runs

Progress is written to `work/<service>/<slug>/metadata.json` after every album. Re-running the same command resumes from where it left off — already-fetched albums, already-compressed files, and already-uploaded images are all skipped.

## Adding a new service

1. Create `services/<name>/metadata.py` with a `fetch()` function matching the same signature and return shape as `services/bandcamp/metadata.py`.
2. Add an entry to the `SERVICES` dict in `run.py`.
3. Run with `python run.py <name> <url>`.

The pipeline stages (compress, upload, generate) are service-agnostic and require no changes.

## Structure

```
cover-art-archive/
├── run.py
├── .env.example
├── requirements.txt
├── pipeline/
│   ├── compress.py
│   ├── upload.py
│   └── generate.py
├── services/
│   ├── bandcamp/
│   │   └── metadata.py
│   └── spotify/           ← stub, not yet implemented
└── work/                  ← gitignored; only metadata.json files persist
    └── bandcamp/
        └── artist.bandcamp.com/
            ├── metadata.json
            └── jpg6_hash_index.json
```
