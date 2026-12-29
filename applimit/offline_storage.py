"""Local-first container snapshots for running OpenWiki on a local server.

Azure is a read fallback in this mode. Local edits survive refreshes and can
be uploaded explicitly using push; public sharing is managed separately.
"""
from __future__ import annotations

import hashlib
from contextlib import closing, contextmanager
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace


def enabled() -> bool:
    return os.environ.get("OPENWIKI_STORAGE_MODE", "").lower() == "local-first"


class LocalFirstService:
    def __init__(self, remote_factory):
        self.remote_factory = remote_factory

    def get_container_client(self, name):
        return LocalFirstContainer(name, self.remote_factory)


class LocalFirstContainer:
    def __init__(self, name, remote_factory):
        self.name = name
        self.remote_factory = remote_factory
        # Namespace by account and container, never by credentials or blob paths.
        conn = os.environ.get("APPLIMIT_AZURE_STORAGE_CONNECTION_STRING") or os.environ.get("AZURE_STORAGE_CONNECTION_STRING", "")
        fields = dict(part.split("=", 1) for part in conn.split(";") if "=" in part)
        account = fields.get("AccountName") or os.environ.get("APPLIMIT_AZURE_STORAGE_ACCOUNT") or os.environ.get("AZURE_STORAGE_ACCOUNT", "default")
        key = hashlib.sha256(f"{account}/{name}".encode()).hexdigest()
        root = Path(os.environ.get("OPENWIKI_OFFLINE_DIR", "wiki-data/offline"))
        root.mkdir(parents=True, exist_ok=True)
        self.path = root / f"{key}.sqlite3"
        with self.connect() as db:
            db.execute("CREATE TABLE IF NOT EXISTS blobs (name TEXT PRIMARY KEY, data BLOB NOT NULL, content_type TEXT, etag TEXT, dirty INTEGER NOT NULL DEFAULT 0)")
            db.execute("CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT)")

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=30)
        try:
            with db:
                yield db
        finally:
            db.close()

    def remote(self):
        if os.environ.get("OPENWIKI_OFFLINE_ONLY") == "1":
            raise RuntimeError("Cloud access is disabled in the local desktop app.")
        return self.remote_factory().get_container_client(self.name)

    def create_container(self):
        pass

    def get_blob_client(self, name):
        return LocalFirstBlob(self, name)

    def download_blob(self, name, **kwargs):
        return self.get_blob_client(name).download_blob(**kwargs)

    def upload_blob(self, name, data, **kwargs):
        return self.get_blob_client(name).upload_blob(data, **kwargs)

    def list_blobs(self, name_starts_with=""):
        # A completed snapshot is authoritative until explicitly refreshed.
        with self.connect() as db:
            complete = db.execute("SELECT value FROM metadata WHERE key='synced_at'").fetchone()
            names = {row[0] for row in db.execute("SELECT name FROM blobs") if row[0].startswith(name_starts_with)}
        if not complete and os.environ.get("OPENWIKI_OFFLINE_ONLY") != "1":
            try:
                names.update(blob.name for blob in self.remote().list_blobs(name_starts_with=name_starts_with))
            except Exception:
                if not names:
                    raise
        return [SimpleNamespace(name=name) for name in sorted(names)]

    def sync(self, progress=None):
        """Atomically refresh the snapshot. A failed download leaves it intact."""
        from datetime import datetime, timezone
        remote = self.remote()
        # Separate staging database: network calls never hold the local write lock.
        with TemporaryDirectory(prefix="sync-", dir=self.path.parent) as directory:
            staging_path = str(Path(directory) / "incoming.sqlite3")
            with closing(sqlite3.connect(staging_path)) as staging:
                with staging:
                    staging.execute("CREATE TABLE incoming (name TEXT PRIMARY KEY, data BLOB, content_type TEXT, etag TEXT)")
                    for index, item in enumerate(remote.list_blobs(), 1):
                        with self.connect() as db:
                            old = db.execute("SELECT data, content_type, etag, dirty FROM blobs WHERE name=?", (item.name,)).fetchone()
                        # Azure list responses omit quotes present on download ETags.
                        etag = str(getattr(item, "etag", "") or "").strip('"')
                        if old and old[3]:
                            continue
                        if old and etag and str(old[2] or "").strip('"') == etag:
                            raw, media = old[0], old[1]
                        else:
                            download = remote.get_blob_client(item.name).download_blob()
                            raw = download.readall()
                            media = getattr(getattr(download.properties, "content_settings", None), "content_type", None)
                            etag = str(getattr(download.properties, "etag", "") or "").strip('"')
                        staging.execute("INSERT INTO incoming VALUES (?, ?, ?, ?)", (item.name, raw, media, etag))
                        if progress and index % 50 == 0:
                            progress(index)
            with self.connect() as db:
                db.execute("ATTACH DATABASE ? AS staging", (staging_path,))
                db.execute("DELETE FROM blobs WHERE dirty=0")
                db.execute("INSERT OR IGNORE INTO blobs SELECT name, data, content_type, etag, 0 FROM staging.incoming")
                db.execute("INSERT OR REPLACE INTO metadata VALUES ('synced_at', ?)", (datetime.now(timezone.utc).isoformat(),))
        return self.status()

    def status(self):
        with self.connect() as db:
            count, dirty, size = db.execute("SELECT count(*), coalesce(sum(dirty), 0), coalesce(sum(length(data)), 0) FROM blobs").fetchone()
            synced = db.execute("SELECT value FROM metadata WHERE key='synced_at'").fetchone()
        return {"container": self.name, "path": str(self.path.resolve()), "blobs": count, "local_edits": dirty, "bytes": size, "synced_at": synced[0] if synced else None}

    def push(self, dry_run=False):
        """Upload wiki changes without changing public sharing or private recall data."""
        import json
        from azure.core import MatchConditions
        from azure.core.exceptions import ResourceNotFoundError, ResourceExistsError, ResourceModifiedError
        from azure.storage.blob import ContentSettings
        allowed = ("pages/", "folders/", "images/", "files/", "html-apps/", "videos/", "read-progress/")
        with self.connect() as db:
            rows = [row for row in db.execute("SELECT name,data,content_type,etag FROM blobs WHERE dirty=1") if row[0].startswith(allowed)]
        # Assets precede pages; folder links are uploaded last.
        rows.sort(key=lambda row: (2 if row[0].startswith("folders/") else 1 if row[0].startswith("pages/") else 0, row[0]))
        result = {"uploaded": [], "conflicts": [], "failed": [], "pending": [row[0] for row in rows], "dry_run": dry_run}
        if dry_run or not rows:
            return result
        remote = self.remote()
        for name, raw, media, base_etag in rows:
            problems = result["conflicts"] + result["failed"]
            if (name.startswith("folders/") and problems) or (name.startswith("pages/") and any(not item.startswith(("pages/", "folders/")) for item in problems)):
                result["failed"].append(name)
                continue
            try:
                client = remote.get_blob_client(name)
                try:
                    download = client.download_blob()
                    remote_raw, remote_etag = download.readall(), download.properties.etag
                except ResourceNotFoundError:
                    remote_raw, remote_etag = None, None
                payload = raw
                if remote_raw is not None and remote_raw != raw:
                    if name == "folders/tree.json" and not base_etag:
                        # Legacy overlays lack a base version. Only add new IDs;
                        # never replace existing remote folders or links blindly.
                        local_tree, remote_tree = json.loads(raw), json.loads(remote_raw)
                        for key in ("folders", "links"):
                            existing = {item["id"]: item for item in remote_tree.get(key, [])}
                            for item in local_tree.get(key, []):
                                if item["id"] in existing and existing[item["id"]] != item:
                                    raise ResourceModifiedError("Folder changed on both sides")
                                existing[item["id"]] = item
                            remote_tree[key] = list(existing.values())
                        payload = json.dumps(remote_tree, ensure_ascii=False).encode()
                    elif name.startswith("pages/") and not base_etag:
                        local_page, remote_page = json.loads(raw), json.loads(remote_raw)
                        progress_keys = {"exam_statuses", "flashcard_statuses", "updated_at"}
                        if any(local_page.get(key) != remote_page.get(key) for key in (set(local_page) | set(remote_page)) - progress_keys):
                            raise ResourceModifiedError("Page content differs without a base version")
                        def add_only(target, source):
                            for key, value in source.items():
                                if key not in target:
                                    target[key] = value
                                elif isinstance(value, dict) and isinstance(target[key], dict):
                                    add_only(target[key], value)
                                elif target[key] != value:
                                    raise ResourceModifiedError("Progress changed on both sides")
                        for key in ("exam_statuses", "flashcard_statuses"):
                            if key in local_page:
                                add_only(remote_page.setdefault(key, {}), local_page[key])
                        if "updated_at" in local_page:
                            remote_page["updated_at"] = max(local_page["updated_at"], remote_page.get("updated_at", ""))
                        payload = json.dumps(remote_page, ensure_ascii=False).encode()
                    elif not base_etag or str(base_etag).strip('"') != str(remote_etag).strip('"'):
                        raise ResourceModifiedError("Remote content changed")
                if remote_raw is None and base_etag:
                    raise ResourceModifiedError("Remote content deleted")
                if remote_raw != payload:
                    options = {"overwrite": remote_raw is not None, "content_settings": ContentSettings(content_type=media or "application/octet-stream")}
                    if remote_etag:
                        options.update(etag=remote_etag, match_condition=MatchConditions.IfNotModified)
                    response = client.upload_blob(payload, **options)
                    remote_etag = response["etag"]
                with self.connect() as db:
                    # An edit made while uploading remains pending, with the new base.
                    db.execute("UPDATE blobs SET etag=CASE WHEN data=? OR ?=? THEN ? ELSE etag END, dirty=CASE WHEN data=? THEN 0 ELSE 1 END, data=CASE WHEN data=? THEN ? ELSE data END WHERE name=?", (raw, raw, payload, remote_etag, raw, raw, payload, name))
                result["uploaded"].append(name)
            except (ResourceModifiedError, ResourceExistsError):
                result["conflicts"].append(name)
            except Exception:
                result["failed"].append(name)
        return result


