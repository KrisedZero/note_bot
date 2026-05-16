
from __future__ import annotations

import asyncio
import dataclasses
import datetime as dt
import hashlib
import io
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo
from urllib import request as urlrequest

from dotenv import load_dotenv
from PIL import Image
from telegram import InputFile, KeyboardButton, ReplyKeyboardMarkup, Update
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

try:
    from easyocr import Reader
except Exception:  # pragma: no cover
    Reader = None  # type: ignore

try:
    from faster_whisper import WhisperModel
except Exception:  # pragma: no cover
    WhisperModel = None  # type: ignore

try:
    from yt_dlp import YoutubeDL
except Exception:  # pragma: no cover
    YoutubeDL = None  # type: ignore

try:
    import fitz  # PyMuPDF
except Exception:  # pragma: no cover
    fitz = None  # type: ignore

try:
    from docx import Document
except Exception:  # pragma: no cover
    Document = None  # type: ignore


load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("vault-bot")

URL_REGEX = re.compile(r'(?P<url>(?:https?://|www\.)[^\s<>\]\[(){}"\'`]+)', re.IGNORECASE)
PENDING_FOLDER_SELECTION: dict[int, str] = {}
PENDING_FOLDER_DELETE: dict[int, bool] = {}
PENDING_FILE: dict[int, str] = {}

MANIFEST_FILE = "manifest.jsonl"
DRAFTS_FILE = "drafts.jsonl"
FOLDERS_FILE = "folders.json"
CLEANUP_FILE = "cleanup_state.json"


@dataclass(frozen=True)
class Settings:
    bot_token: str
    base_dir: Path
    export_dir: Path
    log_dir: Path
    tmp_dir: Path
    timezone: ZoneInfo
    ocr_langs: tuple[str, ...]
    whisper_model: str
    whisper_device: str
    whisper_compute_type: str
    enable_ollama: bool
    ollama_base_url: str
    ollama_model: str
    max_auto_bytes: int
    max_auto_seconds: int
    keep_raw_days: int
    default_general_folders: tuple[str, ...]
    default_link_folders: tuple[str, ...]

    @classmethod
    def load(cls) -> "Settings":
        tz_name = os.getenv("LOCAL_TIMEZONE", "Europe/Berlin").strip() or "Europe/Berlin"
        try:
            tz = ZoneInfo(tz_name)
        except Exception:
            tz = ZoneInfo("Europe/Berlin")

        general = tuple(
            x.strip()
            for x in os.getenv(
                "DEFAULT_GENERAL_FOLDERS",
                "То, что изучил,Планирую изучить,Личные мысли,Цитаты",
            ).split(",")
            if x.strip()
        ) or ("То, что изучил", "Планирую изучить", "Личные мысли", "Цитаты")

        links = tuple(
            x.strip()
            for x in os.getenv(
                "DEFAULT_LINK_FOLDERS",
                "Просмотрел,Планирую посмотреть",
            ).split(",")
            if x.strip()
        ) or ("Просмотрел", "Планирую посмотреть")

        langs = tuple(
            x.strip() for x in os.getenv("OCR_LANGS", "ru,en").split(",") if x.strip()
        ) or ("ru", "en")

        return cls(
            bot_token=os.getenv("BOT_TOKEN", "").strip(),
            base_dir=Path(os.getenv("BASE_DIR", "data")).resolve(),
            export_dir=Path(os.getenv("EXPORT_DIR", "data/notebooklm")).resolve(),
            log_dir=Path(os.getenv("LOG_DIR", "logs")).resolve(),
            tmp_dir=Path(os.getenv("TMP_DIR", "tmp")).resolve(),
            timezone=tz,
            ocr_langs=langs,
            whisper_model=os.getenv("WHISPER_MODEL", "small").strip(),
            whisper_device=os.getenv("WHISPER_DEVICE", "cpu").strip(),
            whisper_compute_type=os.getenv("WHISPER_COMPUTE_TYPE", "int8").strip(),
            enable_ollama=os.getenv("ENABLE_OLLAMA", "0").strip() == "1",
            ollama_base_url=os.getenv("OLLAMA_BASE_URL", "http://localhost:11434").strip(),
            ollama_model=os.getenv("OLLAMA_MODEL", "llama3.1:8b").strip(),
            max_auto_bytes=int(os.getenv("MAX_AUTO_BYTES", "100000000")),
            max_auto_seconds=int(os.getenv("MAX_AUTO_SECONDS", "1200")),
            keep_raw_days=int(os.getenv("KEEP_RAW_DAYS", "30")),
            default_general_folders=general,
            default_link_folders=links,
        )


SETTINGS = Settings.load()


class Cache:
    whisper_model: Any | None = None
    ocr_reader: Any | None = None
    ocr_langs: tuple[str, ...] | None = None


CACHE = Cache()


def ensure_dirs() -> None:
    for p in [
        SETTINGS.base_dir,
        SETTINGS.base_dir / "items",
        SETTINGS.base_dir / "manifests",
        SETTINGS.base_dir / "drafts",
        SETTINGS.base_dir / "folders",
        SETTINGS.base_dir / "favorites",
        SETTINGS.export_dir,
        SETTINGS.export_dir / "daily",
        SETTINGS.export_dir / "weekly",
        SETTINGS.export_dir / "monthly",
        SETTINGS.export_dir / "folders",
        SETTINGS.export_dir / "folders" / "general",
        SETTINGS.export_dir / "folders" / "links",
        SETTINGS.export_dir / "links",
        SETTINGS.export_dir / "links" / "daily",
        SETTINGS.export_dir / "links" / "weekly",
        SETTINGS.export_dir / "links" / "monthly",
        SETTINGS.export_dir / "favorites",
        SETTINGS.log_dir,
        SETTINGS.tmp_dir,
    ]:
        p.mkdir(parents=True, exist_ok=True)

    root_logger = logging.getLogger()
    if not any(
        isinstance(h, logging.FileHandler)
        and getattr(h, "baseFilename", "").endswith("bot.log")
        for h in root_logger.handlers
    ):
        fh = logging.FileHandler(SETTINGS.log_dir / "bot.log", encoding="utf-8")
        fh.setFormatter(logging.Formatter("%(asctime)s | %(levelname)s | %(name)s | %(message)s"))
        root_logger.addHandler(fh)


def now_local() -> dt.datetime:
    return dt.datetime.now(SETTINGS.timezone)


def normalize_dt(value: dt.datetime) -> dt.datetime:
    if value.tzinfo is None:
        value = value.replace(tzinfo=ZoneInfo("UTC"))
    return value.astimezone(SETTINGS.timezone)


def start_of_week_sunday(d: dt.date) -> dt.date:
    return d - dt.timedelta(days=(d.weekday() + 1) % 7)


def week_key_for_date(d: dt.date) -> str:
    s = start_of_week_sunday(d)
    return f"{s.isoformat()}__{(s + dt.timedelta(days=6)).isoformat()}"


def month_key_for_date(d: dt.date) -> str:
    return d.strftime("%Y-%m")


def parse_date_ddmmyyyy(s: str) -> Optional[dt.date]:
    try:
        return dt.datetime.strptime(s.strip(), "%d.%m.%Y").date()
    except Exception:
        return None


def parse_month_mmyyyy(s: str) -> Optional[tuple[int, int]]:
    try:
        m, y = s.strip().split(".")
        month = int(m)
        year = int(y)
        if 1 <= month <= 12:
            return month, year
    except Exception:
        return None
    return None


def parse_week_wyyyy(s: str) -> Optional[tuple[int, int]]:
    try:
        w, y = s.strip().split(".")
        week = int(w)
        year = int(y)
        if 1 <= week <= 53:
            return week, year
    except Exception:
        return None
    return None


def safe_name(name: str, max_len: int = 120) -> str:
    name = re.sub(r"[\\/:*?\"<>|]+", "_", name)
    name = re.sub(r"\s+", "_", name).strip("._ ")
    return (name[:max_len] or "item")


def slugify(value: str) -> str:
    value = re.sub(r"[\\/:*?\"<>|]+", "_", value)
    value = re.sub(r"\s+", "_", value).strip("._ ").lower()
    return value or "folder"


def read_json(path: Path, default: Any = None) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except Exception:
            continue
    return rows


def write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


