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


YAML11 = ("apis:\n  - name: a\n    method: GET\n    url: https://h.test/a\n    headers:\n"
          "      X-Debug: yes\n      X-Trace: off\n    timeout: 5s\n")


def test_untouched_yaml11_scalars_are_not_rewritten(tmp_path):
    (tmp_path / "c.yaml").write_text(YAML11); s = CollectionStore(tmp_path)
    doc = s.read("c.yaml")
    raw = dict(doc["apis"][0]["raw"])  # as the page gets it: PyYAML read `yes` as True
    assert raw["headers"] == {"X-Debug": True, "X-Trace": False}
    s.save_api("c.yaml", 0, {**raw, "timeout": "10s"}, doc["version"])
    assert (tmp_path / "c.yaml").read_text() == YAML11.replace("timeout: 5s", "timeout: 10s")


def test_changing_one_header_keeps_the_others_spelling(tmp_path):
    (tmp_path / "c.yaml").write_text(YAML11); s = CollectionStore(tmp_path)
    doc = s.read("c.yaml")
    raw = dict(doc["apis"][0]["raw"])
    s.save_api("c.yaml", 0, {**raw, "headers": {"X-Debug": True, "X-Trace": "on"}}, doc["version"])
    text = (tmp_path / "c.yaml").read_text()
    assert "      X-Debug: yes\n" in text and "      X-Trace: on\n" in text


def test_untouched_defaults_keep_yaml11_spelling(tmp_path):
    src = "defaults:\n  headers:\n    X-Debug: yes\n  pod_header: X-Pod\napis: []\n"
    (tmp_path / "c.yaml").write_text(src); s = CollectionStore(tmp_path)
    doc = s.read("c.yaml")
    s.save_defaults("c.yaml", {**doc["defaults"], "pod_header": "X-Pod-Name"}, doc["version"])
    assert (tmp_path / "c.yaml").read_text() == src.replace("X-Pod\n", "X-Pod-Name\n")


def test_value_changed_to_an_equal_looking_one_of_another_type_is_written(tmp_path):
    # True == 1 in Python; a real edit from yes (true) to 1 must still reach the file
    (tmp_path / "c.yaml").write_text(YAML11); s = CollectionStore(tmp_path)
    doc = s.read("c.yaml")
    raw = dict(doc["apis"][0]["raw"])
    s.save_api("c.yaml", 0, {**raw, "headers": {"X-Debug": 1, "X-Trace": False}}, doc["version"])
    text = (tmp_path / "c.yaml").read_text()
    assert "      X-Debug: 1\n" in text and "      X-Trace: off\n" in text


def test_int_edited_to_bool_is_written(tmp_path):
    src = "apis:\n  - name: a\n    method: GET\n    url: https://h.test/a\n    headers:\n      X-N: 1\n"
    (tmp_path / "c.yaml").write_text(src); s = CollectionStore(tmp_path)
    doc = s.read("c.yaml")
    s.save_api("c.yaml", 0, {**doc["apis"][0]["raw"], "headers": {"X-N": True}}, doc["version"])
    assert "      X-N: true\n" in (tmp_path / "c.yaml").read_text()
