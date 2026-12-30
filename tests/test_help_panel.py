from test_existing_archive import fixture
from test_connected_library import qapp
from game_archive_manager.library.help_panel import GUIDES,HelpPanel,context_key


def test_help_search_and_context(qapp):
    panel=HelpPanel()
    assert len(GUIDES)==panel.topics.count()
    panel.search.setText("exact device model")
    assert panel.topics.count()>0
    panel.select_context("Prepare Console Media")
    assert panel.topics.currentData()=="media" and "filesystem" in panel.body.toPlainText()
    panel.search.setText("not-a-real-topic-123456")
    assert panel.topics.count()==0 and "No matching" in panel.body.toPlainText()
    panel.select_context("Acquisition")
    assert panel.topics.currentData()=="acquisition"
    assert "Stop After Current" in panel.body.toPlainText()
    assert context_key("Review Retained Originals")=="cleanup"
    assert context_key("Help") is None
    panel.close()


def test_live_help_menu_and_context(fixture,qapp):
    from game_archive_manager.app import MainWindow
    session,lib,vid,other,game=fixture
    window=MainWindow(application_acquisition_session=session)
    connected=window.application_library_view.connected_panel
    try:
        connected.library_menu.populate()
        assert "Help (F1)" in [a.text() for a in connected.library_menu.menu().actions()]
        assert connected.open_media_setup()
        connected.help_shortcut.activated.emit()
        assert connected.help_panel.topics.currentData()=="media"
        assert connected.workspace_tabs.tabText(connected.workspace_tabs.currentIndex())=="Help"
        panel=connected.help_panel
        connected.open_help()
        assert panel is connected.help_panel and panel.topics.currentData()=="media"
        assert connected._close_page(panel)
        assert connected.open_conversion()
        connected.help_shortcut.activated.emit()
        assert panel.topics.currentData()=="conversion"
    finally:
        window.close();qapp.processEvents()
