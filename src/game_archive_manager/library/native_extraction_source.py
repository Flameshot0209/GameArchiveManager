"""Process-local verified generated browser-file handoff to the extraction engine.

No caller path, external archive, restart adoption, reservation or worker start.
The original Qt owner issues the handoff only after exact native completion,
verification, closed review and durable queue acknowledgement. Subsequent
reads need no Qt object; they revalidate the exact ordinary file and durable
decision/queue receipt. This is cooperative evidence, not protection from
hostile writers or real-source authentication.
"""
from dataclasses import asdict, dataclass
from hashlib import sha256
from pathlib import Path

from .decision_journal import DecisionJournal
from .fixture_acquisition_plan import PlannedMember
from .persistent_job_journal import PersistentJobJournal
from .persistent_storage_reservations import _json
from .synthetic_finalization import _read_regular
from .synthetic_transfer import _dir_id
from .zip_fixture import review_zip_fixture

_DEV = {"development_mode": True}


@dataclass(frozen=True)
class NativeFixtureExtractionSource:
    decision_store_id: str
    flag_id: str
    game_id: str
    version_id: str
    session_id: str
    transfer_id: str
    stream_id: str
    candidate_id: str
    source_id: str
    source_revision: int
    native_request_id: int
    queue_journal_id: str
    reservation_store_id: str
    queue_identity_sha256: str
    queue_revision: int
    queue_event_sha256: str
    input_volume_id: str
    destination_volume_id: str
    archive_bytes: int
    archive_sha256: str
    directory_identity: tuple[int, int]
    output_identity: tuple[int, int]

    @property
    def fingerprint(self):
        # Explicit source kind prevents confusion with the existing finalizers.
        value = {"kind": "native-generated-browser-v1", "source": asdict(self)}
        return sha256(_json(value).encode("utf-8")).hexdigest()


