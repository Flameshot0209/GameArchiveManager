"""Generated explicit runtime placement; no production app or game paths."""
import json
from pathlib import Path
import shutil
from uuid import uuid4

import pytest

from game_archive_manager.core import runtime_root as module
from game_archive_manager.core.runtime_root import RuntimeConfig, RuntimeRoot
from game_archive_manager.core.setup_assessment import preview_layout

DEV = {"development_mode": True}
CONFIRM = {"confirmed": True}


def create(tmp_path, *, mode="portable", profile="conservative", name="GAM Runtime"):
    return RuntimeRoot.create(tmp_path.resolve() / name, RuntimeConfig(mode, profile),
                              **DEV, **CONFIRM)


@pytest.mark.parametrize("mode", ("standard", "portable"))
@pytest.mark.parametrize("profile", ("conservative", "balanced", "performance"))
def test_exact_config_and_all_relative_roles_persist(tmp_path, mode, profile):
    root = create(tmp_path, mode=mode, profile=profile)
    marker = root.root / module._MARKER
    before = marker.read_bytes()
    parsed = json.loads(before)
    assert parsed["runtime_id"] == root.runtime_id
    assert parsed["mode"] == mode and parsed["profile"] == profile
    assert str(root.root) not in before.decode("ascii")
    observed = {role: root.checked_path(role).relative_to(root.root).as_posix()
                for role, _ in module._ROLES}
    assert observed == dict(module._ROLES)
    for role in observed:
        assert root.checked_path(role).is_dir()
    reopened = RuntimeRoot.open(root.root, root.runtime_id, RuntimeConfig(mode, profile), **DEV)
    assert reopened.config == RuntimeConfig(mode, profile)
    assert reopened.checked_path("data") == root.checked_path("data")
    assert marker.read_bytes() == before
    if mode == "portable":
        proposed = preview_layout("D:\\", "GAM Runtime", "portable")
        actual = {p.replace("\\", "/").split("GAM Runtime/", 1)[-1]
                  for _, p in proposed.locations[1:]}
        assert actual == set(observed.values()) - {"work"}


def test_explicit_authorization_no_overwrite_or_implicit_fallback(tmp_path):
    target = tmp_path.resolve() / "new-root"
    config = RuntimeConfig("portable", "conservative")
    for kwargs in ({}, DEV, CONFIRM):
        with pytest.raises(PermissionError):
            RuntimeRoot.create(target, config, **kwargs)
    assert not target.exists()
    target.mkdir()
    protected = target / "keep.txt"
    protected.write_bytes(b"unchanged")
    with pytest.raises(FileExistsError):
        RuntimeRoot.create(target, config, **DEV, **CONFIRM)
    assert list(target.iterdir()) == [protected]
    assert protected.read_bytes() == b"unchanged"
    with pytest.raises(ValueError):
        RuntimeRoot.create(Path("relative"), config, **DEV, **CONFIRM)


@pytest.mark.parametrize("mode,profile", [("unknown","balanced"), ("portable","fast"), (True,"balanced"),
                                           ("portable",None)])
def test_invalid_config_refused(mode, profile):
    with pytest.raises(ValueError):
        RuntimeConfig(mode, profile)


def test_runtime_guards_exact_receipt_and_path_roles(tmp_path):
    root = create(tmp_path)
    with pytest.raises(PermissionError):
        RuntimeRoot.open(root.root, root.runtime_id, RuntimeConfig("portable", "conservative"))
    with pytest.raises(ValueError, match="expected receipt"):
        RuntimeRoot.open(root.root, str(uuid4()), RuntimeConfig("portable", "conservative"), **DEV)
    for role in ("../temp", "work/downloads", "C:\\", "", None):
        with pytest.raises(ValueError, match="role"):
            root.checked_path(role)
    before = tuple(root.checked_path("work").iterdir())
    with pytest.raises(PermissionError):
        root.create_fixture_run()
    assert tuple(root.checked_path("work").iterdir()) == before
    first = root.create_fixture_run(**CONFIRM)
    second = root.create_fixture_run(**CONFIRM)
    assert first != second and first.parent == second.parent == root.checked_path("work")
    assert not tuple(first.iterdir()) and not tuple(second.iterdir())


def test_explicit_same_volume_rename_and_foreign_copy(tmp_path):
    root = create(tmp_path)
    copy = root.root.parent / "copy"
    shutil.copytree(root.root, copy)
    with pytest.raises(ValueError, match="identity changed"):
        RuntimeRoot.open(copy, root.runtime_id, RuntimeConfig("portable", "conservative"), **DEV)
    new = root.root.parent / "relocated"
    root.root.rename(new)
    with pytest.raises((ValueError, OSError)):
        root.checked_path("data")
    reopened = RuntimeRoot.open(new, root.runtime_id, RuntimeConfig("portable", "conservative"), **DEV)
    assert reopened.checked_path("data") == new / "data"
    assert reopened.config.profile == "conservative"


def test_role_directory_replacement_refuses_even_with_same_name(tmp_path):
    root = create(tmp_path)
    old = root.checked_path("downloads")
    displaced = old.with_name("original-downloads")
    old.rename(displaced)
    old.mkdir()
    before = (root.root / module._MARKER).read_bytes()
    with pytest.raises(ValueError, match="identity changed"):
        root.checked_path("data")
    with pytest.raises(ValueError, match="identity changed"):
        RuntimeRoot.open(root.root, root.runtime_id, RuntimeConfig("portable", "conservative"), **DEV)
    assert displaced.is_dir() and old.is_dir()
    assert (root.root / module._MARKER).read_bytes() == before


