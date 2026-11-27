from datetime import datetime, timezone
from itertools import count
import logging
from pathlib import Path
import re
import time

import requests

from slack_export_storage import atomic_output, read_json, write_json


def channel_attachments(messages):
    files = {}
    for message in messages:
        for attachment in message.get("files") or ():
            file_id = attachment.get("id") or attachment.get("name") or "file"
            if file_id not in files or attachment_url(attachment):
                files[file_id] = attachment
    return files


def attachment_url(attachment):
    return attachment.get("url_private_download") or attachment.get("url_private")


def safe_component(value):
    sanitized = re.sub(r'[\\/*?:"<>|\x00-\x1f]', "_", str(value))
    return sanitized if sanitized not in {"", ".", ".."} else "file"


def available_path(files_dir, original_name, timestamp, file_id, reserved_paths):
    name = safe_component(original_name)
    destination = files_dir / name
    if destination not in reserved_paths and not destination.exists():
        return destination

    folder = files_dir / safe_component(timestamp or file_id)
    destination = folder / name
    for suffix in count(1):
        if destination not in reserved_paths and not destination.exists():
            return destination
        destination = folder / f"{suffix}_{name}"


def manifest_destination(files_dir, entry):
    if not entry or not entry.get("saved_path"):
        return None
    relative_path = Path(entry["saved_path"])
    if relative_path.is_absolute() or ".." in relative_path.parts:
        return None
    return files_dir / relative_path


def download_file(url, token, destination, manifest_path, updated_manifest):
    if not url:
        return "Missing Slack download URL"

    headers = {"Authorization": f"Bearer {token}"}
    try:
        with requests.get(url, headers=headers, timeout=30, stream=True) as response:
            if response.status_code != 200:
                return f"HTTP {response.status_code}"
            destination.parent.mkdir(parents=True, exist_ok=True)
            with atomic_output(destination, "wb") as handle:
                for chunk in response.iter_content(chunk_size=8192):
                    if chunk:
                        handle.write(chunk)
                # An interrupted rename can be retried at the same path. A
                # manifest entry counts as downloaded only if that file exists.
                write_json(manifest_path, updated_manifest)
    except requests.RequestException as exc:
        return type(exc).__name__
    return None


def attachment_timestamps(attachment):
    timestamp = attachment.get("created") or attachment.get("timestamp") or int(time.time())
    timestamp = str(timestamp)
    raw_ts, separator, _ = timestamp.partition(".")
    return {"raw_ts": raw_ts, "actual_ts": timestamp if separator else f"{raw_ts}.000000"}


def sync_attachments(messages, channel_dir, root_dir, token, *, dry_run=False):
    attachments = channel_attachments(messages)
    if not attachments:
        return 0, 0

    files_dir = channel_dir / "files"
    manifest_path = channel_dir / "manifest.json"
    manifest = read_json(manifest_path, {})
    saved_paths = {
        entry.get("id", key): manifest_destination(files_dir, entry)
        for key, entry in manifest.items()
    }
    if dry_run:
        pending = 0
        for file_id in attachments:
            path = saved_paths.get(file_id)
            if path is None or not path.is_file():
                pending += 1
        logging.info("[DRY RUN] Would attempt %d attachments for %s.", pending, channel_dir.name)
        return 0, 0

    index_path = channel_dir / "downloaded_files.json"
    index = read_json(index_path, [])
    indexed_paths = {item.get("filepath") for item in index}
    index_additions = []
    failures = []
    downloaded = 0
    reserved_paths = set(saved_paths.values()) - {None}
    for file_id, attachment in attachments.items():
        original_name = attachment.get("name") or file_id
        timestamp = attachment.get("created") or attachment.get("timestamp")
        destination = saved_paths.get(file_id)
        if destination is None or not destination.is_file():
            if destination is None or destination.exists():
                destination = available_path(files_dir, original_name, timestamp, file_id, reserved_paths)
            entry = {
                "saved_path": str(destination.relative_to(files_dir)),
                "original_name": original_name,
                "dir": str(destination.parent.relative_to(files_dir)),
                "ts": timestamp,
                "id": file_id,
            }
            error = download_file(
                attachment_url(attachment), token, destination, manifest_path, {**manifest, file_id: entry}
            )
            if error:
                logging.warning("Attachment %s in %s failed: %s", file_id, channel_dir.name, error)
                failures.append({
                    "id": file_id,
                    "name": original_name,
                    "intended_path": str(destination.relative_to(root_dir)),
                    **attachment_timestamps(attachment),
                    "error": error,
                    "attempted_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                })
                continue
            downloaded += 1
            manifest[file_id] = entry
            reserved_paths.add(destination)

        filepath = str(destination.relative_to(root_dir))
        if filepath not in indexed_paths:
            index_additions.append({
                "filepath": filepath,
                **attachment_timestamps(attachment),
                "permalink": attachment.get("permalink"),
                "permalink_public": attachment.get("permalink_public") or attachment.get("url"),
            })
            indexed_paths.add(filepath)

    if index_additions:
        write_json(index_path, index + index_additions)
    if failures:
        errors_path = channel_dir / "errors.json"
        write_json(errors_path, read_json(errors_path, []) + failures)
    return downloaded, len(failures)
