"""Launch only a disposable, generated saved-source review demonstration."""
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from tempfile import mkdtemp

from ..core.runtime_run import checked_run
from .database import LibraryDatabase
from .digital import DigitalArchive
from .decision_journal import DecisionJournal
from .manual_decision_review import ManualDecisionReview
from .pending_download_review import read_pending_snapshot
from .source_adapter import FixtureSourceCatalog, review_fixture_source
from .source_selection import SourceCandidate, SourcePolicy, SourceRequest


@dataclass(frozen=True)
class ManualDecisionDemo:
    library_path: Path
    journal: DecisionJournal
    library_sha256: str
    unflagged_version_id: str
    source: FixtureSourceCatalog

    def library_unchanged(self):
        return sha256(self.library_path.read_bytes()).hexdigest() == self.library_sha256


def create_demo(*, runtime_run=None, development_mode=False):
    if development_mode is not True:
        raise PermissionError("Explicit development-only generated demo required.")
    directory = (Path(mkdtemp(prefix="gam-manual-review-demo-")) if runtime_run is None
                 else checked_run(runtime_run).new_directory("gam-manual-review-demo-"))
    path = directory / "generated-library.sqlite3"
    library = LibraryDatabase(path)
    library.initialize()
    titles = ("Generated Adventure", "Generated Racing", "Generated Puzzle")
    versions = tuple(library.list_versions(library.create_game(title, "PS2"))[0]["id"]
                     for title in titles)
    DigitalArchive(path).initialize()
    digest = sha256(path.read_bytes()).hexdigest()
    pending = read_pending_snapshot(path, platform="PS2", development_mode=True)
    policy = SourcePolicy("generated-demo", "PS2", ("English",), ("USA",),
                          (".zip",), ((".iso",),))
    candidates = tuple(SourceCandidate(f"candidate-{i}-{j}", policy.source_id,
                      policy.platform, title, "", "", "", ("English",), "USA", ".zip", (".iso",))
                       for i, title in enumerate(titles[:2]) for j in range(2))
    source = FixtureSourceCatalog(policy.source_id, 1, candidates)
    journal = DecisionJournal.create(development_mode=True, **(
        {} if runtime_run is None else {"runtime_run": runtime_run}))
    for version in versions[:2]:
        reviewed = review_fixture_source(pending, SourceRequest(version), policy, source,
                                         development_mode=True)
        snapshot = journal.snapshot(development_mode=True)
        journal.flag(reviewed, pending, source, expected_revision=snapshot.revision,
                     development_mode=True)
    controller = ManualDecisionReview(journal, development_mode=True)
    racing = next(row for row in controller.capture().rows if row.search.target.title == titles[1])
    opened = controller.open_saved_search(racing, confirmed=True)
    controller.close_saved_search(opened, confirmed=True)
    return ManualDecisionDemo(path, journal, digest, versions[2], source)


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--development-mode", action="store_true", required=True)
    args = parser.parse_args(argv)
    from PySide6.QtWidgets import QApplication
    from .manual_decision_panel import ManualDecisionPanel
    demo = create_demo(development_mode=args.development_mode)
    print(f"Generated library: {demo.library_path}\nGenerated decision journal: {demo.journal.path}")
    app = QApplication([])
    panel = ManualDecisionPanel(ManualDecisionReview(demo.journal, development_mode=True),
                               development_mode=True)
    panel.resize(1000, 500)
    panel.show()
    result = app.exec()
    if not demo.library_unchanged():
        raise RuntimeError("Generated source library changed unexpectedly.")
    return result


if __name__ == "__main__":
    raise SystemExit(main())