@pytest.mark.parametrize("mutation", ("profile", "schema", "duplicate", "noncanonical", "large"))
def test_marker_edit_rejected_for_live_and_reopened_handles(tmp_path, mutation):
    root = create(tmp_path)
    marker = root.root / module._MARKER
    raw = marker.read_bytes()
    value = json.loads(raw)
    if mutation == "profile":
        # Valid but changed options must not be silently adopted on restart.
        value["profile"] = "balanced"
        altered = module._encode(value)
    elif mutation == "schema":
        value["schema"] = True
        altered = module._encode(value)
    elif mutation == "duplicate":
        altered = raw.replace(b'{"directories":', b'{"schema":1,"directories":', 1)
    elif mutation == "noncanonical":
        altered = raw + b" "
    else:
        altered = b"x" * (module._MAX_MARKER + 1)
    marker.write_bytes(altered)
    with pytest.raises(ValueError):
        root.checked_path("work")
    with pytest.raises(ValueError):
        RuntimeRoot.open(root.root, root.runtime_id, RuntimeConfig("portable", "conservative"), **DEV)


def test_marker_replaced_identical_bytes_detected_by_live_handle(tmp_path):
    root = create(tmp_path)
    marker = root.root / module._MARKER
    other = root.root / "new-marker"
    other.write_bytes(marker.read_bytes())
    other.replace(marker)
    with pytest.raises(ValueError, match="marker identity changed"):
        root.checked_path("work")


def test_observed_volume_change_and_unavailable_target_never_fall_back(tmp_path, monkeypatch):
    root = create(tmp_path)
    previous = tuple(root.checked_path("work").iterdir())
    monkeypatch.setattr(module, "_volume", lambda *a, **kw: "windows:" + str(uuid4()))
    with pytest.raises(ValueError, match="volume"):
        root.create_fixture_run(**CONFIRM)
    assert tuple((root.root / "work").iterdir()) == previous


def test_failed_creation_retains_evidence_and_does_not_adopt_partial_root(tmp_path, monkeypatch):
    target = tmp_path.resolve() / "partial"
    def fail(*args, **kwargs):
        raise OSError("simulated root observation failure")
    monkeypatch.setattr(module, "_directory_evidence", fail)
    with pytest.raises(OSError, match="simulated"):
        RuntimeRoot.create(target, RuntimeConfig("portable", "conservative"), **DEV, **CONFIRM)
    assert target.is_dir() and (target / "work").is_dir()
    assert not (target / module._MARKER).exists()
    with pytest.raises(FileExistsError):
        RuntimeRoot.create(target, RuntimeConfig("portable", "conservative"), **DEV, **CONFIRM)


@pytest.mark.parametrize("profile,limit", [("conservative",1),("balanced",2)])
def test_real_generated_linked_workload_stays_under_runtime_root(tmp_path, monkeypatch, profile, limit):
    from game_archive_manager.library import dual_linked_queue_demo as demo_module
    from test_dual_engine_controller import execute
    from test_dual_linked_queue_controller import act, settle

    root = create(tmp_path, profile=profile)
    marker = (root.root / module._MARKER).read_bytes()
    def no_default(*args, **kwargs):
        raise AssertionError("Runtime mode must not create an implicit host-temp fixture.")
    monkeypatch.setattr(demo_module, "mkdtemp", no_default)
    with pytest.raises(PermissionError):
        demo_module.create_demo(runtime_root=root, **DEV)
    demo = demo_module.create_demo(runtime_root=root, runtime_confirmed=True, **DEV)
    try:
        assert demo.root.parent == root.checked_path("work")
        assert demo.store.store.path.is_relative_to(demo.root)
        assert demo.journal.store.path.is_relative_to(demo.root)
        c = demo.controller
        assert c._session._gate.store.max_live_attempts == limit
        for i in range(2):
            assert act(c, "download_ready").stage == "publication_required"
            assert act(c, "publication_required").status == "validated_final"
            settle(c, "download_settlement_required")
            result = act(c, "extraction_ready")
            assert result.outcome == "completed" and result.folder.is_relative_to(demo.root)
            assert (result.folder / "first.bin").read_bytes() == f"Generated pair {i+1}: first member".encode("ascii")
            assert (result.folder / "second.bin").read_bytes() == f"Generated pair {i+1}: second member".encode("ascii")
            assert (result.folder / "empty.txt").read_bytes() == b""
            settle(c, "extraction_settlement_required")
        assert execute(c, "review_next").stage == "complete" and not demo.store.outstanding
        assert (root.root / module._MARKER).read_bytes() == marker
    finally:
        execute(demo.controller, "close")
        demo.close()
    assert demo.root.is_dir() and demo.store.store.path.is_file()


def test_performance_is_not_qualified_for_generated_demo(tmp_path):
    from game_archive_manager.library import dual_linked_queue_demo as demo_module

    root = create(tmp_path, profile="performance")
    before = tuple(root.checked_path("work").iterdir())
    with pytest.raises(ValueError, match="not qualified"):
        demo_module.create_demo(runtime_root=root, runtime_confirmed=True, **DEV)
    assert tuple(root.checked_path("work").iterdir()) == before
