"""Local, searchable index of every playlist in a TIDAL collection.

The index is a rebuildable cache holding playlist names and tracks, never
credentials. It lives outside any repository, by default in
~/.cache/tidal-playlist-mcp; set TIDAL_PLAYLIST_INDEX_DIR to move it.
"""

import datetime
import json
import os
import sys
import tempfile
import threading
import time
import unicodedata
from pathlib import Path

import tidalapi

from tidal_playlist_mcp import inventory
from tidal_playlist_mcp.auth import SessionError, load_session

_COLUMNS = (
    "title", "artists", "playlist", "folder", "owned", "position",
    "type", "duration_s", "media_id", "playlist_id",
)
_sync_lock = threading.Lock()


class PlaylistIndexError(Exception):
    """The local index is missing, unreadable, or being updated."""


def index_dir() -> Path:
    override = os.environ.get("TIDAL_PLAYLIST_INDEX_DIR")
    return Path(override).expanduser() if override else Path.home() / ".cache" / "tidal-playlist-mcp"


def _load() -> dict | None:
    path = index_dir() / "playlists.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        raise PlaylistIndexError(f"Cannot read {path}; delete it and sync again.") from None
    if not isinstance(data, dict) or not isinstance(data.get("playlists"), dict):
        raise PlaylistIndexError(f"Invalid index in {path}; delete it and sync again.")
    return data


def _write(name: str, text: str) -> None:
    directory = index_dir()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=directory, prefix=f".{name}-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            file.write(text)
        os.replace(temporary, directory / name)
    except BaseException:
        os.unlink(temporary)
        raise


def _cell(value: object) -> str:
    return "" if value is None else " ".join(str(value).split())


def _save(playlists: dict, remaining: int, failures: dict) -> dict:
    data = {
        "synced_at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "complete": not remaining and not failures,
        "remaining": remaining,
        "failures": failures,
        "playlists": playlists,
    }
    rows = ["\t".join(_COLUMNS)]
    for playlist in sorted(playlists.values(), key=lambda p: (p["folder"], p["name"] or "")):
        for item in playlist["items"]:
            rows.append("\t".join(_cell(value) for value in (
                item["title"], ", ".join(a for a in item["artists"] if a), playlist["name"],
                playlist["folder"], "yes" if playlist["owned"] else "no", item["position"],
                item["type"], item["duration"], item["id"], playlist["id"],
            )))
    _write("tracks.tsv", "\n".join(rows) + "\n")
    _write("playlists.json", json.dumps(data, ensure_ascii=False, indent=1))
    return data


def _collect(session: tidalapi.Session) -> dict:
    """Walk every folder; raise rather than return a partial collection."""
    found: dict[str, dict] = {}
    seen = {"root"}
    queue = [("root", "")]
    while queue:
        parent_id, path = queue.pop(0)
        listing = inventory.list_collection(session, parent_id)
        if not listing["complete"]:
            raise inventory.InventoryError(f"Incomplete listing of folder {path or 'root'!r}.")
        for item in listing["items"]:
            if item["type"] == "folder":
                if item["id"] not in seen:
                    seen.add(item["id"])
                    queue.append((item["id"], f"{path}/{item['name']}".lstrip("/")))
            else:
                found[item["id"]] = {**item, "folder": path}
    return found


def _changed(playlist: dict, old: dict | None) -> bool:
    return (
        old is None
        or not playlist["last_updated"]
        or playlist["last_updated"] != old["last_updated"]
        or (playlist["track_count"] or 0) + (playlist["video_count"] or 0) != len(old["items"])
    )


def sync(session: tidalapi.Session, max_seconds: float | None = None) -> dict:
    """Refresh new and changed playlists, stopping early once max_seconds pass.

    Progress is saved, so calling again continues. Playlists awaiting a refresh
    keep their previous items; those removed from the collection are dropped.
    """
    if not _sync_lock.acquire(blocking=False):
        raise PlaylistIndexError("A sync is already running.")
    try:
        started = time.monotonic()
        previous = _load() or {"playlists": {}, "failures": {}}
        old = previous["playlists"]
        current = _collect(session)
        playlists = {
            key: {**playlist, "items": old[key]["items"], "last_updated": old[key]["last_updated"]}
            for key, playlist in current.items() if key in old
        }
        pending = [key for key, playlist in current.items() if _changed(playlist, old.get(key))]
        # Earlier failures go last, so one bad playlist cannot block the others.
        pending.sort(key=lambda key: key in previous.get("failures", {}))
        failures: dict[str, str] = {}
        updated = 0
        data = None
        for number, key in enumerate(pending):
            # Always attempt one, so repeated calls make progress.
            if number and max_seconds is not None and time.monotonic() - started >= max_seconds:
                data = _save(playlists, len(pending) - number, failures)
                break
            try:
                listing = inventory.list_playlist_items(session, key)
                if not listing["complete"]:
                    raise inventory.InventoryError("Incomplete playlist listing.")
            except SessionError:
                _save(playlists, len(pending) - number, failures)
                raise
            except Exception as error:
                failures[key] = f"{current[key]['name']}: {type(error).__name__}: {error}"
                continue
            playlists[key] = {**current[key], "items": listing["items"]}
            updated += 1
        if data is None:
            data = _save(playlists, 0, failures)
        return {
            "complete": data["complete"],
            "updated": updated,
            "remaining": data["remaining"],
            "failures": list(failures.values()),
            "playlists": len(playlists),
            "entries": sum(len(playlist["items"]) for playlist in playlists.values()),
            "synced_at": data["synced_at"],
            "location": str(index_dir()),
        }
    finally:
        _sync_lock.release()


def _normalize(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def search(query: str, limit: int = 50) -> dict:
    """Find media whose title and artists contain every word of the query."""
    words = _normalize(query).split()
    if not words or limit < 1:
        raise ValueError("A query and a positive limit are required.")
    data = _load()
    if data is None:
        raise PlaylistIndexError("No local index yet; run sync_index first.")
    matches: dict[tuple, dict] = {}
    for playlist in data["playlists"].values():
        for item in playlist["items"]:
            text = _normalize(" ".join([item["title"] or "", *(a for a in item["artists"] if a)]))
            if not all(word in text for word in words):
                continue
            match = matches.setdefault((item["type"], item["id"]), {
                "type": item["type"], "id": item["id"], "title": item["title"],
                "artists": item["artists"], "duration": item["duration"], "playlists": [],
            })
            match["playlists"].append({
                "id": playlist["id"], "name": playlist["name"], "folder": playlist["folder"],
                "owned": playlist["owned"], "position": item["position"],
            })
    found = list(matches.values())
    return {
        "matches": found[:limit],
        "total_matches": len(found),
        "synced_at": data["synced_at"],
        "index_complete": data["complete"],
    }


def main() -> None:
    try:
        result = sync(load_session())
    except (SessionError, PlaylistIndexError, inventory.InventoryError) as error:
        print(f"Error: {error}", file=sys.stderr)
        raise SystemExit(1) from None
    print(json.dumps(result, ensure_ascii=False, indent=2))
    raise SystemExit(0 if result["complete"] else 1)


if __name__ == "__main__":
    main()
