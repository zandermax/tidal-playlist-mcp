import asyncio
import json

import pytest
from mcp import Client

from tidal_playlist_mcp import index, inventory, server
from tidal_playlist_mcp.auth import SessionError


class FakeTidal:
    def __init__(self):
        self.updated = {"a": "1", "b": "1", "c": "1"}
        self.titles = {key: ["The Space Between Us"] for key in self.updated}
        self.errors = {}
        self.fetched = []
        self.listing_complete = True

    def list_collection(self, session, parent_id):
        def playlist(key):
            return {
                "type": "playlist", "id": key, "name": f"List\t{key}", "owned": True,
                "track_count": len(self.titles[key]), "video_count": 0,
                "last_updated": self.updated[key],
            }
        if parent_id == "root":
            items = [{"type": "folder", "id": "f", "name": "Folder"}]
            items += [playlist(key) for key in self.updated if key == "a"]
        elif parent_id == "f":
            items = [{"type": "folder", "id": "g", "name": "Nested"}]
            items += [playlist(key) for key in self.updated if key == "b"]
        else:
            items = [playlist(key) for key in self.updated if key == "c"]
        return {"items": items, "complete": self.listing_complete}

    def list_playlist_items(self, session, key):
        self.fetched.append(key)
        if key in self.errors:
            raise self.errors[key]
        return {"complete": True, "items": [
            {"position": n, "type": "track", "id": title, "title": title,
             "artists": ["Kölsch", "Ananda"], "duration": 5}
            for n, title in enumerate(self.titles[key])
        ]}


@pytest.fixture
def tidal(monkeypatch, tmp_path):
    fake = FakeTidal()
    monkeypatch.setenv("TIDAL_PLAYLIST_INDEX_DIR", str(tmp_path / "index"))
    monkeypatch.setattr(inventory, "list_collection", fake.list_collection)
    monkeypatch.setattr(inventory, "list_playlist_items", fake.list_playlist_items)
    return fake


def test_default_location_is_outside_the_repository(monkeypatch, tmp_path):
    monkeypatch.delenv("TIDAL_PLAYLIST_INDEX_DIR", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    assert index.index_dir() == tmp_path / ".cache" / "tidal-playlist-mcp"


def test_sync_walks_nested_folders_and_search_groups_playlists(tidal):
    result = index.sync(None)
    assert (result["complete"], result["updated"], result["entries"]) == (True, 3, 3)
    found = index.search("space US kolsch")
    assert found["index_complete"] is True
    assert found["total_matches"] == 1
    assert [p["folder"] for p in found["matches"][0]["playlists"]] == ["", "Folder", "Folder/Nested"]
    assert index.search("absent")["matches"] == []
    rows = (index.index_dir() / "tracks.tsv").read_text().splitlines()
    assert len(rows) == 4
    assert {row.count("\t") for row in rows} == {9}


def test_only_changed_playlists_are_fetched_and_removed_ones_dropped(tidal):
    index.sync(None)
    tidal.fetched.clear()
    index.sync(None)
    assert tidal.fetched == []
    tidal.updated["b"] = "2"
    tidal.titles["c"].append("Extra")
    index.sync(None)
    assert tidal.fetched == ["b", "c"]
    del tidal.updated["a"]
    assert index.sync(None)["playlists"] == 2


def test_time_limit_is_resumable(tidal):
    first = index.sync(None, 0)
    assert (first["updated"], first["remaining"], first["complete"]) == (1, 2, False)
    assert index.search("space")["index_complete"] is False
    index.sync(None, 0)
    last = index.sync(None, 0)
    assert (last["remaining"], last["complete"]) == (0, True)
    assert tidal.fetched == ["a", "b", "c"]


def test_failure_keeps_old_items_and_is_retried_last(tidal):
    index.sync(None)
    tidal.updated.update(a="2", b="2")
    tidal.errors["a"] = RuntimeError("boom")
    result = index.sync(None)
    assert result["complete"] is False
    assert len(result["failures"]) == 1
    assert len(index.search("space")["matches"][0]["playlists"]) == 3
    tidal.errors.clear()
    tidal.updated["b"] = "3"
    tidal.fetched.clear()
    assert index.sync(None)["complete"] is True
    assert tidal.fetched == ["b", "a"]


def test_incomplete_collection_leaves_index_untouched(tidal):
    index.sync(None)
    before = (index.index_dir() / "playlists.json").read_bytes()
    tidal.listing_complete = False
    with pytest.raises(inventory.InventoryError):
        index.sync(None)
    assert (index.index_dir() / "playlists.json").read_bytes() == before


def test_expired_session_saves_progress_and_raises(tidal):
    tidal.errors["b"] = SessionError("expired")
    with pytest.raises(SessionError):
        index.sync(None)
    assert index.search("space")["index_complete"] is False


def test_search_requires_an_index_and_a_query(tidal):
    with pytest.raises(index.PlaylistIndexError, match="sync_index"):
        index.search("space")
    with pytest.raises(ValueError):
        index.search("  ")


def test_tools_through_mcp_client(tidal, monkeypatch):
    monkeypatch.setattr(server, "session", object())

    async def exercise():
        async with Client(server.mcp) as client:
            synced = await client.call_tool("sync_index", {})
            assert json.loads(synced.content[0].text)["complete"] is True
            found = await client.call_tool("search_index", {"query": "space between"})
            assert json.loads(found.content[0].text)["total_matches"] == 1

    asyncio.run(exercise())
