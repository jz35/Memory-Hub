import pytest
from .test_task_workspace import git, repo, review  # noqa: F401


def test_only_worker_delta(repo):  # noqa: F811
    r = repo
    (r.root / "a").write_bytes(b"staged\n")
    git(r.root, "add", "a")
    index = (r.root / ".git/index").read_bytes()
    path = r.create()
    (path / "a").write_bytes(b"worker\n")
    (path / "文 件").rename(path / "new")
    (r.root / "b").write_bytes(b"user\n")
    review(r)
    result = r.op.apply_integration(r.w, ["ok"])
    assert result.status == "applied_validated"
    assert (r.root / "a").read_bytes() == b"worker\n"
    assert (r.root / "b").read_bytes() == b"user\n"
    assert not (r.root / "文 件").exists() and (r.root / "new").read_bytes() == b"old\n"
    assert (r.root / ".git/index").read_bytes() == index


@pytest.mark.parametrize("kind", ["conflict", "mixed", "binary", "non_utf8", "head", "untracked"])
def test_patch_only(repo, kind):  # noqa: F811
    r = repo
    if kind == "mixed":
        (r.root / "a").write_bytes(b"staged")
        git(r.root, "add", "a")
        (r.root / "a").write_bytes(b"mixed")
    if kind == "untracked":
        (r.root / "new").write_bytes(b"private")
    path = r.create()
    target = "new" if kind == "untracked" else "a"
    (path / target).write_bytes({"binary": b"new\x00data", "non_utf8": b"\xff\xfe"}.get(kind, b"worker\n"))
    review(r)
    if kind == "conflict":
        (r.root / "a").write_bytes(b"user\n")
    if kind == "head":
        git(r.root, "commit", "--allow-empty", "-qm", "moved")
    before = (r.root / target).read_bytes()
    result = r.op.apply_integration(r.w, ["ok"])
    assert result.status == "patch_only" and result.patch.suffix == ".patch"
    assert result.patch.with_suffix(".json").is_file()
    assert b"diff --git" in result.patch.read_bytes()
    git(path, "apply", "--reverse", "--check", str(result.patch))
    assert r.c.get_task(r.p, r.key)["wait_reason"] == "patch_confirmation"
    assert (r.root / target).read_bytes() == before


def test_stale_review(repo):  # noqa: F811
    path = repo.create()
    (path / "a").write_bytes(b"reviewed")
    review(repo)
    (path / "a").write_bytes(b"later")
    with pytest.raises(ValueError):
        repo.op.apply_integration(repo.w, ["ok"])
    assert (repo.root / "a").read_bytes() == b"old\n"


@pytest.mark.parametrize("kind", ["link", "gitlink", "mode"])
def test_special_entry_patch(repo, kind):  # noqa: F811
    r = repo
    path = r.create()
    if kind == "gitlink":
        oid = git(path, "rev-parse", "HEAD").decode().strip()
        git(path, "update-index", "--add", "--cacheinfo", f"160000,{oid},new")
    elif kind == "link":
        (path / "new").write_bytes(b"../outside")
        oid = git(path, "hash-object", "-w", "new").decode().strip()
        git(path, "update-index", "--add", "--cacheinfo", f"120000,{oid},new")
    else:
        git(path, "update-index", "--chmod=+x", "a")
    review(r)
    result = r.op.apply_integration(r.w, ["ok"])
    assert result.status == "patch_only"
    assert {"link": b"120000", "gitlink": b"160000", "mode": b"100755"}[kind] in result.patch.read_bytes()
    assert not (r.root / "new").exists()


@pytest.mark.parametrize("kind", ["cancel", "concurrent", "fail"])
def test_recheck_before_replace(repo, kind):  # noqa: F811
    r = repo
    path = r.create()
    (path / "a").write_bytes(b"worker")
    review(r)

    def change(point):
        if point == "before_write":
            if kind == "cancel":
                r.c.request_cancel(r.p, r.key, r.c.get_task(r.p, r.key)["state_version"])
            elif kind == "concurrent":
                (r.root / "a").write_bytes(b"user")

    r.m.fault = change
    if kind == "fail":
        assert r.op.apply_integration(r.w, ["fail"]).status == "needs_verification"
    else:
        with pytest.raises(ValueError):
            r.op.apply_integration(r.w, ["ok"])
        assert (r.root / "a").read_bytes() == (b"user" if kind == "concurrent" else b"old\n")
        if kind == "cancel":
            assert not r.c.get_task(r.p, r.key)["occupied"]
