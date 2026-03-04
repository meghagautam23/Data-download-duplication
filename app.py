import hashlib
import html
import logging
import os
from difflib import SequenceMatcher
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from bson import ObjectId
from bson.errors import InvalidId
from dotenv import load_dotenv
from flask import Flask, jsonify, request
from flask_cors import CORS
from pymongo import ASCENDING, DESCENDING, MongoClient
from pymongo.collection import Collection


load_dotenv()

LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("download-dedupe")


class AppConfig:
    mongo_uri: str = os.getenv("MONGO_URI", "")
    mongo_db_name: str = os.getenv("MONGO_DB_NAME", "datadup_db")
    mongo_collection_name: str = os.getenv("MONGO_COLLECTION", "downloads")
    host: str = os.getenv("FLASK_HOST", "127.0.0.1")
    port: int = int(os.getenv("FLASK_PORT", "5000"))
    allowed_roots_raw: str = os.getenv("ALLOWED_DOWNLOAD_ROOTS", "~/Downloads")
    request_timeout_ms: int = int(os.getenv("REQUEST_TIMEOUT_MS", "8000"))

    @property
    def allowed_roots(self) -> List[Path]:
        roots: List[Path] = []
        for part in self.allowed_roots_raw.split(","):
            value = part.strip()
            if not value:
                continue
            roots.append(Path(value).expanduser().resolve())
        return roots


config = AppConfig()
app = Flask(__name__)
CORS(app)

mongo_client: Optional[MongoClient] = None
downloads_collection: Optional[Collection] = None


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def setup_mongo() -> None:
    global mongo_client, downloads_collection

    if not config.mongo_uri:
        logger.error("MONGO_URI is missing. Backend will start without DB access.")
        return

    try:
        mongo_client = MongoClient(config.mongo_uri, serverSelectionTimeoutMS=5000)
        mongo_client.admin.command("ping")

        db = mongo_client[config.mongo_db_name]
        downloads_collection = db[config.mongo_collection_name]

        downloads_collection.create_index([("sha256", ASCENDING)])
        downloads_collection.create_index([("timestamp", DESCENDING)])
        downloads_collection.create_index([("url", ASCENDING)])
        downloads_collection.create_index([("status", ASCENDING)])
        downloads_collection.create_index([("duplicate", ASCENDING)])

        logger.info(
            "MongoDB connected. Database=%s Collection=%s",
            config.mongo_db_name,
            config.mongo_collection_name,
        )
    except Exception:
        logger.exception("MongoDB connection failed")
        downloads_collection = None


def db_ready() -> bool:
    return downloads_collection is not None


def parse_json(required: bool = True) -> Dict[str, Any]:
    payload = request.get_json(silent=True)
    if payload is None:
        if required:
            raise ValueError("Request JSON body is required")
        return {}
    if not isinstance(payload, dict):
        raise ValueError("Request JSON must be an object")
    return payload


def read_str(payload: Dict[str, Any], key: str, *, required: bool = False, max_len: int = 4096) -> Optional[str]:
    value = payload.get(key)

    if value is None:
        if required:
            raise ValueError(f"'{key}' is required")
        return None

    if not isinstance(value, str):
        raise ValueError(f"'{key}' must be a string")

    value = value.strip()
    if required and not value:
        raise ValueError(f"'{key}' cannot be empty")
    if len(value) > max_len:
        raise ValueError(f"'{key}' is too long")

    return value or None


def is_path_allowed(file_path: Path) -> bool:
    resolved = file_path.resolve()
    for root in config.allowed_roots:
        try:
            resolved.relative_to(root)
            return True
        except ValueError:
            continue
    return False