class LocalFirstBlob:
    def __init__(self, container, name):
        self.container, self.name = container, name

    def _load(self):
        with self.container.connect() as db:
            row = db.execute("SELECT data, content_type FROM blobs WHERE name=?", (self.name,)).fetchone()
        if row is None:
            if os.environ.get("OPENWIKI_OFFLINE_ONLY") == "1":
                from azure.core.exceptions import ResourceNotFoundError
                raise ResourceNotFoundError("This item is not in the local snapshot.")
            download = self.container.remote().get_blob_client(self.name).download_blob()
            raw = download.readall()
            media = getattr(getattr(download.properties, "content_settings", None), "content_type", None)
            with self.container.connect() as db:
                db.execute("INSERT OR IGNORE INTO blobs VALUES (?, ?, ?, ?, 0)", (self.name, raw, media, str(getattr(download.properties, "etag", "") or "")))
                row = db.execute("SELECT data, content_type FROM blobs WHERE name=?", (self.name,)).fetchone()
        return row

    def download_blob(self, offset=0, length=None, **kwargs):
        raw, media = self._load()
        data = raw[offset:] if length is None else raw[offset:offset + length]
        return SimpleNamespace(readall=lambda: data, properties=SimpleNamespace(size=len(raw), content_settings=SimpleNamespace(content_type=media)))

    def get_blob_properties(self):
        raw, media = self._load()
        return SimpleNamespace(size=len(raw), content_settings=SimpleNamespace(content_type=media))

    def upload_blob(self, data, overwrite=False, content_type=None, **kwargs):
        raw = data.read() if hasattr(data, "read") else data
        if isinstance(raw, str):
            raw = raw.encode()
        with self.container.connect() as db:
            if overwrite:
                db.execute("INSERT INTO blobs VALUES (?, ?, ?, NULL, 1) ON CONFLICT(name) DO UPDATE SET data=excluded.data, content_type=excluded.content_type, dirty=1", (self.name, raw, content_type))
            else:
                try:
                    db.execute("INSERT INTO blobs VALUES (?, ?, ?, NULL, 1)", (self.name, raw, content_type))
                except sqlite3.IntegrityError:
                    from azure.core.exceptions import ResourceExistsError
                    raise ResourceExistsError("Local record already exists") from None
