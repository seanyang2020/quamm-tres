import pytest

from scripts import prune_releases as releases


def layout(root):
    for name in ("1.2.9", "1.2.10", "1.2.11", "1.2.8-beta", "1.2.7"):
        path = root / "releases" / name
        path.mkdir(parents=True)
        (path / "VERSION").write_text(name)
    (root / "releases/1.2.7/VERSION").write_text("wrong")
    (root / "current").symlink_to(root / "releases/1.2.10")
    (root / "releases/1.2.1").symlink_to(root / "current")
    return root / "releases/1.2.9"


def test_prune_only_older_verified_code(tmp_path, monkeypatch):
    old = layout(tmp_path)
    keep = ["app/var/trace", "backup/system", "data/db", "quamm_res.db", ".env", "logs/tres.log"]
    for name in keep:
        path = old / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(name)
    monkeypatch.setattr(releases, "assert_active", lambda *args: None)
    releases.prune(tmp_path, "1.2.10")
    assert not old.exists()
    assert len(list(old.parent.iterdir())) == 5
    for name in keep:
        assert (tmp_path / "retained-data/1.2.9" / name).read_text() == name


def test_inactive_release_never_prunes(tmp_path):
    old = layout(tmp_path)
    with pytest.raises(RuntimeError):
        releases.prune(tmp_path, "1.2.11")
    assert old.exists()
