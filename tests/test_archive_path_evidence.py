"""All observations are synthetic; no real drive or archive access."""
from dataclasses import replace
import pytest

from game_archive_manager.library.archive_path_evidence import (
    ExactPathAuthorization, PathMetadata, validate_archive_path,
)
from game_archive_manager.library.drive_identity import (
    ArchiveLocation, KnownVolume, VolumeObservation, VolumeSnapshot, reconcile_volumes,
)

A = "01234567-89ab-4cde-8012-3456789abcde"
B = "11234567-89ab-4cde-8012-3456789abcde"
D, F = "D:\\", "F:\\"
REL = "Games\\Example.iso"
PATH = D + REL
LOC = ArchiveLocation(A, REL)


def view(*rows, complete=True):
    return reconcile_volumes((KnownVolume(A, (D,)),),
                             VolumeSnapshot(tuple(VolumeObservation(*r) for r in rows), complete))


class FakeProvider:
    def __init__(self, root=D):
        self.root = root
        self.roots = [A] * 4
        self.calls = []
        self.rows = {
            root: PathMetadata(A, "root", "directory", False),
            root + "Games": PathMetadata(A, "folder", "directory", False),
            root + REL: PathMetadata(A, "file", "file", False, 1234, "stamp"),
        }
        self.changed = {}
        self.counts = {}

    def root_volume_id(self, root):
        self.calls.append(("root", root))
        return self.roots.pop(0)

    def inspect_component(self, path):
        self.calls.append(("component", path))
        self.counts[path] = self.counts.get(path, 0) + 1
        row = self.changed.get(path, self.rows[path]) if self.counts[path] > 1 else self.rows[path]
        if isinstance(row, Exception):
            raise row
        return row


def validate(api, *, current=None, path=PATH, expected=LOC, authorization=None):
    if current is None:
        current = view((A, (D,), "Archive"))
    if authorization is None:
        authorization = ExactPathAuthorization((path,))
    return validate_archive_path(current, path, expected_location=expected,
                                 authorization=authorization, provider=api)


def test_located_metadata_is_not_hash_verification():
    api = FakeProvider()
    result = validate(api)
    assert result.location == LOC
    assert result.observed_path == PATH
    assert result.size_bytes == 1234
    assert result.modified_token == "stamp"
    assert result.physical_identity_candidate == (A, "file")
    assert not hasattr(result, "sha256")
    assert not hasattr(result, "verified")
    assert api.calls == [
        ("root", D), ("component", D), ("component", D + "Games"),
        ("component", PATH), ("root", D),
    ] * 2


def test_reconnection_uses_same_volume_not_old_letter():
    api = FakeProvider(F)
    current = view((B, (D,), "Replacement"), (A, (F,), "Archive"))
    result = validate(api, current=current, path=F + REL)
    assert result.location == LOC and result.observed_path == F + REL
    assert all(path.startswith(F) for _, path in api.calls)
    old = FakeProvider()
    with pytest.raises(ValueError, match="expected archive location"):
        validate(old, current=current)
    assert old.calls == []


@pytest.mark.parametrize("authorization", [
    ExactPathAuthorization((D + "Games\\Other.iso",)),
    ExactPathAuthorization((D + "games\\Example.iso",)),
    None,
])
def test_scope_is_exact_and_case_preserving(authorization):
    api = FakeProvider()
    with pytest.raises(PermissionError):
        validate_archive_path(view((A, (D,), "")), PATH, expected_location=LOC,
                              authorization=authorization, provider=api)
    assert api.calls == []


@pytest.mark.parametrize("current", [view(complete=False), view(), view((A, (), "")),
                                    view((B, (D,), ""))])
def test_missing_or_incomplete_volume_evidence_refuses_before_io(current):
    api = FakeProvider()
    with pytest.raises(ValueError):
        validate(api, current=current)
    assert api.calls == []


@pytest.mark.parametrize("path", ["D:Game.iso", "D:\\..\\Game.iso", "D:\\Games\\NUL.iso",
                                  "\\\\server\\share\\Game.iso", "D:\\Games\\Game.iso:stream"])
def test_unsafe_path_refused(path):
    api = FakeProvider()
    with pytest.raises(ValueError):
        validate(api, path=path)
    assert api.calls == []


@pytest.mark.parametrize("component", [D, D + "Games", PATH])
@pytest.mark.parametrize("reason", ["reparse", "volume"])
def test_reparse_and_cross_volume_components_rejected(component, reason):
    api = FakeProvider()
    api.rows[component] = replace(api.rows[component], **(
        {"reparse_point": True} if reason == "reparse" else {"volume_id": B}
    ))
    with pytest.raises(ValueError, match="Reparse|different volume"):
        validate(api)
    assert api.calls[-1] == ("component", component)


@pytest.mark.parametrize("component", [D, D + "Games", PATH])
def test_wrong_component_kind_refused(component):
    api = FakeProvider()
    api.rows[component] = PathMetadata(A, "wrong", "other", False)
    with pytest.raises(ValueError, match="ordinary"):
        validate(api)


@pytest.mark.parametrize("index", [0, 1, 2, 3])
def test_changed_root_identity_at_any_sample_rejected(index):
    api = FakeProvider()
    api.roots[index] = B
    with pytest.raises(ValueError, match="Drive root"):
        validate(api)


@pytest.mark.parametrize("component,change", [
    (D, {"file_id": "new-root"}),
    (D + "Games", {"file_id": "new-folder"}),
    (PATH, {"file_id": "new-file"}),
    (PATH, {"size_bytes": 5678}),
    (PATH, {"modified_token": "new-stamp"}),
])
def test_changed_path_metadata_refused(component, change):
    api = FakeProvider()
    api.changed[component] = replace(api.rows[component], **change)
    with pytest.raises(ValueError, match="changed during"):
        validate(api)


@pytest.mark.parametrize("error", [FileNotFoundError("missing"), PermissionError("denied"),
                                  OSError("device unavailable")])
def test_provider_failures_propagate_without_inventing_status(error):
    api = FakeProvider()
    api.rows[PATH] = error
    with pytest.raises(type(error), match=str(error)):
        validate(api)


@pytest.mark.parametrize("kwargs", [
    {"file_id": ""}, {"reparse_point": 0}, {"kind": "unknown"},
    {"size_bytes": -1}, {"size_bytes": True}, {"modified_token": None},
])
def test_invalid_file_metadata_refused(kwargs):
    with pytest.raises(ValueError):
        replace(PathMetadata(A, "file", "file", False, 12, "stamp"), **kwargs)


def test_empty_file_is_located_not_verified():
    api = FakeProvider()
    api.rows[PATH] = replace(api.rows[PATH], size_bytes=0)
    assert validate(api).size_bytes == 0


def test_duplicate_authorization_and_wrong_relative_path_rejected():
    with pytest.raises(ValueError, match="Duplicate"):
        ExactPathAuthorization((PATH, PATH))
    api = FakeProvider()
    with pytest.raises(ValueError, match="expected archive location"):
        validate(api, expected=ArchiveLocation(A, "Games\\Other.iso"))
    assert api.calls == []


def test_provider_must_return_exact_metadata_type():
    api = FakeProvider()
    api.rows[PATH] = {"volume_id": A, "file_id": "file"}
    with pytest.raises(ValueError, match="exact no-follow"):
        validate(api)
