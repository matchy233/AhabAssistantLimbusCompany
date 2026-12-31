from PySide6.QtCore import QRectF
from PySide6.QtGui import QPainterPath

# 控制点离弧线端点的距离占圆角半径的比例。圆弧是 0.552；0.66 和 CSS corner-shape: superellipse(1.25) 的弧线中点重合
_HANDLE = 0.66


def continuous_rounded_rect(rect: QRectF, radius: float) -> QPainterPath:
    """连续圆角矩形：直线到弧线的弯曲程度逐渐变化。QSS 的 border-radius 和 addRoundedRect 只能画圆弧。"""
    left, top, right, bottom = rect.left(), rect.top(), rect.right(), rect.bottom()
    inset = radius * (1 - _HANDLE)
    path = QPainterPath()
    path.moveTo(left + radius, top)
    path.lineTo(right - radius, top)
    path.cubicTo(right - inset, top, right, top + inset, right, top + radius)
    path.lineTo(right, bottom - radius)
    path.cubicTo(right, bottom - inset, right - inset, bottom, right - radius, bottom)
    path.lineTo(left + radius, bottom)
    path.cubicTo(left + inset, bottom, left, bottom - inset, left, bottom - radius)
    path.lineTo(left, top + radius)
    path.cubicTo(left, top + inset, left + inset, top, left + radius, top)
    path.closeSubpath()
    return path
