import json

import pytest

from loadtool.config import ConfigError
from loadtool.store import CollectionStore, StoreError, VersionConflict

SRC = "# top comment\ndefaults:\n  base_url: https://h.test  # base\napis:\n  # first api\n  - name: a\n    method: GET\n    url: /a\n"


def test_save_api_keeps_comments(tmp_path):
    (tmp_path / "c.yaml").write_text(SRC); s = CollectionStore(tmp_path)
    v = s.read("c.yaml")["version"]
    s.save_api("c.yaml", 0, {"name": "a", "method": "POST", "url": "/a", "body": {"x": 1}}, v)
    text = (tmp_path / "c.yaml").read_text()
    assert "# top comment" in text and "# base" in text and "# first api" in text
    assert s.read("c.yaml")["apis"][0]["raw"]["method"] == "POST"


def test_append_delete_to_empty(tmp_path):
    s = CollectionStore(tmp_path); f = s.create("My Rider APIs!")
    assert f == "my-rider-apis.yaml"
    v = s.save_api(f, None, {"name": "a", "method": "GET", "url": "https://h.test/a"}, s.read(f)["version"])
    s.delete_api(f, 0, v)
    assert s.read(f)["apis"] == [] and s.read(f)["file_error"] is None


def test_conflict_and_force(tmp_path):
    (tmp_path / "c.yaml").write_text(SRC); s = CollectionStore(tmp_path)
    raw = {"name": "a", "method": "GET", "url": "/a"}
    with pytest.raises(VersionConflict):
        s.save_api("c.yaml", 0, raw, "stale")
    s.save_api("c.yaml", 0, raw, "stale", force=True)


def test_invalid_api_leaves_file_untouched(tmp_path):
    (tmp_path / "c.yaml").write_text(SRC); s = CollectionStore(tmp_path)
    with pytest.raises(ConfigError, match="invalid method"):
        s.save_api("c.yaml", 0, {"name": "a", "method": "FETCH", "url": "/a"}, s.read("c.yaml")["version"])
    assert (tmp_path / "c.yaml").read_text() == SRC


def test_broken_neighbour_does_not_block_save(tmp_path):
    (tmp_path / "c.yaml").write_text(SRC + "  - name: bad\n    method: FETCH\n    url: /b\n")
    s = CollectionStore(tmp_path)
    s.save_api("c.yaml", 0, {"name": "a", "method": "GET", "url": "/a2"}, s.read("c.yaml")["version"])
    assert s.read("c.yaml")["apis"][1]["error"]


def test_duplicate_name_rejected(tmp_path):
    (tmp_path / "c.yaml").write_text(SRC); s = CollectionStore(tmp_path)
    with pytest.raises(ConfigError, match="duplicate"):
        s.save_api("c.yaml", None, {"name": "a", "method": "GET", "url": "/x"}, s.read("c.yaml")["version"])


@pytest.mark.parametrize("bad", ["../pyproject.toml", "a/b.yaml", ".hidden.yaml", "x.txt"])
def test_rejects_bad_file_names(tmp_path, bad):
    with pytest.raises(StoreError, match="invalid collection file name"):
        CollectionStore(tmp_path).read(bad)


def test_json_collection_round_trip(tmp_path):
    (tmp_path / "c.json").write_text('{"apis": []}'); s = CollectionStore(tmp_path)
    s.save_api("c.json", None, {"name": "a", "method": "GET", "url": "https://h.test/a"}, s.read("c.json")["version"])
    assert json.loads((tmp_path / "c.json").read_text())["apis"][0]["name"] == "a"


def test_write_new_refuses_overwrite(tmp_path):
    s = CollectionStore(tmp_path); s.write_new("p.yaml", "apis: []\n")
    with pytest.raises(StoreError, match="already exists"):
        s.write_new("p.yaml", "apis: []\n")


def test_save_defaults_keeps_comments_and_validates(tmp_path):
    (tmp_path / "c.yaml").write_text(SRC); s = CollectionStore(tmp_path)
    v = s.read("c.yaml")["version"]
    with pytest.raises(ConfigError):
        s.save_defaults("c.yaml", {"headers": "nope"}, v)
    assert (tmp_path / "c.yaml").read_text() == SRC
    s.save_defaults("c.yaml", {"base_url": "https://h2.test"}, v)
    text = (tmp_path / "c.yaml").read_text()
    assert "# top comment" in text and "# base" in text and "h2.test" in text


def test_list_sorted_and_create_collision(tmp_path):
    s = CollectionStore(tmp_path / "new")
    s.write_new("b.yaml", "apis: []\n"); s.write_new("a.json", '{"apis": []}')
    (tmp_path / "new" / "skip.txt").write_text("x")
    assert s.list() == [{"file": "a.json", "name": "a"}, {"file": "b.yaml", "name": "b"}]
    s.create("zed")
    with pytest.raises(StoreError, match="already exists"):
        s.create("zed")
    with pytest.raises(StoreError):
        s.create("!!!")


def test_save_preserves_untouched_lines_byte_for_byte(tmp_path):
    (tmp_path / "c.yaml").write_text(SRC); s = CollectionStore(tmp_path)
    s.save_api("c.yaml", 0, {"name": "a", "method": "POST", "url": "/a"}, s.read("c.yaml")["version"])
    lines = (tmp_path / "c.yaml").read_text().splitlines()
    assert lines == SRC.replace("method: GET", "method: POST").splitlines()


def test_save_keeps_file_mode(tmp_path):
    p = tmp_path / "c.yaml"; p.write_text(SRC); p.chmod(0o644); s = CollectionStore(tmp_path)
    s.save_api("c.yaml", 0, {"name": "a", "method": "GET", "url": "/b"}, s.read("c.yaml")["version"])
    assert (p.stat().st_mode & 0o777) == 0o644


def test_load_returns_parsed_collection_and_validates_name(tmp_path):
    (tmp_path / "c.yaml").write_text(SRC); s = CollectionStore(tmp_path)
    assert [a.name for a in s.load("c.yaml").apis] == ["a"]
    with pytest.raises(StoreError, match="invalid collection file name"):
        s.load("../c.yaml")
    with pytest.raises(StoreError, match="not found"):
        s.load("missing.yaml")