class NativeFixtureExtractionHandoff:
    """Immutable source scope issued by the native owner, never by a path caller."""
    def __init__(self):
        raise TypeError("Use capture() with an exact completed generated native session.")

    @classmethod
    def capture(cls, native, journal, *, development_mode=False):
        if development_mode is not True:
            raise PermissionError("Explicit development-only native extraction handoff required.")
        # Import lazily: workers and ordinary application startup need no Qt.
        from .fixture_qt_download import FixtureQtDownload, _FILENAME
        if (type(native) is not FixtureQtDownload or type(journal) is not PersistentJobJournal):
            raise ValueError("Exact native generated session and job journal required.")
        native._owner()
        runtime_run = native._runtime_run
        if runtime_run is not None:
            runtime_run.require_directory(native._directory, "gam-native-browser-fixture-")
            runtime_run.require_directory(native._controller._journal.path.parent, "gam-decision-fixture-")
            root = journal.store.reservation_store.fixture_root
            runtime_run.require_directory(root, "gam-manual-review-demo-")
            runtime_run.require_directory(journal.store.path.parent, "gam-job-fixture-", parent=root)
            runtime_run.require_directory(journal.store.reservation_store.path.parent,
                                          "gam-reservation-fixture-", parent=root)
        if (native.status.phase != "completed" or not native.can_dispose or native.review_open
                or not native._accepted_native or native._native is None
                or not native._native.isFinished() or native._file_identity is None
                or type(native.status.native_request_id) is not int
                or native._native.id() != native.status.native_request_id
                or journal._reservations is not native._inputs["reservations"]):
            raise ValueError("Exact stopped, closed, completed native download and original queue required.")
        if native._extraction_handoff is not None:
            handle = native._extraction_handoff
            if handle._journal is not journal:
                raise ValueError("Native source already bound to another queue.")
            handle.read()
            return handle
        item = native._item()
        flag = item.row.flag
        intent, binding, receipt, transfer = (flag.extraction_intent, flag.queue_binding,
                                              flag.queue_receipt, flag.transfer)
        if (flag.status != "extraction_queued" or intent is None or binding is None or receipt is None
                or transfer is None or transfer.stream is None
                or transfer.stream.last_signal is None
                or transfer.stream.last_signal.action != "complete"
                or transfer.planned_intent != intent or transfer.received_bytes != intent.archive_bytes
                or transfer.candidate_id != native._request_handle.candidate_id
                or transfer.transfer_id != native._request_handle.transfer_id
                or intent.archive_sha256 != native.status.file_sha256):
            raise ValueError("Exact verified and acknowledged native extraction intent required.")
        artifact = native._read_completed()
        archive = review_zip_fixture(artifact.payload, **_DEV)
        members = tuple(PlannedMember(m.name, m.byte_count, m.sha256) for m in archive.members)
        if (archive.archive_sha256 != intent.archive_sha256 or archive.archive_bytes != intent.archive_bytes
                or members != intent.members):
            raise ValueError("Native ZIP differs from verified member and byte intent.")
        if (native._output != native._directory / _FILENAME
                or not native._directory.name.startswith("gam-native-browser-fixture-")
                or _dir_id(native._directory) != native._directory_id):
            raise ValueError("Exact generated native output directory required.")
        handle = cls.__new__(cls)
        handle._runtime_run = runtime_run
        handle._decision = native._controller._journal
        handle._journal = journal
        handle._flag = flag
        handle._directory = native._directory
        handle._filename = _FILENAME
        handle._oracle = artifact.payload
        handle._source = NativeFixtureExtractionSource(item.row.store_id, flag.flag_id,
            flag.context.game_id, flag.context.version_id, flag.session_id,
            transfer.transfer_id, transfer.stream.identity.stream_id, transfer.candidate_id,
            flag.context.source_id, flag.context.source_revision, native.status.native_request_id,
            binding.journal_id, binding.reservation_store_id, binding.identity_sha256,
            receipt.queue_revision, receipt.event_sha256, intent.staging_volume_id,
            intent.destination_volume_id, intent.archive_bytes, intent.archive_sha256,
            native._directory_id, native._file_identity)
        handle.read()
        # Retain source bytes for historical inspection rather than deleting the
        # exact input evidence when the native Qt owner is later disposed.
        native._extraction_handoff = handle
        return handle

    @property
    def evidence(self):
        return self._source

    @property
    def demand(self):
        return self._flag.extraction_intent.demand

    def _observation(self):
        if self._runtime_run is not None:
            self._runtime_run.checked_directory()
        if (type(self._decision) is not DecisionJournal or type(self._journal) is not PersistentJobJournal
                or self._decision.store_id != self._source.decision_store_id
                or self._journal.store.journal_id != self._source.queue_journal_id
                or self._journal.store.reservation_store.store_id != self._source.reservation_store_id):
            raise ValueError("Native handoff decision or queue identity changed.")
        state = self._decision.snapshot(**_DEV)
        current = next((f for f in state.flags if f.flag_id == self._source.flag_id), None)
        if current != self._flag:
            raise ValueError("Exact verified native decision flag changed.")
        observation = self._decision.inspect_fixture_queue(current.flag_id, self._journal, **_DEV)
        if (observation.decision_revision != state.revision or observation.status != "acknowledged"
                or observation.binding != current.queue_binding or observation.job is None
                or observation.job.kind != "extract" or observation.job.demand != self.demand):
            raise ValueError("Acknowledged native extraction queue evidence changed.")
        return observation

    def read(self):
        """Read exact actual bytes twice, with stable decision/job evidence; no writes."""
        observation = self._observation()
        source = self._source
        directory = self._directory
        if not isinstance(directory, Path):
            raise ValueError("Exact generated input directory required.")
        if _dir_id(directory) != source.directory_identity:
            raise ValueError("Native source directory identity changed.")
        path = directory / self._filename
        identity, data = _read_regular(path, source.archive_bytes, source.output_identity)
        if (identity != source.output_identity or data != self._oracle
                or sha256(data).hexdigest() != source.archive_sha256
                or _read_regular(path, source.archive_bytes, identity)[1] != data
                or _dir_id(directory) != source.directory_identity
                or self._observation() != observation):
            raise ValueError("Native source bytes, identity or queue evidence changed.")
        return source, data

    def read_for_gate(self, gate):
        if gate._journal is not self._journal or gate._runtime_run is not self._runtime_run:
            raise ValueError("Native source belongs to a different exact worker journal.")
        return self.read()
