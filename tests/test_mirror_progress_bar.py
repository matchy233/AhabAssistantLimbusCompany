import pytest


@pytest.mark.parametrize(("hard", "label"), [(True, "困 难"), (False, "普 通")])
def test_mirror_progress_shows_difficulty_of_the_running_game_not_main_window_tick(
    qapp, make_config, monkeypatch, hard, label
):
    import app.page_card as page_card
    from app import mediator

    cfg = make_config()
    cfg.set_temporary_flag("hard_mirror", not hard, permanent=False)
    monkeypatch.setattr(page_card, "cfg", cfg)
    page = page_card.PageMirror()
    try:
        mediator.mirror_signal.emit(0, 3, hard)
        mediator.mirror_signal.emit(1, 3, hard)
        assert page.bar is not None
        assert label in page.bar.format()
    finally:
        page.destroy_mirror_bar()
        mediator.mirror_signal.disconnect(page.update_mirror_bar)
        mediator.mirror_bar_kill_signal.disconnect(page.destroy_mirror_bar)
        page.deleteLater()
