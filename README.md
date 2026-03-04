# Download Duplicate Guard (Chrome Extension + Flask + MongoDB)

Hash-based duplicate download detection using `SHA256` instead of filename matching.

## Architecture

```
Chrome Download Starts
        |
        v
Extension monitors lifecycle (`chrome.downloads.onChanged`)
        |
        v
On complete -> send file metadata + local file path to Flask
        |
        v
Flask computes SHA256 (streamed read), checks MongoDB by hash
        |
        +--> New hash: store as unique download
        |
        +--> Existing hash: mark duplicate + notify extension
                           |
                           v
                    Popup asks: Keep or Delete duplicate
```

## Why Hashing is Better than Filename Matching

- Filenames can change (`file (1).pdf`, `final_v2.pdf`) while content stays identical.
- Different files can share the same generic filename (`download.pdf`) but have different content.
- SHA256 is content-based, so renamed files with same bytes map to the same fingerprint.
- Hashes let you detect duplicates across different names and source URLs reliably.

## Features

- SHA256 duplicate detection
- MongoDB persistence with indexed schema
- Duplicate decision workflow (keep/delete)
- Interrupted download logging
- Stats API + duplicate listing API
- Dashboard at `/dashboard`
- Browser notification + popup resolution

## MongoDB Document Schema

Each completed download record includes at least:

```json
{
  "filename": "report.pdf",
  "url": "https://example.com/report.pdf",
  "sha256": "...",
  "filesize": 12345,
  "timestamp": "2026-03-04T...Z"
}
```

Additional operational fields are also stored (`status`, `duplicate`, `duplicate_of`, `decision`, `meta`).

## API Endpoints

- `POST /api/v1/downloads/analyze` - hash file + detect duplicate + store record
- `POST /api/v1/downloads/interrupted` - log interrupted download
- `POST /api/v1/downloads/decision` - mark user decision (`keep` or `delete`)
- `GET /api/v1/duplicates` - list recent duplicates
- `GET /api/v1/stats` - aggregate metrics
- `GET /api/v1/similarity?filename=<name>&filesize=<bytes>` - simple similarity suggestions
- `GET /dashboard` - dashboard page
- `GET /health` - service health

## Setup

1. Create and activate venv

```bash
python3 -m venv .venv
source .venv/bin/activate
```

2. Install dependencies

```bash
pip install -r requirement.txt
```

3. Configure environment

```bash
cp .env.example .env
```

Edit `.env`:

- `MONGO_URI`
- `ALLOWED_DOWNLOAD_ROOTS` as comma-separated absolute/expanded paths allowed for hashing

4. Run backend

```bash
python app.py
```

5. Load extension

- Open `chrome://extensions`
- Enable Developer mode
- Click **Load unpacked** and select `extensions/`

## Edge Cases Covered

- Browser-renamed files: detected by hash
- Same filename, different content: different hash, not duplicate
- Different names, same content: same hash, duplicate
- Interrupted downloads: logged with `status=interrupted`

## Notes

- Backend must run on `http://127.0.0.1:5000` for default extension config.
- Hashing reads local files from disk, so `ALLOWED_DOWNLOAD_ROOTS` must include the browser download folder.
