"""Explicit, reviewed retry of a validated synthetic transfer prefix.

Only the immediate next reserved attempt of a failed/interrupted download
can append to a checkpointed partial file. The former claim must already be
released and acknowledged through the normal reviewed lifecycle. A new full
logical budget remains reserved throughout; this is intentionally conservative.
No network, automatic recovery/release, truncation, rename or final publication.
"""
from dataclasses import dataclass
from hashlib import sha256

from .synthetic_transfer import MAX_CHUNK_BYTES, TransferProgress, TransferResult
from .http_fixture_range_reader import require_source, read_chunk
from .transfer_checkpoints import (
    MAX_CHECKPOINT_CHUNKS, PartialInspection, PersistentTransferCheckpoints,
    _retry_chain,
)


@dataclass(frozen=True)
class ResumePreview:
    inspection: PartialInspection
    checkpoint_history: tuple
    job_history: tuple
    reservation_history: tuple
    reservation_id: str
    chunk_size: int

    @property
    def bytes_remaining(self):
        return self.inspection.total_bytes - self.inspection.observed_bytes


class GuardedSyntheticResume:
    """Issue one reviewed preview; revalidate it under the same worker gate."""

    def __init__(self, checkpoints, *, development_mode=False, range_reader=None):
        if development_mode is not True:
            raise PermissionError("Explicit development-only resume opt-in required.")
        if type(checkpoints) is not PersistentTransferCheckpoints:
            raise ValueError("Exact persistent synthetic checkpoint service required.")
        require_source(checkpoints._source, checkpoints.store.source_id, range_reader)
        self._range_reader = range_reader
        self._book = checkpoints
        self._gate = checkpoints._gate
        self._issued = None

    def _preview_held(self, session, chunk_size):
        if type(chunk_size) is not int or not 0 < chunk_size <= MAX_CHUNK_BYTES:
            raise ValueError("Positive bounded resume chunk size required.")
        book = self._book
        require_source(book._source, book.store.source_id, self._range_reader)
        history = book.history()
        inspection = book._inspect_held(session)
        if (inspection.status != "validated_partial" or not history
                or inspection.checkpoint != history[-1]):
            raise ValueError("Exact validated partial checkpoint required.")
        # The row that binds a new attempt consumes a checkpoint slot, too.
        remaining = inspection.total_bytes - inspection.observed_bytes
        chunks = (remaining + chunk_size - 1) // chunk_size
        if len(history) + 1 + chunks > MAX_CHECKPOINT_CHUNKS + 2:
            raise ValueError("Resume exceeds bounded checkpoint history limit.")
        jobs = self._gate._journal.history()
        fresh = _retry_chain(jobs, book.store, history[-1].ownership)
        current = session._job(book.store.job_id, None, "reserved")
        if (current != fresh or current.demand.download.bytes_required is None
                or current.demand.download.bytes_required < book.store.source_size
                or any(job.state == "started" for job in self._gate._journal.jobs)):
            raise ValueError("Exact fresh reserved download job without unresolved writers required.")
        ledger = self._gate._reservations.history()
        claims = self._gate._reservations.outstanding
        if (any(c.reservation_id == history[-1].ownership.reservation_id for c in claims)
                or not any(c.reservation_id == current.reservation_id and c.demand == current.demand
                           for c in claims)):
            raise ValueError("Exact fresh outstanding reservation required for resume.")
        return ResumePreview(inspection, history, jobs, ledger, current.reservation_id, chunk_size)

    def preview(self, *, chunk_size=64 * 1024):
        self._issued = None
        with self._gate.hold() as session:
            plan = self._preview_held(session, chunk_size)
        self._issued = plan
        return plan

    def confirm(self, plan, *, confirmed=False, on_progress=None, should_pause=None):
        """Append only missing bytes after exact review; pause is interrupted.

        Callbacks are synchronous trusted observers and must not write files or
        change journal/ledger state. No separate worker is launched. If durable
        retry binding fails, the new started intent remains unresolved; a
        later reviewer must not skip over that attempt. No automatic release.
        """
        if confirmed is not True:
            raise PermissionError("Explicit resume confirmation required.")
        if type(plan) is not ResumePreview or plan is not self._issued:
            raise ValueError("Exact current issued resume preview required.")
        if any(cb is not None and not callable(cb) for cb in (on_progress, should_pause)):
            raise ValueError("Callable resume progress/pause hooks required.")
        self._issued = None
        book = self._book
        with self._gate.hold() as session:
            if self._preview_held(session, plan.chunk_size) != plan:
                raise ValueError("Resume evidence changed; review again.")
            identity = plan.inspection.checkpoint.output_identity
            written = plan.inspection.observed_bytes
            total = book.store.source_size
            source = book._source
            owner = None
            bound = False
            outcome = "completed"
            error = None
            stream = None

            def progress():
                return TransferProgress(book.store.source_id, owner.job_id,
                                        owner.attempt_id, written, total)

            def pause():
                if should_pause is None:
                    return False
                value = should_pause(progress())
                if type(value) is not bool:
                    raise ValueError("Pause hook must return an explicit boolean.")
                return value

            def verify_prefix():
                book._check_stream(stream, identity, written)
                stream.seek(0)
                if stream.read(written + 1) != source[:written]:
                    raise ValueError("Resume output content changed.")
                book._check_stream(stream, identity, written)
                stream.seek(written)

            # Verify again on the same open handle that will receive writes.
            # r+b does not truncate or create a missing file.
            try:
                with book.partial_path.open("r+b", buffering=0) as stream:
                    verify_prefix()
                    owner = session.start(book.store.job_id,
                                          reason="Reviewed synthetic resume start", confirmed=True)
                    if owner.reservation_id != plan.reservation_id:
                        raise ValueError("Resume reservation changed.")
                    # Append the new attempt boundary at the existing offset.
                    # Failure here deliberately retains the unresolved start.
                    book.record(session, owner, stream, written)
                    bound = True
                    if on_progress is not None:
                        on_progress(progress())
                    while written < total:
                        if pause():
                            outcome = "interrupted"
                            break
                        book._owned(session, owner)
                        book._check_stream(stream, identity, written)
                        if stream.tell() != written:
                            raise ValueError("Resume output offset changed.")
                        chunk = read_chunk(source, book.store.source_id, self._range_reader,
                                           written, plan.chunk_size)
                        count = stream.write(chunk)
                        if type(count) is not int or not 0 <= count <= len(chunk):
                            raise OSError("Invalid resumed write count.")
                        written += count
                        if count != len(chunk):
                            raise OSError("Short resumed write.")
                        book.record(session, owner, stream, written)
                        if on_progress is not None:
                            on_progress(progress())
                    # Validate exact output bytes again, even after a pause.
                    verify_prefix()
                    book._owned(session, owner)
                    # Each recorded checkpoint has already flushed its bytes.
                inspection = book._inspect_held(session)
                if (inspection.observed_bytes != written
                        or inspection.status != ("validated_complete" if written == total
                                                  else "validated_partial")
                        or inspection.checkpoint.ownership != owner):
                    raise ValueError("Closed resumed output no longer matches checkpoint.")
                if outcome == "completed" and sha256(source).hexdigest() != book.store.source_digest:
                    raise ValueError("Original synthetic source changed.")
            except Exception as exc:
                if not bound or (stream is not None and not stream.closed):
                    raise
                outcome = "failed"
                error = type(exc).__name__ + ": " + str(exc)
            session.stop(owner, outcome=outcome, reason="Synthetic resume " + outcome,
                         writes_stopped=True, confirmed=True)
            return TransferResult(owner, book.store.source_id, outcome, written,
                                  total, book.partial_path, error)
