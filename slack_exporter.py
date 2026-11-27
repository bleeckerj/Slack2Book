import argparse
from contextlib import nullcontext
from datetime import datetime
from itertools import chain
import json
import logging
import os
from pathlib import Path
import ssl
import time
from urllib.error import URLError

from dotenv import load_dotenv
import requests
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

from slack_attachments import sync_attachments
from slack_export_storage import atomic_output, load_checkpoints, lock_export_root, read_json, write_json


class ExportError(RuntimeError):
    """An export could not be completed."""


def parse_args(argv):
    parser = argparse.ArgumentParser(description="Export Slack conversations and attachments")
    parser.add_argument("--output-dir", help="Directory where export data will be saved", default=os.getcwd())
    parser.add_argument("--export-config", help="Path to export_config.json")
    parser.add_argument("--dry-run", action="store_true", help="Preview the export without writing files or downloading attachments.")
    parser.add_argument("--skip-users", action="store_true", help="Skip fetching users and avatars.")
    parser.add_argument("--root-dir", help="Root directory for the export", default=os.getcwd())
    parser.add_argument("--messages-only", action="store_true", help="Only export messages, skip files and other data.")
    return parser.parse_args(argv)


def load_export_config(root_dir, config_path):
    path = Path(config_path) if config_path is not None else root_dir / "export_config.json"
    try:
        with path.open(encoding="utf-8") as handle:
            config = json.load(handle)
    except FileNotFoundError:
        if config_path is not None:
            raise
        return None

    channel_ids = config.get("channel_ids") if isinstance(config, dict) else None
    if not isinstance(channel_ids, list) or any(
        not isinstance(channel_id, str) or not channel_id.strip() for channel_id in channel_ids
    ):
        raise ValueError(f"{path} must contain a channel_ids list of channel IDs.")
    return set(channel_ids)


def robust_api_call(api_func, **kwargs):
    method_name = api_func.__name__
    channel_id = kwargs.get("channel")
    operation = f"{method_name} for {channel_id}" if channel_id else method_name
    retry_count = 0
    while True:
        try:
            response = api_func(**kwargs)
            if response is None:
                raise ExportError(f"{operation} returned no response.")
            return response
        except SlackApiError as exc:
            error = exc.response.get("error")
            if error != "ratelimited":
                raise ExportError(f"{operation} failed: {error or 'Slack API error'}") from exc
            headers = exc.response.headers
            retry_after = int(headers.get("Retry-After", headers.get("retry-after", 30)))
            logging.warning("Rate limited on %s. Retrying in %d seconds.", operation, retry_after)
            time.sleep(retry_after)
        except (ssl.SSLEOFError, URLError, requests.RequestException) as exc:
            retry_count += 1
            retry_after = min(60, 5 * retry_count)
            logging.warning("Connection error (%s) on %s. Retrying in %d seconds.", type(exc).__name__, operation, retry_after)
            time.sleep(retry_after)


def fetch_pages(api_func, key, *, page_delay=0, **options):
    cursor = None
    while True:
        started = time.monotonic()
        response = robust_api_call(api_func, cursor=cursor, **options)
        batch = response.get(key)
        if response.get("ok") is False or not isinstance(batch, list):
            raise ExportError(f"{api_func.__name__} returned an invalid response.")
        yield batch

        next_cursor = (response.get("response_metadata") or {}).get("next_cursor")
        if next_cursor:
            if next_cursor == cursor:
                raise ExportError(f"{api_func.__name__} returned a repeated pagination cursor.")
        elif key != "messages" or not response.get("has_more"):
            return
        else:
            if not batch or batch[-1]["ts"] == options.get("latest"):
                raise ExportError("Slack reported more history without a usable pagination boundary.")
            options["latest"] = batch[-1]["ts"]
        cursor = next_cursor or None
        if page_delay:
            time.sleep(max(0, page_delay - (time.monotonic() - started)))


def export_users(client, root_dir, *, dry_run):
    users = list(chain.from_iterable(fetch_pages(client.users_list, "members", limit=200)))
    if dry_run:
        logging.info("[DRY RUN] Would save %d users and their avatars.", len(users))
        return

    avatar_dir = root_dir / "avatars"
    avatar_dir.mkdir(parents=True, exist_ok=True)
    write_json(root_dir / "users.json", users)
    for user in users:
        profile = user.get("profile", {})
        image_url = profile.get("image_512") or profile.get("image_192")
        if image_url:
            try:
                with requests.get(image_url, timeout=10) as response:
                    if response.status_code == 200:
                        with atomic_output(avatar_dir / f"{user['id']}.jpg", "wb") as handle:
                            handle.write(response.content)
            except requests.RequestException as exc:
                logging.warning("Avatar download failed for %s: %s", user["id"], type(exc).__name__)