def append_jsonl(path: Path, row: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


def clear_dir(path: Path) -> None:
    if path.exists():
        shutil.rmtree(path, ignore_errors=True)
    path.mkdir(parents=True, exist_ok=True)


def has_cmd(cmd: str) -> bool:
    return shutil.which(cmd) is not None


def run_cmd(cmd: list[str]) -> None:
    subprocess.run(cmd, check=True, capture_output=True, text=True)


def manifest_path() -> Path:
    return SETTINGS.base_dir / "manifests" / MANIFEST_FILE


def drafts_path() -> Path:
    return SETTINGS.base_dir / "drafts" / DRAFTS_FILE


def cleanup_state_path() -> Path:
    return SETTINGS.base_dir / CLEANUP_FILE


def folders_path() -> Path:
    return SETTINGS.base_dir / "folders" / FOLDERS_FILE


def load_manifest() -> list[dict[str, Any]]:
    return read_jsonl(manifest_path())


def save_manifest(rows: list[dict[str, Any]]) -> None:
    write_jsonl(manifest_path(), rows)


def upsert_record(record: dict[str, Any]) -> None:
    rows = [r for r in load_manifest() if r.get("item_id") != record["item_id"]]
    rows.append(record)
    save_manifest(rows)


def delete_record(item_id: str) -> None:
    save_manifest([r for r in load_manifest() if r.get("item_id") != item_id])


def get_record_by_message(chat_id: int, message_id: int) -> Optional[dict[str, Any]]:
    for rec in load_manifest():
        if str(rec.get("chat_id")) == str(chat_id) and int(rec.get("message_id", -1)) == int(message_id):
            return rec
    return None


def get_record_by_bot_message(chat_id: int, bot_message_id: int) -> Optional[dict[str, Any]]:
    for rec in load_manifest():
        if str(rec.get("chat_id")) == str(chat_id) and int(rec.get("bot_message_id", -1)) == int(bot_message_id):
            return rec
    return None


def load_drafts() -> list[dict[str, Any]]:
    return read_jsonl(drafts_path())


def save_drafts(rows: list[dict[str, Any]]) -> None:
    write_jsonl(drafts_path(), rows)


def upsert_draft(record: dict[str, Any]) -> None:
    rows = [r for r in load_drafts() if r.get("item_id") != record["item_id"]]
    rows.append(record)
    save_drafts(rows)


def remove_draft(item_id: str) -> None:
    save_drafts([r for r in load_drafts() if r.get("item_id") != item_id])


def get_draft(item_id: str) -> Optional[dict[str, Any]]:
    for rec in load_drafts():
        if rec.get("item_id") == item_id:
            return rec
    return None


def records_for_day(day_key: str) -> list[dict[str, Any]]:
    return [r for r in load_manifest() if r.get("day_key") == day_key]


def records_for_week(week_num: int, year: int) -> list[dict[str, Any]]:
    out = []
    for r in load_manifest():
        try:
            d = dt.date.fromisoformat(r["day_key"])
            iso = d.isocalendar()
            if iso.week == week_num and iso.year == year:
                out.append(r)
        except Exception:
            continue
    return out


def records_for_month(month_key: str) -> list[dict[str, Any]]:
    return [r for r in load_manifest() if r.get("month_key") == month_key]


def records_for_folder(folder_id: str) -> list[dict[str, Any]]:
    return [r for r in load_manifest() if r.get("folder_id") == folder_id]


def favorite_records() -> list[dict[str, Any]]:
    return [r for r in load_manifest() if r.get("favorite")]


def default_folder_config() -> dict[str, list[dict[str, str]]]:
    return {
        "general": [{"id": slugify(name), "name": name} for name in SETTINGS.default_general_folders],
        "links": [{"id": f"link_{slugify(name)}", "name": name} for name in SETTINGS.default_link_folders],
    }


def load_folder_config() -> dict[str, list[dict[str, str]]]:
    data = read_json(folders_path(), default=None)
    if not isinstance(data, dict):
        data = default_folder_config()
        save_folder_config(data)
        return data
    if "general" not in data or "links" not in data:
        base = default_folder_config()
        data = {
            "general": data.get("general") or base["general"],
            "links": data.get("links") or base["links"],
        }
        save_folder_config(data)
    return data


def save_folder_config(data: dict[str, list[dict[str, str]]]) -> None:
    write_json(folders_path(), data)


def add_general_folder(name: str) -> dict[str, str]:
    name = name.strip()
    if not name:
        raise ValueError("empty")
    cfg = load_folder_config()
    folder_id = slugify(name)
    existing = {f["id"] for f in cfg["general"] + cfg["links"]}
    if folder_id in existing:
        raise ValueError("exists")
    folder = {"id": folder_id, "name": name}
    cfg["general"].append(folder)
    save_folder_config(cfg)
    return folder


def get_folder(folder_id: str) -> Optional[dict[str, str]]:
    cfg = load_folder_config()
    for group in ("general", "links"):
        for folder in cfg[group]:
            if folder["id"] == folder_id:
                return folder
    return None


def folder_group(folder_id: str) -> str:
    cfg = load_folder_config()
    for folder in cfg["links"]:
        if folder["id"] == folder_id:
            return "links"
    return "general"


def find_folder_by_name(name: str) -> Optional[dict[str, str]]:
    target = name.strip().casefold()
    if not target:
        return None
    cfg = load_folder_config()
    for group in ("links", "general"):
        for folder in cfg[group]:
            if folder["name"].casefold() == target:
                return folder
    return None


def folder_usage_counts() -> dict[str, int]:
    counts: dict[str, int] = {}
    for rec in load_manifest():
        folder_id = rec.get("folder_id")
        if folder_id:
            counts[str(folder_id)] = counts.get(str(folder_id), 0) + 1
    return counts


def folder_has_records(folder_id: str) -> bool:
    return folder_usage_counts().get(folder_id, 0) > 0


def delete_folder(folder_id: str) -> tuple[int, int]:
    cfg = load_folder_config()
    before = len(cfg["general"]) + len(cfg["links"])
    cfg["general"] = [f for f in cfg["general"] if f["id"] != folder_id]
    cfg["links"] = [f for f in cfg["links"] if f["id"] != folder_id]
    after = len(cfg["general"]) + len(cfg["links"])
    if after == before:
        return 0, 0
    save_folder_config(cfg)
    rows = load_manifest()
    updated = 0
    for rec in rows:
        if rec.get("folder_id") == folder_id:
            rec.pop("folder_id", None)
            rec.pop("folder_name", None)
            rec.pop("folder_group", None)
            updated += 1
    save_manifest(rows)
    rebuild_exports()
    return 1, updated


def folder_callback_token(folder_id: str, length: int = 10) -> str:
    return hashlib.sha1(folder_id.encode("utf-8")).hexdigest()[:length]


def build_source_link(chat: Any, message_id: int) -> str:
    if not chat:
        return ""
    if (getattr(chat, "type", "") or "") == "private":
        return ""
    username = getattr(chat, "username", None)
    if username:
        return f"https://t.me/{username}/{message_id}"
    chat_id = str(getattr(chat, "id", ""))
    if chat_id.startswith("-100"):
        chat_id = chat_id[4:]
    return f"https://t.me/c/{chat_id}/{message_id}" if chat_id else ""


def normalize_url_token(value: str) -> str:
    value = (value or "").strip().strip("<>[](){}\"'`")
    value = value.rstrip(".,;:!?")
    if value.lower().startswith("www."):
        value = "https://" + value
    return value


def extract_urls_from_text(text: str) -> list[str]:
    return [normalize_url_token(m.group("url")) for m in URL_REGEX.finditer(text or "")]


def extract_urls_from_entities(text: str, entities: Any) -> list[str]:
    urls: list[str] = []
    if not text or not entities:
        return urls
    for ent in entities:
        etype = getattr(ent, "type", None)
        if etype == "url":
            start = int(getattr(ent, "offset", 0))
            length = int(getattr(ent, "length", 0))
            urls.append(normalize_url_token(text[start : start + length]))
        elif etype == "text_link":
            url = getattr(ent, "url", None)
            if url:
                urls.append(normalize_url_token(url))
    return urls


def extract_urls_from_message(text: str, entities: Any = None) -> list[str]:
    urls = extract_urls_from_entities(text, entities)
    urls.extend(extract_urls_from_text(text))
    out: list[str] = []
    seen: set[str] = set()
    for url in urls:
        if url and url not in seen:
            seen.add(url)
            out.append(url)
    return out


def extract_forward_source(message: Any) -> tuple[str, str]:
    origin = getattr(message, "forward_origin", None)
    if origin:
        otype = getattr(origin, "type", "") or ""
        if otype == "channel":
            chat = getattr(origin, "chat", None)
            title = getattr(chat, "title", None) or getattr(chat, "username", None) or "channel"
            uname = getattr(chat, "username", None)
            mid = getattr(origin, "message_id", None)
            link = f"https://t.me/{uname}/{mid}" if uname and mid else ""
            return title, link
        if otype == "user":
            user = getattr(origin, "sender_user", None)
            return getattr(user, "full_name", None) or getattr(user, "username", None) or "user", ""
        if otype == "hidden_user":
            return getattr(origin, "sender_user_name", None) or "hidden user", ""
        return otype or "", ""
    fwd_chat = getattr(message, "forward_from_chat", None)
    if fwd_chat:
        title = getattr(fwd_chat, "title", None) or getattr(fwd_chat, "username", None) or "channel"
        uname = getattr(fwd_chat, "username", None)
        mid = getattr(message, "forward_from_message_id", None)
        link = f"https://t.me/{uname}/{mid}" if uname and mid else ""
        return title, link
    sender_name = getattr(message, "forward_sender_name", None)
    if sender_name:
        return sender_name, ""
    return "", ""


def classify_document(doc: Any) -> str:
    mime = (getattr(doc, "mime_type", None) or "").lower()
    name = (getattr(doc, "file_name", None) or "").lower()
    ext = Path(name).suffix.lower()
    if mime.startswith("video/") or ext in {".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v"}:
        return "video"
    if mime.startswith("audio/") or ext in {".mp3", ".ogg", ".oga", ".wav", ".m4a", ".flac", ".aac"}:
        return "audio"
    if mime.startswith("image/") or ext in {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tiff", ".gif"}:
        return "photo"
    if ext in {".pdf", ".docx", ".txt", ".md", ".csv", ".json", ".xml", ".html", ".htm", ".py", ".yml", ".yaml", ".ini", ".toml"}:
        return "document"
    return "document"


def detect_kind(message: Any) -> str:
    if getattr(message, "voice", None):
        return "voice"
    if getattr(message, "audio", None):
        return "audio"
    if getattr(message, "video", None):
        return "video"
    if getattr(message, "photo", None):
        return "photo"
    if getattr(message, "document", None):
        return classify_document(message.document)
    if getattr(message, "text", None) or getattr(message, "caption", None):
        return "text"
    return "unknown"


def file_size_bytes(message: Any) -> int:
    for attr in ("voice", "audio", "video", "document"):
        obj = getattr(message, attr, None)
        if obj is not None and getattr(obj, "file_size", None):
            try:
                return int(obj.file_size)
            except Exception:
                pass
    return 0


def file_duration_seconds(message: Any) -> int:
    for attr in ("voice", "audio", "video"):
        obj = getattr(message, attr, None)
        if obj is not None and getattr(obj, "duration", None):
            try:
                return int(obj.duration)
            except Exception:
                pass
    return 0


def is_large_media(message: Any, kind: str) -> bool:
    if kind not in {"voice", "audio", "video"}:
        return False
    size = file_size_bytes(message)
    duration = file_duration_seconds(message)
    return bool((size and size >= SETTINGS.max_auto_bytes) or (duration and duration >= SETTINGS.max_auto_seconds))


def build_item_id(chat_id: int, message_id: int, kind: str, local_dt: dt.datetime) -> str:
    raw = f"{chat_id}:{message_id}:{kind}:{local_dt.isoformat()}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


@dataclass
class ItemPaths:
    root: Path
    raw: Path
    processed: Path
    note_path: Path
    metadata_path: Path

    @classmethod
    def create(cls, local_dt: dt.datetime, item_id: str, kind: str) -> "ItemPaths":
        date_dir = local_dt.strftime("%Y/%m/%d")
        root = SETTINGS.base_dir / "items" / date_dir / f"{item_id}_{safe_name(kind)}"
        raw = root / "raw"
        processed = root / "processed"
        raw.mkdir(parents=True, exist_ok=True)
        processed.mkdir(parents=True, exist_ok=True)
        return cls(root=root, raw=raw, processed=processed, note_path=root / "note.md", metadata_path=root / "metadata.json")


def note_title(kind: str, local_dt: dt.datetime, message: Any, context_note: str) -> str:
    stamp = local_dt.strftime("%Y-%m-%d %H:%M")
    source = (context_note or "").strip() or ((getattr(message, "caption", None) or getattr(message, "text", None) or kind).strip())
    brief = source.splitlines()[0][:80] if source else kind
    return f"{stamp} [{kind.upper()}] {brief or kind}"


def build_note(meta: dict[str, Any], sections: list[tuple[str, str]]) -> str:
    head = [
        f"# {meta['title']}",
        "",
        f"- Date: {meta['local_iso']}",
        f"- Day: {meta['day_key']}",
        f"- Week: {meta['week_key']}",
        f"- Month: {meta['month_key']}",
        f"- Chat: {meta.get('chat_title', '')} ({meta.get('chat_id', '')})",
        f"- Message ID: {meta['message_id']}",
        f"- Source: {meta.get('source_link', '')}",
        f"- Telegram: {meta.get('tg_link', '')}",
    ]
    if meta.get("folder_name"):
        head.append(f"- Folder: {meta['folder_name']}")
    if meta.get("forward_source"):
        head.append(f"- Forwarded from: {meta['forward_source']}")
    if meta.get("large_media"):
        head.append("- Large media: yes")
    if meta.get("favorite"):
        head.append("- Favorite: yes")
    if meta.get("links"):
        head.append(f"- Links found: {len(meta['links'])}")
    if meta.get("content_type"):
        head.append(f"- Content type: {meta['content_type']}")
    head.append("")
    body = [f"## {t}\n\n{(c or '').strip() if (c or '').strip() else '_empty_'}\n" for t, c in sections]
    return "\n".join(head + body).strip() + "\n"


def read_note(note_path_str: str) -> str:
    try:
        return Path(note_path_str).read_text(encoding="utf-8")
    except Exception:
        return ""


def make_card(rec: dict[str, Any]) -> str:
    lines = [
        f"### {rec.get('title', 'Untitled')}",
        "",
        f"- Time: {rec.get('local_iso', '')}",
        f"- Kind: {rec.get('kind', '')}",
        f"- Folder: {rec.get('folder_name', '')}",
        f"- Source: {rec.get('source_link', '')}",
    ]
    if rec.get("forward_source"):
        lines.append(f"- Forwarded from: {rec['forward_source']}")
    if rec.get("large_media"):
        lines.append("- Large media: yes")
    if rec.get("favorite"):
        lines.append("- Favorite: yes")
    if rec.get("original_file"):
        lines.append(f"- Original file: `{Path(rec['original_file']).name}`")
    lines.append("")
    lines.append(read_note(rec.get("note_path", "")).strip() or "_No note available._")
    lines.append("\n---\n")
    return "\n".join(lines).strip() + "\n"


def render_links(records: list[dict[str, Any]]) -> str:
    urls: list[str] = []
    seen: set[str] = set()

    def add(value: str) -> None:
        value = normalize_url_token(value)
        if not value or value in seen:
            return
        seen.add(value)
        urls.append(value)

    for rec in sorted(records, key=lambda r: r.get("local_iso", "")):
        for u in rec.get("links", []) or []:
            add(u)
        add(rec.get("source_link", ""))
        add(rec.get("forward_link", ""))
        add(rec.get("favorite_source_link", ""))

    return "\n".join(urls).strip() + ("\n" if urls else "")


def render_day(day_key: str, recs: list[dict[str, Any]]) -> str:
    recs = sorted(recs, key=lambda r: r["local_iso"])
    by_group = {"general": [], "links": []}
    for r in recs:
        by_group.setdefault(r.get("folder_group", "general"), []).append(r)
    parts = [f"# Day {day_key}", "", f"Total records: {len(recs)}", ""]
    if by_group["general"]:
        parts += ["## General", ""]
        for rec in by_group["general"]:
            parts.append(make_card(rec))
    if by_group["links"]:
        parts += ["## Links", ""]
        for rec in by_group["links"]:
            parts.append(make_card(rec))
    return "\n".join(parts).strip() + "\n"


def render_week(week_key: str, recs: list[dict[str, Any]]) -> str:
    recs = sorted(recs, key=lambda r: r["local_iso"])
    start, end = week_key.split("__", 1)
    parts = [f"# Week {start} — {end}", "", f"Total records: {len(recs)}", ""]
    by_folder: dict[str, list[dict[str, Any]]] = {}
    for rec in recs:
        by_folder.setdefault(rec.get("folder_name") or rec.get("folder_group", "Без папки"), []).append(rec)
    for folder_name in sorted(by_folder):
        parts += [f"## {folder_name}", ""]
        for rec in sorted(by_folder[folder_name], key=lambda r: r["local_iso"]):
            parts.append(make_card(rec))
    return "\n".join(parts).strip() + "\n"


def render_month(month_key: str, recs: list[dict[str, Any]]) -> str:
    recs = sorted(recs, key=lambda r: r["local_iso"])
    parts = [f"# Month {month_key}", "", f"Total records: {len(recs)}", ""]
    by_week: dict[str, list[dict[str, Any]]] = {}
    for rec in recs:
        by_week.setdefault(rec["week_key"], []).append(rec)
    for wk in sorted(by_week):
        start, end = wk.split("__", 1)
        parts += [f"## Week {start} — {end}", ""]
        by_folder: dict[str, list[dict[str, Any]]] = {}
        for rec in by_week[wk]:
            by_folder.setdefault(rec.get("folder_name") or rec.get("folder_group", "Без папки"), []).append(rec)
        for folder_name in sorted(by_folder):
            parts += [f"### {folder_name}", ""]
            for rec in sorted(by_folder[folder_name], key=lambda r: r["local_iso"]):
                parts.append(make_card(rec))
    return "\n".join(parts).strip() + "\n"


def render_favorites() -> str:
    recs = favorite_records()
    parts = ["# Favorites", "", f"Total favorites: {len(recs)}", ""]
    for rec in sorted(recs, key=lambda r: r.get("local_iso", "")):
        parts.append(make_card(rec))
    return "\n".join(parts).strip() + "\n"


def render_favorite_links() -> str:
    return render_links(favorite_records())


def render_folder(folder_id: str) -> str:
    folder = get_folder(folder_id)
    if not folder:
        return f"# Folder {folder_id}\n\n_Not found._\n"
    recs = records_for_folder(folder_id)
    parts = [f"# Folder: {folder['name']}", "", f"Items: {len(recs)}", ""]
    for rec in sorted(recs, key=lambda r: r.get("local_iso", "")):
        parts.append(make_card(rec))
    return "\n".join(parts).strip() + "\n"


def render_folder_links(folder_id: str) -> str:
    return render_links(records_for_folder(folder_id))


def rebuild_exports() -> None:
    records = load_manifest()
    clear_dir(SETTINGS.export_dir)
    for sub in [
        SETTINGS.export_dir / "daily",
        SETTINGS.export_dir / "weekly",
        SETTINGS.export_dir / "monthly",
        SETTINGS.export_dir / "favorites",
        SETTINGS.export_dir / "links",
        SETTINGS.export_dir / "links" / "daily",
        SETTINGS.export_dir / "links" / "weekly",
        SETTINGS.export_dir / "links" / "monthly",
        SETTINGS.export_dir / "folders",
        SETTINGS.export_dir / "folders" / "general",
        SETTINGS.export_dir / "folders" / "links",
    ]:
        sub.mkdir(parents=True, exist_ok=True)

    if not records:
        write_text(SETTINGS.export_dir / "index.md", "# NotebookLM export index\n\n_No records yet._\n")
        return

    by_day: dict[str, list[dict[str, Any]]] = {}
    by_week: dict[str, list[dict[str, Any]]] = {}
    by_month: dict[str, list[dict[str, Any]]] = {}
    by_folder: dict[str, list[dict[str, Any]]] = {}
    for rec in records:
        by_day.setdefault(rec["day_key"], []).append(rec)
        by_week.setdefault(rec["week_key"], []).append(rec)
        by_month.setdefault(rec["month_key"], []).append(rec)
        if rec.get("folder_id"):
            by_folder.setdefault(rec["folder_id"], []).append(rec)

    for day_key, day_recs in by_day.items():
        d = SETTINGS.export_dir / "daily" / day_key
        d.mkdir(parents=True, exist_ok=True)
        write_text(d / "day.md", render_day(day_key, day_recs))
        write_text(SETTINGS.export_dir / "links" / "daily" / day_key / "day_links.md", render_links(day_recs))

    for week_key, week_recs in by_week.items():
        d = SETTINGS.export_dir / "weekly" / week_key
        d.mkdir(parents=True, exist_ok=True)
        write_text(d / "week.md", render_week(week_key, week_recs))
        write_text(SETTINGS.export_dir / "links" / "weekly" / week_key / "week_links.md", render_links(week_recs))

    for month_key, month_recs in by_month.items():
        d = SETTINGS.export_dir / "monthly" / month_key
        d.mkdir(parents=True, exist_ok=True)
        write_text(d / "month.md", render_month(month_key, month_recs))
        write_text(SETTINGS.export_dir / "links" / "monthly" / month_key / "month_links.md", render_links(month_recs))

    cfg = load_folder_config()
    for folder in cfg["general"]:
        if folder.get("id") in by_folder:
            write_text(SETTINGS.export_dir / "folders" / "general" / f"{folder['id']}.md", render_folder(folder["id"]))
    for folder in cfg["links"]:
        if folder.get("id") in by_folder:
            write_text(SETTINGS.export_dir / "folders" / "links" / f"{folder['id']}.md", render_folder(folder["id"]))

    fav_dir = SETTINGS.export_dir / "favorites"
    write_text(fav_dir / "favorites.md", render_favorites())
    write_text(fav_dir / "favorites_links.md", render_favorite_links())

    index = ["# NotebookLM export index", ""]
    index += ["## Daily", ""] + [f"- `{k}` → `daily/{k}/day.md`" for k in sorted(by_day)] + [""]
    index += ["## Weekly", ""] + [f"- `{k}` → `weekly/{k}/week.md`" for k in sorted(by_week)] + [""]
    index += ["## Monthly", ""] + [f"- `{k}` → `monthly/{k}/month.md`" for k in sorted(by_month)] + [""]
    index += ["## Folders with records", ""]
    nonempty_general = [f for f in cfg["general"] if f.get("id") in by_folder]
    nonempty_links = [f for f in cfg["links"] if f.get("id") in by_folder]
    if not nonempty_general and not nonempty_links:
        index.append("_No non-empty folders._")
    else:
        for folder in nonempty_general:
            count = len(by_folder.get(folder["id"], []))
            index.append(f"- `{folder['name']}` ({count}) → `folders/general/{folder['id']}.md`")
        for folder in nonempty_links:
            count = len(by_folder.get(folder["id"], []))
            index.append(f"- `{folder['name']}` ({count}) → `folders/links/{folder['id']}.md`")
    index += ["", "## Favorites", "", "- `favorites/favorites.md`", "- `favorites/favorites_links.md`", ""]
    write_text(SETTINGS.export_dir / "index.md", "\n".join(index).strip() + "\n")


def cleanup_state() -> dict[str, Any]:
    return read_json(cleanup_state_path(), default={"last_cleanup_date": None}) or {"last_cleanup_date": None}


def set_cleanup_today() -> None:
    write_json(cleanup_state_path(), {"last_cleanup_date": now_local().date().isoformat()})


def should_run_daily_cleanup() -> bool:
    return cleanup_state().get("last_cleanup_date") != now_local().date().isoformat()


def cleanup_old_data() -> int:
    cutoff = now_local() - dt.timedelta(days=SETTINGS.keep_raw_days)
    removed = 0
    rows = load_manifest()
    kept: list[dict[str, Any]] = []
    for rec in rows:
        if rec.get("favorite"):
            kept.append(rec)
            continue
        try:
            rec_dt = dt.datetime.fromisoformat(rec["local_iso"])
            if rec_dt.tzinfo is None:
                rec_dt = rec_dt.replace(tzinfo=SETTINGS.timezone)
            rec_dt = rec_dt.astimezone(SETTINGS.timezone)
        except Exception:
            kept.append(rec)
            continue
        if rec_dt >= cutoff:
            kept.append(rec)
            continue
        root = Path(rec.get("item_root", ""))
        if root.exists():
            shutil.rmtree(root, ignore_errors=True)
            removed += 1
    save_manifest(kept)
    set_cleanup_today()
    rebuild_exports()
    return removed


def get_whisper_model() -> Optional[Any]:
    if WhisperModel is None:
        return None
    if CACHE.whisper_model is not None:
        return CACHE.whisper_model
    try:
        CACHE.whisper_model = WhisperModel(
            SETTINGS.whisper_model,
            device=SETTINGS.whisper_device,
            compute_type=SETTINGS.whisper_compute_type,
        )
        return CACHE.whisper_model
    except Exception as exc:
        logger.warning("Whisper init failed: %s", exc)
        return None


def get_ocr_reader() -> Optional[Any]:
    if Reader is None:
        return None
    if CACHE.ocr_reader is not None and CACHE.ocr_langs == SETTINGS.ocr_langs:
        return CACHE.ocr_reader
    try:
        CACHE.ocr_reader = Reader(list(SETTINGS.ocr_langs), gpu=False)
        CACHE.ocr_langs = SETTINGS.ocr_langs
        return CACHE.ocr_reader
    except Exception as exc:
        logger.warning("OCR init failed: %s", exc)
        return None


def ffmpeg_extract_audio(src: Path, dst_wav: Path) -> bool:
    if not has_cmd("ffmpeg"):
        return False
    try:
        run_cmd([
            "ffmpeg", "-y", "-i", str(src), "-vn", "-ac", "1", "-ar", "16000",
            "-c:a", "pcm_s16le", str(dst_wav)
        ])
        return True
    except Exception as exc:
        logger.warning("ffmpeg failed: %s", exc)
        return False


def transcribe_audio(audio_path: Path) -> Optional[str]:
    model = get_whisper_model()
    if model is None:
        return None
    try:
        segments, info = model.transcribe(str(audio_path), language=None, vad_filter=True)
        lines = [f"[language={getattr(info, 'language', 'unknown')}, duration={getattr(info, 'duration', 0):.1f}s]"]
        for seg in segments:
            txt = (seg.text or "").strip()
            if txt:
                lines.append(txt)
        result = "\n".join(lines).strip()
        return result or None
    except Exception as exc:
        logger.warning("Transcription failed: %s", exc)
        return None


def ocr_image(image_path: Path) -> Optional[str]:
    reader = get_ocr_reader()
    if reader is None:
        return None
    try:
        Image.open(image_path).convert("RGB")
        lines = reader.readtext(str(image_path), detail=0, paragraph=True)
        text = "\n".join(str(x).strip() for x in lines if str(x).strip()).strip()
        return text or None
    except Exception as exc:
        logger.warning("OCR failed: %s", exc)
        return None


def extract_text_from_plain_file(path: Path) -> Optional[str]:
    suffix = path.suffix.lower()
    if suffix in {".txt", ".md", ".csv", ".log", ".json", ".xml", ".html", ".htm", ".py", ".yml", ".yaml", ".ini", ".toml"}:
        try:
            return path.read_text(encoding="utf-8", errors="ignore").strip() or None
        except Exception as exc:
            logger.warning("Plain text read failed: %s", exc)
    return None


def extract_text_from_pdf(path: Path) -> Optional[str]:
    if fitz is not None:
        try:
            chunks: list[str] = []
            with fitz.open(str(path)) as doc:
                for page in doc:
                    page_text = page.get_text("text").strip()
                    if page_text:
                        chunks.append(page_text)
            text = "\n\n".join(chunks).strip()
            return text or None
        except Exception as exc:
            logger.warning("PyMuPDF PDF read failed: %s", exc)
    try:
        from pypdf import PdfReader  # type: ignore
        reader = PdfReader(str(path))
        chunks: list[str] = []
        for page in reader.pages:
            try:
                page_text = (page.extract_text() or "").strip()
            except Exception:
                page_text = ""
            if page_text:
                chunks.append(page_text)
        text = "\n\n".join(chunks).strip()
        return text or None
    except Exception as exc:
        logger.warning("Fallback PDF read failed: %s", exc)
        return None


def extract_text_from_docx(path: Path) -> Optional[str]:
    if Document is None:
        return None
    try:
        doc = Document(str(path))
        parts: list[str] = []
        for p in doc.paragraphs:
            txt = (p.text or "").strip()
            if txt:
                parts.append(txt)
        text = "\n".join(parts).strip()
        return text or None
    except Exception as exc:
        logger.warning("DOCX read failed: %s", exc)
        return None


def extract_text_from_file(path: Path) -> Optional[str]:
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        return extract_text_from_pdf(path)
    if suffix == ".docx":
        return extract_text_from_docx(path)
    return extract_text_from_plain_file(path)


def maybe_summary(content: str, title: str, context: str = "") -> Optional[str]:
    if not SETTINGS.enable_ollama or not content.strip():
        return None
    payload = json.dumps(
        {
            "model": SETTINGS.ollama_model,
            "prompt": f"""Ты помощник для базы знаний. Кратко и структурно обработай материал на русском.
Заголовок:
{title}
Контекст:
{context}
Материал:
{content}
Верни Markdown:
1) краткое резюме,
2) 3-7 фактов,
3) 1 action item.
Без лишней воды.""",
            "stream": False,
            "options": {"temperature": 0.2},
        },
        ensure_ascii=False,
    ).encode("utf-8")
    req = urlrequest.Request(
        SETTINGS.ollama_base_url.rstrip("/") + "/api/generate",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urlrequest.urlopen(req, timeout=180) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return (data.get("response") or "").strip() or None
    except Exception as exc:
        logger.warning("Ollama summary skipped: %s", exc)
        return None


async def download_telegram_file(context: ContextTypes.DEFAULT_TYPE, file_id: str, destination: Path) -> Path:
    destination.parent.mkdir(parents=True, exist_ok=True)
    tg_file = await context.bot.get_file(file_id)
    await tg_file.download_to_drive(custom_path=str(destination))
    return destination


def folders_keyboard(include_new_folder: bool = True) -> ReplyKeyboardMarkup:
    cfg = load_folder_config()
    rows: list[list[KeyboardButton]] = []
    if cfg["links"]:
        rows.append([KeyboardButton(folder["name"]) for folder in cfg["links"]])
    for folder in cfg["general"]:
        rows.append([KeyboardButton(folder["name"])])
    if include_new_folder:
        rows.append([KeyboardButton("➕ Новая папка")])
    return ReplyKeyboardMarkup(rows, resize_keyboard=True, one_time_keyboard=True, selective=True)


def folders_delete_keyboard() -> ReplyKeyboardMarkup:
    cfg = load_folder_config()
    rows: list[list[KeyboardButton]] = []
    for folder in cfg["links"]:
        rows.append([KeyboardButton(folder["name"])])
    for folder in cfg["general"]:
        rows.append([KeyboardButton(folder["name"])])
    rows.append([KeyboardButton("✖️ Отмена")])
    return ReplyKeyboardMarkup(rows, resize_keyboard=True, one_time_keyboard=True, selective=True)


def build_help_text() -> str:
    return """Готово. Я сохраняю текст, фото, видео, аудио, голосовые, документы, пересланные сообщения и ссылки.

Команды:
/help — показать справку
/folders — показать папки
/newfolder Название — создать новую папку
/delfolder — удалить папку через выбор из списка
/file day current — выгрузить сегодняшний день
/file week current — выгрузить текущую неделю
/file month current — выгрузить текущий месяц
/file day 07.04.2026 — выгрузить день
/file week 15.2026 — выгрузить неделю
/file month 04.2026 — выгрузить месяц
/file favorites — избранные
/file export — выгрузить всё (индекс + файлы по непустым папкам)
/file folder Название папки — выгрузить папку
/keep — ответом на сообщение добавить в Избранные
/takedown — ответом снять из Избранных
/delete — ответом удалить сообщение из всех баз
delete bot — то же самое, если написать ответом на сообщение
"""


def reply_text_safe(update: Update, text: str, **kwargs: Any) -> asyncio.Task | None:
    msg = update.effective_message
    if msg is None:
        return None
    return asyncio.create_task(msg.reply_text(text, **kwargs))


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(build_help_text())


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(build_help_text())


async def cmd_folders(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    cfg = load_folder_config()
    counts = folder_usage_counts()
    lines = ["Папки:", "", "Генеральные:"]
    for f in cfg["general"]:
        n = counts.get(f["id"], 0)
        lines.append(f"- {f['name']} (`{f['id']}`){' — ' + str(n) + ' файлов' if n else ' — пусто'}")
    lines += ["", "Ссылки:"]
    for f in cfg["links"]:
        n = counts.get(f["id"], 0)
        lines.append(f"- {f['name']} (`{f['id']}`){' — ' + str(n) + ' файлов' if n else ' — пусто'}")
    lines += ["", "Создать новую папку: /newfolder Название", "Удалить папку: /delfolder"]
    await update.message.reply_text("\n".join(lines))


async def cmd_newfolder(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    name = " ".join(context.args or []).strip()
    if not name:
        await msg.reply_text("Напиши название: /newfolder Моя папка")  # type: ignore[union-attr]
        return
    try:
        folder = add_general_folder(name)
    except ValueError:
        await msg.reply_text("Папка уже есть или название пустое.")  # type: ignore[union-attr]
        return
    rebuild_exports()
    await msg.reply_text(f"Папка создана: {folder['name']} (`{folder['id']}`)")  # type: ignore[union-attr]


async def cmd_delfolder(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    chat = update.effective_chat
    if msg is None or chat is None:
        return
    cfg = load_folder_config()
    if not cfg["general"] and not cfg["links"]:
        await msg.reply_text("Нет папок для удаления.")
        return
    PENDING_FOLDER_DELETE[chat.id] = True
    await msg.reply_text(
        "Выбери папку, которую нужно удалить. Я уберу её из категорий и сниму привязку у файлов.",
        reply_markup=folders_delete_keyboard(),
    )


async def export_period(update: Update, context: ContextTypes.DEFAULT_TYPE, kind: str, query: str) -> None:
    chat_id = update.effective_chat.id
    rebuild_exports()
    if query.lower() == "current":
        now = now_local()
        if kind == "day":
            query = now.strftime("%d.%m.%Y")
        elif kind == "week":
            query = f"{now.isocalendar().week:02d}.{now.isocalendar().year}"
        else:
            query = now.strftime("%m.%Y")

    if kind == "day":
        d = parse_date_ddmmyyyy(query)
        if not d:
            await update.message.reply_text("Неверная дата. Формат ДД.ММ.ГГГГ")
            return
        key = d.isoformat()
        recs = records_for_day(key)
        await send_document_bytes(context, chat_id, render_day(key, recs), f"day_{key}.md")
        await send_document_bytes(context, chat_id, render_links(recs), f"day_{key}_links.md")
        return

    if kind == "week":
        parsed = parse_week_wyyyy(query)
        if not parsed:
            await update.message.reply_text("Неверная неделя. Формат НН.ГГГГ")
            return
        week_num, year = parsed
        recs = records_for_week(week_num, year)
        key = recs[0]["week_key"] if recs else f"week_{week_num:02d}_{year}"
        if recs:
            await send_document_bytes(context, chat_id, render_week(key, recs), f"week_{query}.md")
            await send_document_bytes(context, chat_id, render_links(recs), f"week_{query}_links.md")
        else:
            await send_document_bytes(context, chat_id, f"# Week {query}\n\n_No records._\n", f"week_{query}.md")
            await send_document_bytes(context, chat_id, f"# Links — week {query}\n\n_No records._\n", f"week_{query}_links.md")
        return

    if kind == "month":
        parsed = parse_month_mmyyyy(query)
        if not parsed:
            await update.message.reply_text("Неверный месяц. Формат ММ.ГГГГ")
            return
        month, year = parsed
        key = f"{year:04d}-{month:02d}"
        recs = records_for_month(key)
        await send_document_bytes(context, chat_id, render_month(key, recs), f"month_{key}.md")
        await send_document_bytes(context, chat_id, render_links(recs), f"month_{key}_links.md")
        return


async def cmd_file(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    args = [a.strip() for a in (context.args or []) if a.strip()]
    if not args:
        await update.message.reply_text("Используй day, week, month, favorites, folder или export.")
        return

    if len(args) == 2 and args[0].lower() == "current" and args[1].lower() in {"day", "week", "month"}:
        args = [args[1].lower(), "current"]

    kind = args[0].lower()

    if kind in {"favorites", "fav"}:
        rebuild_exports()
        await send_document_bytes(context, chat_id, render_favorites(), "favorites.md")
        await send_document_bytes(context, chat_id, render_favorite_links(), "favorites_links.md")
        return

    if kind == "export":
        rebuild_exports()
        await send_document_bytes(context, chat_id, (SETTINGS.export_dir / "index.md").read_text(encoding="utf-8"), "index.md")
        await send_nonempty_folder_exports(context, chat_id)
        return

    if kind == "folder":
        if len(args) < 2:
            await update.message.reply_text("Используй: /file folder <имя папки>")
            return

        folder_name = " ".join(args[1:]).strip()
        folder = find_folder_by_name(folder_name)

        # Backward compatibility: if someone still passes an id, accept it too.
        if folder is None:
            folder = get_folder(folder_name)

        if folder is None:
            cfg = load_folder_config()
            available = [f["name"] for f in cfg["links"]] + [f["name"] for f in cfg["general"]]
            await update.message.reply_text(
                "Папка не найдена. Напиши именно название папки, например:\n"
                "/file folder Рабочие заметки\n\n"
                "Доступные папки:\n" + "\n".join(f"- {name}" for name in available)
            )
            return

        if not folder_has_records(folder["id"]):
            await update.message.reply_text("В этой папке пока нет файлов.")
            return

        rebuild_exports()
        safe_slug = safe_name(folder["name"])
        await send_document_bytes(context, chat_id, render_folder(folder["id"]), f"folder_{safe_slug}.md")
        await send_document_bytes(context, chat_id, render_folder_links(folder["id"]), f"folder_{safe_slug}_links.md")
        return

    if kind not in {"day", "week", "month"}:
        await update.message.reply_text("Используй day, week, month, favorites, folder или export.")
        return

    if len(args) == 1:
        PENDING_FILE[chat_id] = kind
        if kind == "day":
            await update.message.reply_text("Укажи дату в формате ДД.ММ.ГГГГ. Например: 07.04.2026")
        elif kind == "week":
            await update.message.reply_text("Укажи неделю в формате НН.ГГГГ. Например: 15.2026")
        else:
            await update.message.reply_text("Укажи месяц в формате ММ.ГГГГ. Например: 04.2026")
        return

    await export_period(update, context, kind, " ".join(args[1:]).strip())


async def cmd_export(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    rebuild_exports()
    chat_id = update.effective_chat.id
    await send_document_bytes(context, chat_id, (SETTINGS.export_dir / "index.md").read_text(encoding="utf-8"), "index.md")
    await send_nonempty_folder_exports(context, chat_id)


async def cmd_favorites(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    rebuild_exports()
    await send_document_bytes(context, update.effective_chat.id, render_favorites(), "favorites.md")
    await send_document_bytes(context, update.effective_chat.id, render_favorite_links(), "favorites_links.md")


def get_reply_target_record(msg: Any) -> Optional[dict[str, Any]]:
    if not msg or not getattr(msg, "reply_to_message", None):
        return None
    target = msg.reply_to_message
    return get_record_by_message(msg.chat.id, target.message_id) or get_record_by_bot_message(msg.chat.id, target.message_id)


async def cmd_keep(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    if not msg or not msg.reply_to_message:
        await msg.reply_text("Ответь этой командой на сообщение, которое нужно добавить в Избранные.")  # type: ignore[union-attr]
        return
    rec = get_reply_target_record(msg)
    if rec is None:
        await msg.reply_text("Не нашёл это сообщение в базе.")  # type: ignore[union-attr]
        return
    rec["favorite"] = True
    rec["favorite_at"] = now_local().isoformat(timespec="seconds")
    if rec.get("source_link"):
        rec["favorite_source_link"] = rec["source_link"]
    upsert_record(rec)
    fav_root = SETTINGS.base_dir / "favorites" / rec["item_id"]
    fav_root.mkdir(parents=True, exist_ok=True)
    src_note = Path(rec.get("note_path", ""))
    src_meta = Path(rec.get("item_root", "")) / "metadata.json"
    if src_note.exists():
        shutil.copy2(src_note, fav_root / "note.md")
    if src_meta.exists():
        shutil.copy2(src_meta, fav_root / "metadata.json")
    write_json(
        fav_root / "favorite.json",
        {
            "item_id": rec["item_id"],
            "item_root": rec.get("item_root", ""),
            "source_link": rec.get("source_link", ""),
            "forward_source": rec.get("forward_source", ""),
            "title": rec.get("title", ""),
            "favorite_at": rec.get("favorite_at", ""),
        },
    )
    rebuild_exports()
    await msg.reply_text("⭐ Добавлено в Избранные.")  # type: ignore[union-attr]


async def cmd_takedown(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    if not msg or not msg.reply_to_message:
        await msg.reply_text("Ответь этой командой на сообщение, которое нужно убрать из Избранных.")  # type: ignore[union-attr]
        return
    rec = get_reply_target_record(msg)
    if rec is None or not rec.get("favorite"):
        await msg.reply_text("Сообщение не было в избранном.")  # type: ignore[union-attr]
        return
    rec["favorite"] = False
    rec.pop("favorite_at", None)
    rec.pop("favorite_source_link", None)
    upsert_record(rec)
    fav_root = SETTINGS.base_dir / "favorites" / rec["item_id"]
    if fav_root.exists():
        shutil.rmtree(fav_root, ignore_errors=True)
    rebuild_exports()
    await msg.reply_text("⭐ Убрано из Избранных.")  # type: ignore[union-attr]


async def cmd_cleanup(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    removed = cleanup_old_data()
    await update.message.reply_text(f"Очистка выполнена. Удалено записей: {removed}")


async def cmd_delete(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    rec = get_reply_target_record(msg) if msg else None
    if rec is None:
        await msg.reply_text("Ответь этой командой на сохранённое сообщение.")  # type: ignore[union-attr]
        return
    removed = delete_item_everywhere(rec)
    await msg.reply_text(f"Удалено из всех баз. Снесено объектов: {removed}")  # type: ignore[union-attr}


def delete_item_everywhere(rec: dict[str, Any]) -> int:
    item_id = rec.get("item_id")
    removed = 0
    root = Path(rec.get("item_root", ""))
    if root.exists():
        shutil.rmtree(root, ignore_errors=True)
        removed += 1
    fav_root = SETTINGS.base_dir / "favorites" / str(item_id)
    if fav_root.exists():
        shutil.rmtree(fav_root, ignore_errors=True)
        removed += 1
    remove_draft(str(item_id))
    delete_record(str(item_id))
    rebuild_exports()
    return removed


async def send_document_bytes(context: ContextTypes.DEFAULT_TYPE, chat_id: int, content: str, filename: str) -> None:
    safe_content = (content or "").strip()
    if not safe_content:
        safe_content = "_Пусто._\n"
    data = io.BytesIO(safe_content.encode("utf-8"))
    data.name = filename
    await context.bot.send_document(chat_id=chat_id, document=InputFile(data, filename=filename))


async def send_nonempty_folder_exports(context: ContextTypes.DEFAULT_TYPE, chat_id: int) -> int:
    cfg = load_folder_config()
    counts = folder_usage_counts()
    sent = 0
    for group in ("general", "links"):
        for folder in cfg[group]:
            if counts.get(folder["id"], 0) <= 0:
                continue
            await send_document_bytes(context, chat_id, render_folder(folder["id"]), f"folder_{folder['id']}.md")
            await send_document_bytes(context, chat_id, render_folder_links(folder["id"]), f"folder_{folder['id']}_links.md")
            sent += 2
    return sent


def build_prompt_for_record(meta: dict[str, Any]) -> str:
    return (
        "Сохранил материал как черновик.\n"
        f"Теперь выбери папку для: {meta['title']}\n"
        "После выбора я добавлю это в базу знаний."
    )


def infer_folder_mode(message: Any, urls: list[str]) -> bool:
    combined = "\n".join(filter(None, [getattr(message, "text", "") or "", getattr(message, "caption", "") or ""])).strip()
    if not urls:
        return False
    stripped = combined
    for u in urls:
        stripped = stripped.replace(u, "")
        stripped = stripped.replace(normalize_url_token(u), "")
    stripped = re.sub(r"\s+", " ", stripped).strip()
    return len(stripped) <= 30


async def process_media_text_file(
    context: ContextTypes.DEFAULT_TYPE,
    message: Any,
    paths: ItemPaths,
    meta: dict[str, Any],
    file_id: str,
    filename: str,
    kind: str,
) -> None:
    src = paths.raw / filename
    await download_telegram_file(context, file_id, src)
    meta["original_file"] = str(src)
    ext_text = extract_text_from_file(src)
    sections: list[tuple[str, str]] = []
    if meta.get("text"):
        sections.append(("Message text", meta["text"]))
    if meta.get("caption"):
        sections.append(("Caption", meta["caption"]))
    if ext_text:
        sections.append(("File text", ext_text[:20000]))
        meta["extracted_text"] = ext_text[:20000]
    combined = "\n\n".join(x for _, x in sections if x).strip()
    if SETTINGS.enable_ollama and combined:
        summ = maybe_summary(combined, meta["title"], context=f"kind={kind}")
        if summ:
            sections.append(("Summary", summ))
            meta["summary"] = summ
    if kind == "document" and src.suffix.lower() == ".pdf" and fitz is None:
        sections.append(("Warning", "PDF text extraction may be limited because PyMuPDF is unavailable."))
    write_text(paths.note_path, build_note(meta, sections or [("Content", "_empty_")]))


async def handle_photo(
    context: ContextTypes.DEFAULT_TYPE,
    message: Any,
    paths: ItemPaths,
    meta: dict[str, Any],
    large_media: bool,
) -> None:
    photo = message.photo[-1]
    filename = f"photo_{photo.file_unique_id}.jpg"
    src = paths.raw / filename
    await download_telegram_file(context, photo.file_id, src)
    meta["original_file"] = str(src)
    sections: list[tuple[str, str]] = []
    if meta.get("text"):
        sections.append(("Caption", meta["text"]))
    ocr_text = await asyncio.to_thread(ocr_image, src)
    if ocr_text:
        sections.append(("OCR", ocr_text[:20000]))
        meta["ocr_text"] = ocr_text[:20000]
    if meta.get("links"):
        sections.append(("Links", "\n".join(f"- {u}" for u in meta["links"])))
    if large_media:
        meta["large_media"] = True
        sections.append(("Media", "Large media stored without extra processing."))
    write_text(paths.note_path, build_note(meta, sections or [("Photo", "_empty_")]))


async def handle_audio_like(
    context: ContextTypes.DEFAULT_TYPE,
    message: Any,
    paths: ItemPaths,
    meta: dict[str, Any],
    file_id: str,
    filename: str,
    large_media: bool,
    label: str = "Transcript",
) -> None:
    src = paths.raw / filename
    await download_telegram_file(context, file_id, src)
    meta["original_file"] = str(src)
    sections: list[tuple[str, str]] = []
    if meta.get("text"):
        sections.append(("Text", meta["text"]))
    if large_media:
        meta["large_media"] = True
        sections.append(("Media", "Large media stored without transcription."))
    else:
        wav = paths.processed / f"{src.stem}.wav"
        if await asyncio.to_thread(ffmpeg_extract_audio, src, wav):
            transcript = await asyncio.to_thread(transcribe_audio, wav)
            if transcript:
                sections.append((label, transcript[:30000]))
                meta["transcript"] = transcript[:30000]
    if meta.get("links"):
        sections.append(("Links", "\n".join(f"- {u}" for u in meta["links"])))
    write_text(paths.note_path, build_note(meta, sections or [("Audio", "_empty_")]))


async def handle_video(
    context: ContextTypes.DEFAULT_TYPE,
    message: Any,
    paths: ItemPaths,
    meta: dict[str, Any],
    large_media: bool,
) -> None:
    video = message.video
    filename = f"video_{video.file_unique_id}.mp4"
    src = paths.raw / filename
    await download_telegram_file(context, video.file_id, src)
    meta["original_file"] = str(src)
    sections: list[tuple[str, str]] = []
    if meta.get("text"):
        sections.append(("Caption", meta["text"]))
    if large_media:
        meta["large_media"] = True
        sections.append(("Media", "Large media stored without transcription."))
    else:
        wav = paths.processed / f"{src.stem}.wav"
        if await asyncio.to_thread(ffmpeg_extract_audio, src, wav):
            transcript = await asyncio.to_thread(transcribe_audio, wav)
            if transcript:
                sections.append(("Transcript", transcript[:30000]))
                meta["transcript"] = transcript[:30000]
    if meta.get("links"):
        sections.append(("Links", "\n".join(f"- {u}" for u in meta["links"])))
    write_text(paths.note_path, build_note(meta, sections or [("Video", "_empty_")]))


async def handle_document(
    context: ContextTypes.DEFAULT_TYPE,
    message: Any,
    paths: ItemPaths,
    meta: dict[str, Any],
    large_media: bool,
) -> None:
    doc = message.document
    filename = doc.file_name or f"document_{doc.file_unique_id}"
    src = paths.raw / filename
    await download_telegram_file(context, doc.file_id, src)
    meta["original_file"] = str(src)
    sections: list[tuple[str, str]] = []
    if meta.get("text"):
        sections.append(("Caption", meta["text"]))
    if src.suffix.lower() in {".pdf", ".docx", ".txt", ".md", ".csv", ".json", ".xml", ".html", ".htm", ".py", ".yml", ".yaml", ".ini", ".toml"}:
        text = await asyncio.to_thread(extract_text_from_file, src)
        if text:
            sections.append(("File text", text[:30000]))
            meta["extracted_text"] = text[:30000]
    if large_media:
        meta["large_media"] = True
        sections.append(("Media", "Large media stored without extra processing."))
    if meta.get("links"):
        sections.append(("Links", "\n".join(f"- {u}" for u in meta["links"])))
    write_text(paths.note_path, build_note(meta, sections or [("Document", "_empty_")]))


async def handle_text(
    message: Any,
    paths: ItemPaths,
    meta: dict[str, Any],
) -> None:
    combined = (meta.get("text") or "").strip()
    urls = meta.get("links") or []
    sections: list[tuple[str, str]] = []
    if combined:
        sections.append(("Text", combined))
    if urls:
        sections.append(("Links", "\n".join(f"- {u}" for u in urls)))
    write_text(paths.note_path, build_note(meta, sections or [("Text", "_empty_")]))


async def save_message_to_store(update: Update, context: ContextTypes.DEFAULT_TYPE, force_delete_reply: bool = False) -> None:
    message = update.effective_message
    chat = update.effective_chat
    if message is None or chat is None:
        return

    if not force_delete_reply and getattr(message, "reply_to_message", None):
        text = (message.text or message.caption or "").strip().lower()
        if text in {"delete bot", "deletebot", "/delete", "/delete bot"}:
            rec = get_reply_target_record(message)
            if rec is not None:
                deleted = delete_item_everywhere(rec)
                await message.reply_text(f"Удалено из всех баз. Снесено объектов: {deleted}")
                return

    chat_id = chat.id
    if chat_id in PENDING_FILE and message.text and not message.text.startswith("/"):
        pending_kind = PENDING_FILE.pop(chat_id)
        await export_period(update, context, pending_kind, message.text.strip())
        return

    kind = detect_kind(message)
    text = "\n".join(filter(None, [message.text or "", message.caption or ""]))
    entities = getattr(message, "entities", None) or getattr(message, "caption_entities", None)
    urls = extract_urls_from_message(text, entities)
    local_dt = normalize_dt(message.date)
    day_key = local_dt.strftime("%Y-%m-%d")
    week_key = week_key_for_date(local_dt.date())
    month_key = month_key_for_date(local_dt.date())
    source_link = build_source_link(chat, message.message_id)
    forward_source, forward_link = extract_forward_source(message)
    item_id = build_item_id(chat.id, message.message_id, kind, local_dt)
    paths = ItemPaths.create(local_dt, item_id, kind)

    folder_group_guess = "links" if infer_folder_mode(message, urls) else "general"
    meta: dict[str, Any] = {
        "item_id": item_id,
        "kind": kind,
        "status": "pending",
        "local_iso": local_dt.isoformat(timespec="seconds"),
        "day_key": day_key,
        "week_key": week_key,
        "month_key": month_key,
        "chat_id": str(getattr(chat, "id", "")),
        "chat_type": getattr(chat, "type", "") or "",
        "chat_title": getattr(chat, "title", None) or getattr(chat, "full_name", "") or "",
        "message_id": message.message_id,
        "source_link": source_link,
        "forward_source": forward_source,
        "forward_link": forward_link,
        "tg_link": source_link,
        "title": note_title(kind, local_dt, message, text or ""),
        "large_media": is_large_media(message, kind),
        "original_file": "",
        "item_root": str(paths.root),
        "note_path": str(paths.note_path),
        "links": urls[:],
        "favorite": False,
        "bot_message_id": None,
        "folder_id": "",
        "folder_name": "",
        "folder_group": folder_group_guess,
        "text": text,
        "content_type": kind,
    }

    try:
        if kind == "text":
            await handle_text(message, paths, meta)
        elif kind == "photo":
            await handle_photo(context, message, paths, meta, meta["large_media"])
        elif kind in {"voice", "audio"}:
            if kind == "voice":
                file_id = message.voice.file_id
                name = f"voice_{message.voice.file_unique_id}.ogg"
            else:
                file_id = message.audio.file_id
                ext = Path(message.audio.file_name or "").suffix or ".mp3"
                name = f"audio_{message.audio.file_unique_id}{ext}"
            await handle_audio_like(context, message, paths, meta, file_id, name, meta["large_media"], label="Transcript")
        elif kind == "video":
            await handle_video(context, message, paths, meta, meta["large_media"])
        elif kind == "document":
            await handle_document(context, message, paths, meta, meta["large_media"])
        else:
            await handle_text(message, paths, meta)

        write_json(paths.metadata_path, meta)
        upsert_draft(dict(meta))
        prompt = build_prompt_for_record(meta)
        PENDING_FOLDER_SELECTION[chat.id] = item_id
        confirm = await context.bot.send_message(chat_id=chat.id, text=prompt, reply_markup=folders_keyboard())
        meta["bot_message_id"] = confirm.message_id
        write_json(paths.metadata_path, meta)
        upsert_draft(dict(meta))
        rebuild_exports()
        if should_run_daily_cleanup():
            cleanup_old_data()
    except Exception:
        logger.exception("Processing failed")
        write_json(paths.metadata_path, meta)
        upsert_draft(dict(meta))
        await context.bot.send_message(
            chat_id=chat.id,
            text="⚠️ Ошибка обработки. Материал сохранён как черновик. Выбери папку ещё раз позже.",
            reply_markup=folders_keyboard(),
        )


async def apply_folder_selection(update: Update, context: ContextTypes.DEFAULT_TYPE, item_id: str, folder: dict[str, str]) -> None:
    chat = update.effective_chat
    message = update.effective_message
    if chat is None or message is None:
        return
    draft = get_draft(item_id)
    if not draft:
        PENDING_FOLDER_SELECTION.pop(chat.id, None)
        await message.reply_text("Черновик не найден или уже сохранён.")
        return
    draft["status"] = "saved"
    draft["folder_id"] = folder["id"]
    draft["folder_name"] = folder["name"]
    draft["folder_group"] = folder_group(folder["id"])
    upsert_record(dict(draft))
    remove_draft(item_id)
    PENDING_FOLDER_SELECTION.pop(chat.id, None)
    rebuild_exports()
    await message.reply_text(f"✅ Сохранено в папку: {folder['name']}")


async def try_handle_pending_folder_selection(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    message = update.effective_message
    chat = update.effective_chat
    if message is None or chat is None:
        return False
    item_id = PENDING_FOLDER_SELECTION.get(chat.id)
    if not item_id:
        return False
    text = (message.text or message.caption or "").strip()
    if not text or text.startswith("/"):
        return False
    if text == "➕ Новая папка":
        await message.reply_text("Чтобы создать свою папку, напиши:\n/newfolder Название папки")
        return True
    folder = find_folder_by_name(text)
    if folder is None:
        cfg = load_folder_config()
        available = [f["name"] for f in cfg["links"]] + [f["name"] for f in cfg["general"]]
        await message.reply_text("Нажми одну из кнопок ниже. Доступные папки:\n" + "\n".join(f"- {name}" for name in available))
        return True
    await apply_folder_selection(update, context, item_id, folder)
    return True


async def try_handle_pending_folder_delete(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    message = update.effective_message
    chat = update.effective_chat
    if message is None or chat is None:
        return False
    if not PENDING_FOLDER_DELETE.get(chat.id):
        return False
    text = (message.text or message.caption or "").strip()
    if not text or text.startswith("/"):
        return False
    if text == "✖️ Отмена":
        PENDING_FOLDER_DELETE.pop(chat.id, None)
        await message.reply_text("Удаление папки отменено.")
        return True
    folder = find_folder_by_name(text)
    if folder is None:
        cfg = load_folder_config()
        available = [f["name"] for f in cfg["links"]] + [f["name"] for f in cfg["general"]]
        await message.reply_text("Выбери папку из списка. Доступные папки:\n" + "\n".join(f"- {name}" for name in available))
        return True
    removed_cfg, records_updated = delete_folder(folder["id"])
    PENDING_FOLDER_DELETE.pop(chat.id, None)
    if not removed_cfg:
        await message.reply_text("Папка не найдена.")
        return True
    await message.reply_text(f"🗑 Папка удалена: {folder['name']}\nСнята привязка у файлов: {records_updated}")
    return True


async def process_non_command_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        if await try_handle_pending_folder_delete(update, context):
            return
        if await try_handle_pending_folder_selection(update, context):
            return
        await save_message_to_store(update, context)
    except Exception:
        logger.exception("process_non_command_message crashed: %s", update)
        await update.effective_message.reply_text("⚠️ Ошибка при обработке сообщения.")


async def cb_folder_choice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None:
        return
    try:
        await query.answer("Используй кнопки ниже", show_alert=False)
    except Exception:
        logger.exception("Legacy callback handler failed")


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    err = getattr(context, "error", None)
    if err is None:
        logger.error("Unhandled exception during update handling: unknown error")
        return
    tb = "".join(traceback.format_exception(type(err), err, err.__traceback__))
    logger.error("Unhandled exception during update handling\n%s", tb)
    if isinstance(update, Update):
        text = f"⚠️ Ошибка бота.\n{type(err).__name__}: {err}"
        if len(text) > 3500:
            text = text[:3500] + "…"
        try:
            if update.effective_message is not None:
                await update.effective_message.reply_text(text)
        except Exception:
            pass


def main() -> None:
    ensure_dirs()
    load_folder_config()
    if not SETTINGS.bot_token:
        raise SystemExit("BOT_TOKEN is missing. Put it into .env first.")
    app: Application = ApplicationBuilder().token(SETTINGS.bot_token).build()

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("folders", cmd_folders))
    app.add_handler(CommandHandler("newfolder", cmd_newfolder))
    app.add_handler(CommandHandler("delfolder", cmd_delfolder))
    app.add_handler(CommandHandler("deletefolder", cmd_delfolder))
    app.add_handler(CommandHandler("file", cmd_file))
    app.add_handler(CommandHandler("export", cmd_export))
    app.add_handler(CommandHandler("favorites", cmd_favorites))
    app.add_handler(CommandHandler("fav", cmd_favorites))
    app.add_handler(CommandHandler("keep", cmd_keep))
    app.add_handler(CommandHandler("takedown", cmd_takedown))
    app.add_handler(CommandHandler("cleanup", cmd_cleanup))
    app.add_handler(CommandHandler("delete", cmd_delete))
    app.add_handler(MessageHandler(filters.ALL & ~filters.COMMAND, process_non_command_message))
    app.add_error_handler(on_error)

    logger.info("TG Vault Bot started. Base dir: %s", SETTINGS.base_dir)
    logger.info("NotebookLM exports: %s", SETTINGS.export_dir)

    if should_run_daily_cleanup():
        cleanup_old_data()
        rebuild_exports()

    app.run_polling(close_loop=False)


if __name__ == "__main__":
    main()