def compute_sha256(file_path: Path, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with file_path.open("rb") as file_handle:
        while True:
            chunk = file_handle.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def serialize_doc(doc: Dict[str, Any]) -> Dict[str, Any]:
    output: Dict[str, Any] = {
        "id": str(doc.get("_id")),
        "filename": doc.get("filename"),
        "url": doc.get("url"),
        "sha256": doc.get("sha256"),
        "filesize": doc.get("filesize"),
        "timestamp": doc.get("timestamp"),
        "status": doc.get("status"),
        "duplicate": doc.get("duplicate", False),
        "duplicate_of": str(doc.get("duplicate_of")) if doc.get("duplicate_of") else None,
        "decision": doc.get("decision"),
    }
    return output


def ensure_db() -> Optional[Any]:
    if not db_ready():
        return jsonify({"ok": False, "error": "Database not connected"}), 503
    return None


def calculate_stats() -> Dict[str, Any]:
    total = downloads_collection.count_documents({"status": "completed"})
    interrupted = downloads_collection.count_documents({"status": "interrupted"})
    unique_hashes = len(downloads_collection.distinct("sha256", {"sha256": {"$ne": None}}))
    duplicate_events = downloads_collection.count_documents({"duplicate": True})

    duplicate_cursor = downloads_collection.find(
        {"duplicate": True, "filesize": {"$type": "number"}},
        {"filesize": 1},
    )
    bytes_saved = sum(int(doc.get("filesize", 0)) for doc in duplicate_cursor)

    return {
        "total_completed_downloads": total,
        "interrupted_downloads": interrupted,
        "unique_file_hashes": unique_hashes,
        "duplicate_events": duplicate_events,
        "duplicate_ratio": round((duplicate_events / total), 4) if total else 0,
        "bytes_saved_if_canceled": bytes_saved,
    }


@app.route("/")
def home() -> Any:
    return jsonify(
        {
            "service": "download-dedup-backend",
            "version": "2.0.0",
            "status": "running",
            "time": utc_now().isoformat(),
            "db_ready": db_ready(),
        }
    )


@app.route("/health")
def health() -> Any:
    healthy = db_ready()
    return jsonify({"ok": healthy, "time": utc_now().isoformat()}), (200 if healthy else 503)


@app.route("/api/v1/downloads/analyze", methods=["POST"])
def analyze_download() -> Any:
    db_err = ensure_db()
    if db_err:
        return db_err

    try:
        payload = parse_json(required=True)
        file_path_raw = read_str(payload, "file_path", required=True)
        filename = read_str(payload, "filename")
        url = read_str(payload, "url")

        file_path = Path(file_path_raw).expanduser().resolve()

        if not file_path.exists() or not file_path.is_file():
            return (
                jsonify(
                    {
                        "ok": False,
                        "error": "File not found or inaccessible",
                        "file_path": str(file_path),
                    }
                ),
                400,
            )

        if not is_path_allowed(file_path):
            return (
                jsonify(
                    {
                        "ok": False,
                        "error": "File path is outside allowed roots",
                        "allowed_roots": [str(path) for path in config.allowed_roots],
                    }
                ),
                403,
            )

        sha256 = compute_sha256(file_path)
        filesize = file_path.stat().st_size
        timestamp = utc_now()

        first_seen = downloads_collection.find_one({"sha256": sha256}, sort=[("timestamp", ASCENDING)])
        duplicate = first_seen is not None
        duplicate_of = first_seen["_id"] if first_seen else None

        document = {
            "filename": filename or file_path.name,
            "url": url,
            "sha256": sha256,
            "filesize": filesize,
            "timestamp": timestamp,
            "file_path": str(file_path),
            "download_id": payload.get("download_id"),
            "status": "completed",
            "duplicate": duplicate,
            "duplicate_of": duplicate_of,
            "decision": "pending" if duplicate else "accepted",
            "meta": {
                "original_url": payload.get("original_url"),
                "mime": payload.get("mime"),
                "start_time": payload.get("start_time"),
                "end_time": payload.get("end_time"),
                "danger": payload.get("danger"),
                "source": "chrome_extension",
            },
        }

        insert_result = downloads_collection.insert_one(document)
        inserted = downloads_collection.find_one({"_id": insert_result.inserted_id})

        response = {
            "ok": True,
            "duplicate": duplicate,
            "record": serialize_doc(inserted),
            "duplicate_of": serialize_doc(first_seen) if first_seen else None,
        }

        logger.info(
            "Analyzed download filename=%s size=%s duplicate=%s",
            document["filename"],
            filesize,
            duplicate,
        )

        return jsonify(response)

    except ValueError as exc:
        logger.warning("Validation error in /api/v1/downloads/analyze: %s", exc)
        return jsonify({"ok": False, "error": str(exc)}), 400
    except Exception:
        logger.exception("Unhandled server error in /api/v1/downloads/analyze")
        return jsonify({"ok": False, "error": "Internal server error"}), 500


@app.route("/api/v1/downloads/interrupted", methods=["POST"])
def interrupted_download() -> Any:
    db_err = ensure_db()
    if db_err:
        return db_err

    try:
        payload = parse_json(required=True)
        filename = read_str(payload, "filename")
        url = read_str(payload, "url")
        error = read_str(payload, "error")

        doc = {
            "filename": filename,
            "url": url,
            "sha256": None,
            "filesize": payload.get("filesize"),
            "timestamp": utc_now(),
            "file_path": payload.get("file_path"),
            "download_id": payload.get("download_id"),
            "status": "interrupted",
            "duplicate": False,
            "duplicate_of": None,
            "decision": "n/a",
            "meta": {
                "error": error,
                "source": "chrome_extension",
            },
        }

        downloads_collection.insert_one(doc)
        logger.info("Logged interrupted download filename=%s error=%s", filename, error)
        return jsonify({"ok": True})
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    except Exception:
        logger.exception("Unhandled server error in /api/v1/downloads/interrupted")
        return jsonify({"ok": False, "error": "Internal server error"}), 500


@app.route("/api/v1/downloads/decision", methods=["POST"])
def register_decision() -> Any:
    db_err = ensure_db()
    if db_err:
        return db_err

    try:
        payload = parse_json(required=True)
        record_id_raw = read_str(payload, "record_id", required=True)
        decision = read_str(payload, "decision", required=True)

        if decision not in {"keep", "delete"}:
            raise ValueError("'decision' must be either 'keep' or 'delete'")

        result = downloads_collection.update_one(
            {"_id": ObjectId(record_id_raw)},
            {
                "$set": {
                    "decision": decision,
                    "decision_at": utc_now(),
                }
            },
        )

        if result.matched_count == 0:
            return jsonify({"ok": False, "error": "record not found"}), 404

        return jsonify({"ok": True})

    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    except InvalidId:
        return jsonify({"ok": False, "error": "Invalid record_id"}), 400
    except Exception:
        logger.exception("Unhandled server error in /api/v1/downloads/decision")
        return jsonify({"ok": False, "error": "Internal server error"}), 500


@app.route("/api/v1/duplicates", methods=["GET"])
def list_duplicates() -> Any:
    db_err = ensure_db()
    if db_err:
        return db_err

    try:
        limit_raw = request.args.get("limit", "25")
        limit = max(1, min(int(limit_raw), 100))

        cursor = downloads_collection.find({"duplicate": True}).sort("timestamp", DESCENDING).limit(limit)
        items = [serialize_doc(doc) for doc in cursor]

        return jsonify({"ok": True, "count": len(items), "items": items})
    except ValueError:
        return jsonify({"ok": False, "error": "limit must be an integer"}), 400
    except Exception:
        logger.exception("Unhandled server error in /api/v1/duplicates")
        return jsonify({"ok": False, "error": "Internal server error"}), 500


@app.route("/api/v1/stats", methods=["GET"])
def stats() -> Any:
    db_err = ensure_db()
    if db_err:
        return db_err

    try:
        stats_payload = calculate_stats()

        return jsonify(
            {
                "ok": True,
                "stats": stats_payload,
            }
        )
    except Exception:
        logger.exception("Unhandled server error in /api/v1/stats")
        return jsonify({"ok": False, "error": "Internal server error"}), 500


@app.route("/api/v1/similarity", methods=["GET"])
def similarity() -> Any:
    db_err = ensure_db()
    if db_err:
        return db_err

    try:
        filename = (request.args.get("filename") or "").strip()
        if not filename:
            return jsonify({"ok": False, "error": "filename query param is required"}), 400

        limit_raw = request.args.get("limit", "10")
        limit = max(1, min(int(limit_raw), 50))
        target_size = request.args.get("filesize")
        target_size_int = int(target_size) if target_size is not None else None

        candidates = downloads_collection.find(
            {"filename": {"$ne": None}, "status": "completed"},
            {"filename": 1, "filesize": 1, "sha256": 1, "timestamp": 1, "url": 1},
        )

        scored: List[Dict[str, Any]] = []
        for doc in candidates:
            other_name = str(doc.get("filename", ""))
            score = SequenceMatcher(None, filename.lower(), other_name.lower()).ratio()

            # Optional size signal, if caller has a size estimate.
            if target_size_int and doc.get("filesize"):
                diff = abs(int(doc["filesize"]) - target_size_int)
                if diff <= max(1024, int(target_size_int * 0.05)):
                    score += 0.08

            if score >= 0.62:
                scored.append(
                    {
                        "score": round(min(score, 1.0), 3),
                        "record": serialize_doc(doc),
                    }
                )

        scored.sort(key=lambda row: row["score"], reverse=True)
        return jsonify({"ok": True, "count": len(scored[:limit]), "items": scored[:limit]})

    except ValueError:
        return jsonify({"ok": False, "error": "limit/filesize must be integers"}), 400
    except Exception:
        logger.exception("Unhandled server error in /api/v1/similarity")
        return jsonify({"ok": False, "error": "Internal server error"}), 500


@app.route("/dashboard", methods=["GET"])
def dashboard() -> Any:
    db_err = ensure_db()
    if db_err:
        return db_err

    stats_data = calculate_stats()

    recent = list(
        downloads_collection.find({"duplicate": True})
        .sort("timestamp", DESCENDING)
        .limit(20)
    )

    rows = []
    for doc in recent:
        safe_filename = html.escape(str(doc.get("filename", "")))
        safe_url = html.escape(str(doc.get("url", "")))
        safe_hash = html.escape(str(doc.get("sha256", "")))
        safe_size = html.escape(str(doc.get("filesize", "")))
        safe_ts = html.escape(str(doc.get("timestamp", "")))
        rows.append(
            f"<tr><td>{safe_filename}</td><td>{safe_size}</td><td>{safe_hash[:12]}...</td><td>{safe_ts}</td><td>{safe_url}</td></tr>"
        )

    html_page = f"""
    <!doctype html>
    <html>
    <head>
      <meta charset=\"utf-8\" />
      <title>Duplicate Download Dashboard</title>
      <style>
        body {{ font-family: 'Trebuchet MS', sans-serif; margin: 24px; background: #f7fafc; color: #1f2937; }}
        .grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 12px; margin-bottom: 24px; }}
        .card {{ background: white; border-radius: 10px; padding: 14px; box-shadow: 0 2px 10px rgba(0,0,0,0.08); }}
        .label {{ font-size: 12px; color: #6b7280; text-transform: uppercase; }}
        .value {{ font-size: 24px; font-weight: 700; margin-top: 4px; }}
        table {{ width: 100%; border-collapse: collapse; background: white; border-radius: 10px; overflow: hidden; }}
        th, td {{ padding: 10px; border-bottom: 1px solid #e5e7eb; text-align: left; font-size: 13px; }}
        th {{ background: #111827; color: #f9fafb; }}
      </style>
    </head>
    <body>
      <h1>Duplicate Download Dashboard</h1>
      <div class=\"grid\">
        <div class=\"card\"><div class=\"label\">Completed</div><div class=\"value\">{stats_data.get('total_completed_downloads', 0)}</div></div>
        <div class=\"card\"><div class=\"label\">Duplicates</div><div class=\"value\">{stats_data.get('duplicate_events', 0)}</div></div>
        <div class=\"card\"><div class=\"label\">Unique Hashes</div><div class=\"value\">{stats_data.get('unique_file_hashes', 0)}</div></div>
        <div class=\"card\"><div class=\"label\">Bytes Saved (if canceled)</div><div class=\"value\">{stats_data.get('bytes_saved_if_canceled', 0)}</div></div>
      </div>
      <h2>Recent Duplicates</h2>
      <table>
        <thead><tr><th>Filename</th><th>Size (Bytes)</th><th>SHA256</th><th>Timestamp</th><th>URL</th></tr></thead>
        <tbody>{''.join(rows) if rows else '<tr><td colspan="5">No duplicates yet.</td></tr>'}</tbody>
      </table>
    </body>
    </html>
    """

    return html_page


@app.errorhandler(404)
def not_found(_: Exception) -> Any:
    return jsonify({"ok": False, "error": "Not found"}), 404


@app.errorhandler(500)
def internal_error(_: Exception) -> Any:
    return jsonify({"ok": False, "error": "Internal server error"}), 500


setup_mongo()


if __name__ == "__main__":
    logger.info("Allowed download roots: %s", [str(path) for path in config.allowed_roots])
    app.run(host=config.host, port=config.port)