def sorted_messages(messages_by_ts):
    return sorted(messages_by_ts.values(), key=lambda message: float(message["ts"]))


def archive_channel(client, channel, channel_dir, checkpoint, *, dry_run):
    path = channel_dir / "messages.json"
    messages_by_ts = {message["ts"]: message for message in read_json(path, [])}
    latest_ts = max(messages_by_ts, key=float, default=None)
    backfilled = checkpoint.get("backfilled", False)
    incremental = backfilled and latest_ts is not None
    options = {"channel": channel["id"], "limit": 999}
    if incremental:
        options["oldest"] = latest_ts
    logging.info("%s history for %s.", "Updating" if incremental else "Backfilling", channel["name"])

    received = 0
    for batch in fetch_pages(client.conversations_history, "messages", page_delay=1.2, **options):
        for message in batch:
            timestamp = datetime.fromtimestamp(float(message["ts"]))
            messages_by_ts[message["ts"]] = {
                **message, "ts_human": timestamp.strftime("%Y-%m-%d %H:%M:%S")
            }
        received += len(batch)
        logging.info("Fetched %d messages for %s so far.", received, channel["name"])
        # Save initial backfill progress. A retry still requests the full
        # history because this channel has yet to get a completion checkpoint.
        if batch and not backfilled and not dry_run:
            channel_dir.mkdir(parents=True, exist_ok=True)
            write_json(path, sorted_messages(messages_by_ts))

    messages = sorted_messages(messages_by_ts)
    if not dry_run and (not path.exists() or (received and backfilled)):
        channel_dir.mkdir(parents=True, exist_ok=True)
        write_json(path, messages)
    return messages


def export_channels(client, channels, root_dir, token, args, checkpoints, checkpoint_path):
    failures = 0
    for channel in channels:
        channel_id = channel["id"]
        channel_name = channel["name"]
        channel_dir = root_dir / channel_name
        checkpoint = checkpoints.get(channel_id, {})
        try:
            messages = archive_channel(client, channel, channel_dir, checkpoint, dry_run=args.dry_run)
            if not args.dry_run:
                state = {"backfilled": True, "latest_ts": messages[-1]["ts"] if messages else None}
                if state != checkpoint:
                    write_json(checkpoint_path, {**checkpoints, channel_id: state})
                    checkpoints[channel_id] = state

            downloaded, pending = (0, 0) if args.messages_only else sync_attachments(
                messages, channel_dir, root_dir, token, dry_run=args.dry_run
            )
            failures += bool(pending)
            if args.dry_run:
                logging.info("[DRY RUN] Would save %d messages for %s.", len(messages), channel_name)
            else:
                logging.info(
                    "%s: %d messages, %d files downloaded, %d attachments pending.",
                    channel_name, len(messages), downloaded, pending,
                )
        except (ExportError, OSError, ValueError) as exc:
            logging.error("Export failed for %s: %s", channel_name, exc)
            failures += 1
        time.sleep(1)

    if failures:
        logging.error("Export incomplete for %d channel(s).", failures)
    return int(bool(failures))


def main(argv=None):
    args = parse_args(argv)
    root_dir = Path(args.root_dir).resolve()
    checkpoint_path = root_dir / "exported_channels.json"
    try:
        channel_ids = load_export_config(root_dir, args.export_config)
        load_dotenv()
        token = os.getenv("SLACK_BOT_TOKEN")
        client = WebClient(token=token)
        channels = [
            channel
            for batch in fetch_pages(client.conversations_list, "channels", types="public_channel,private_channel", limit=100)
            for channel in batch
            if channel.get("is_member") and (channel_ids is None or channel["id"] in channel_ids)
        ]
        logging.info("Selected %d member channels.", len(channels))
        if not channels and args.skip_users:
            return 0

        access = nullcontext() if args.dry_run else lock_export_root(root_dir)
        with access:
            checkpoints = load_checkpoints(checkpoint_path)
            if not args.skip_users:
                export_users(client, root_dir, dry_run=args.dry_run)
            return export_channels(client, channels, root_dir, token, args, checkpoints, checkpoint_path)
    except (ExportError, OSError, ValueError) as exc:
        logging.error("Export failed: %s", exc)
        return 1


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="[%(asctime)s] %(levelname)s: %(message)s",
    )
    raise SystemExit(main())
