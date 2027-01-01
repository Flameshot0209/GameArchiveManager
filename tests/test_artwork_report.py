import csv
from urllib.error import HTTPError

import pytest

from game_archive_manager.library.artwork_providers import ArtworkResolver, CoverCandidate, CoverQuery
from game_archive_manager.library.artwork_report import (
    ArtworkReportDialog, report_rows, export_report, HEADERS,
)
from game_archive_manager.library.artwork_removal_recovery import CANCELLATION
from game_archive_manager.library.local_artwork_cache import ArtworkVersion
from game_archive_manager.library.persistent_pipeline import PipelineJob


def job(vid, state, error=None, receipt=None, stage="artwork"):
    return PipelineJob(vid, vid, stage, state, {}, {"artwork": receipt} if receipt else {}, 2, error)


def snapshots():
    versions = [ArtworkVersion(v, "game-"+v, t, c, "")
                for v, t, c in (("1", "=Formula", "GBA"), ("2", "Cancelled", "GBA"),
                                ("3", "Assigned", "PS2"), ("4", "No record", "GBA"),
                                ("5", "Acquired", "PS2"), ("6", "Has cover", "GBA"))]
    jobs = (job("1", "failed", "Libretro: no matching release"),
            job("2", "failed", CANCELLATION),
            job("3", "complete", receipt={"provider": "Libretro"}),
            job("removed", "failed", CANCELLATION))
    acquisitions = (job("5", "failed", "cover download HTTP 404"),
                    job("4", "pending", stage="download"))
    return report_rows(versions, jobs, acquisitions, lambda v: v in ("3", "6"))


def test_durable_report_includes_all_versions_and_only_safe_retry(tmp_path):
    rows = snapshots()
    assert len(rows) == 7
    by_id = {r.version_id: r for r in rows}
    assert by_id["1"].retryable
    assert not any(r.retryable for r in rows if r.version_id != "1")
    assert by_id["2"].state == "Cancelled"
    assert by_id["removed"].state == "Removed"
    assert by_id["3"].detail == "Libretro"
    assert by_id["4"].state == "Not queued"
    assert by_id["5"].source == "Acquisition"
    assert by_id["6"].state == "Cover present"
    path = tmp_path / "report.csv"
    export_report(path, rows)
    with path.open(encoding="utf-8-sig", newline="") as stream:
        contents = list(csv.reader(stream))
    assert contents[0] == list(HEADERS)
    assert any(r[0] == "'=Formula" for r in contents)
    with pytest.raises(FileExistsError):
        export_report(path, rows)


def test_report_filters_and_selected_retry(qtbot):
    calls = []
    dialog = ArtworkReportDialog(None, snapshots, lambda ids: calls.append(ids) or 1)
    qtbot.addWidget(dialog)
    dialog.console.setCurrentText("GBA")
    dialog.state.setCurrentText("Needs review")
    assert dialog.table.topLevelItemCount() == 1
    dialog.search.setText("no matching release")
    dialog.table.topLevelItem(0).setSelected(True)
    assert dialog.retry_button.isEnabled()
    dialog.retry_button.click()
    assert calls == [("1",)]
    dialog.state.setCurrentText("Cancelled")
    dialog.search.clear()
    dialog.table.topLevelItem(0).setSelected(True)
    assert not dialog.retry_button.isEnabled()


def test_resolver_reports_distinct_no_match_http_and_invalid_image():
    class Provider:
        def __init__(self, name, candidates):
            self.name, self.rows = name, candidates
        def candidates(self, query):
            return self.rows
    query = CoverQuery("Game", "GBA")
    candidates = [CoverCandidate(p, "Game", "GBA", "", "", "https://example.org/"+p)
                  for p in ("missing", "invalid")]
    def fetch(url, **kwargs):
        if url.endswith("missing"):
            raise HTTPError(url, 404, "not found", {}, None)
        return b"invalid"
    def validate(data):
        raise ValueError("bad image")
    result = ArtworkResolver([Provider("empty", []), Provider("missing", candidates[:1]),
                              Provider("invalid", candidates[1:])], fetch).retrieve(query, validate_image=validate)
    assert result.status == "unavailable"
    assert result.issues == ("empty: no matching release", "missing: cover download HTTP 404",
                             "invalid: image validation ValueError")
