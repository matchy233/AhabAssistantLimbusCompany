from PySide6.QtGui import QColor
from PySide6.QtWidgets import QHBoxLayout

from app.common.theme import (
    AccentTone,
    FontSize,
    Radius,
    Spacing,
    accent_tone,
    on_accent,
    qss_color,
    render_qss,
    render_qss_pair,
    theme_palette,
)


def test_render_qss_fills_geometry_tokens_in_px() -> None:
    template = "QFrame { border-radius: $radius_control; padding: $spacing_xs $spacing_l; margin: $spacing_xxl; font-size: $font_body; }"

    assert (
        render_qss(template, is_dark=False)
        == "QFrame { border-radius: 5px; padding: 4px 16px; margin: 32px; font-size: 14px; }"
    )


def test_render_qss_pair_shares_geometry_and_switches_colors() -> None:
    light, dark = render_qss_pair("border-radius: $radius_overlay; color: $text_primary;")

    assert light == "border-radius: 8px; color: #000000;"
    assert dark == "border-radius: 8px; color: #ffffff;"


def test_extra_overrides_geometry_and_palette_tokens() -> None:
    qss = render_qss(
        "$radius_small $spacing_s $border $accent",
        is_dark=False,
        radius_small="0px",
        border=QColor(1, 2, 3),
        accent="red",
    )

    assert qss == "0px 8px #010203 red"


def test_spacing_stays_on_4px_grid() -> None:
    assert [s % 4 for s in Spacing] == [0] * len(Spacing)


def test_tokens_plug_into_qt_geometry_apis() -> None:
    layout = QHBoxLayout()
    layout.setSpacing(Spacing.M)
    layout.setContentsMargins(Spacing.L, Spacing.S, Spacing.L, Spacing.S)

    margins = layout.contentsMargins()
    assert layout.spacing() == 12
    assert (margins.left(), margins.top()) == (16, 8)
    assert Radius.SMALL < Radius.CONTROL < Radius.OVERLAY
    assert FontSize.CAPTION < FontSize.BODY < FontSize.BODY_LARGE < FontSize.SUBTITLE < FontSize.TITLE


def test_accent_tone_blends_toward_white_monotonically() -> None:
    base = QColor("#9c080b")
    full = accent_tone(AccentTone.FULL, base)
    soft = accent_tone(AccentTone.SOFT, base)
    pale = accent_tone(AccentTone.PALE, base)

    assert full.name() == base.name()
    assert full.red() < soft.red() < pale.red()
    assert full.green() < soft.green() < pale.green()
    assert full.blue() < soft.blue() < pale.blue()


def test_theme_palette_returns_isolated_qcolors() -> None:
    first = theme_palette(is_dark=False)
    original_alpha = first.text_primary.alpha()
    first.text_primary.setAlpha(10)
    assert theme_palette(is_dark=False).text_primary.alpha() == original_alpha


def test_on_accent_picks_higher_contrast_foreground() -> None:
    assert on_accent(QColor("#ffd400")).name() == "#000000"
    assert on_accent(QColor("#1a237e")).name() == "#ffffff"


def test_qss_color_formats_opaque_and_translucent() -> None:
    assert qss_color(QColor(0x12, 0x34, 0x56, 255)) == "#123456"
    assert qss_color(QColor(0x12, 0x34, 0x56, 0x80)) == "#80123456"
