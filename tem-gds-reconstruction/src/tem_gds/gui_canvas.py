"""Interactive image and layout views for the desktop application."""

from collections.abc import Iterable

import numpy as np
from PySide6.QtCore import QPoint, QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QBrush, QColor, QImage, QPainter, QPen, QPixmap, QPolygonF, QTransform
from PySide6.QtWidgets import QGraphicsItem, QGraphicsScene, QGraphicsView


_BACKGROUND = QColor("#18242e")
_MARKER = QColor("#ffc96d")


def array_pixmap(array: np.ndarray) -> QPixmap:
    pixels = np.ascontiguousarray(array, dtype=np.uint8)
    height, width, channels = pixels.shape
    image_format = QImage.Format.Format_RGB888 if channels == 3 else QImage.Format.Format_RGBA8888
    image = QImage(pixels.data, width, height, pixels.strides[0], image_format)
    return QPixmap.fromImage(image)


def label_colors(labels: np.ndarray, palette: dict[int, tuple[int, int, int]]) -> np.ndarray:
    colors = np.zeros((max(int(labels.max(initial=0)), max(palette, default=0)) + 1, 3), dtype=np.uint8)
    colors[:] = (82, 99, 111)
    for label, color in palette.items():
        colors[label] = color
    return colors[labels]


def outline_pen(color: QColor, width: float = 1) -> QPen:
    pen = QPen(color)
    pen.setWidthF(width)
    pen.setCosmetic(True)
    return pen


class GeometryView(QGraphicsView):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setScene(QGraphicsScene(self))
        self.setBackgroundBrush(QBrush(_BACKGROUND))
        self.setMinimumSize(280, 200)
        self.setTransformationAnchor(self.ViewportAnchor.AnchorUnderMouse)
        self.setResizeAnchor(self.ViewportAnchor.AnchorViewCenter)
        self._pan_origin: QPoint | None = None
        self._fit_bounds: QRectF | None = None
        self._auto_fit = True

    def fit_content(self):
        if self._fit_bounds and not self._fit_bounds.isEmpty():
            self._auto_fit = True
            self.fitInView(self._fit_bounds, Qt.AspectRatioMode.KeepAspectRatio)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self._auto_fit:
            self.fit_content()

    def wheelEvent(self, event):
        if not self._fit_bounds:
            return
        factor = 1.2 ** (event.angleDelta().y() / 120)
        if 0.001 <= self.transform().m11() * factor <= 1500:
            self._auto_fit = False
            self.scale(factor, factor)
        event.accept()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.MiddleButton:
            self._pan_origin = event.position().toPoint()
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._pan_origin is not None:
            position = event.position().toPoint()
            offset = position - self._pan_origin
            self._pan_origin = position
            self._auto_fit = False
            x_scroll = self.horizontalScrollBar()
            y_scroll = self.verticalScrollBar()
            x_scroll.setValue(x_scroll.value() - offset.x())
            y_scroll.setValue(y_scroll.value() - offset.y())
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.MiddleButton and self._pan_origin is not None:
            self._pan_origin = None
            self.unsetCursor()
            event.accept()
            return
        super().mouseReleaseEvent(event)


class ImageCanvas(GeometryView):
    clicked = Signal(int, int)
    stroke = Signal(int, int, int, int)
    stroke_started = Signal()
    stroke_finished = Signal()
    position_changed = Signal(int, int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMouseTracking(True)
        self._image = self.scene().addPixmap(QPixmap())
        self._overlay = self.scene().addPixmap(QPixmap())
        self._overlay.setOpacity(0.5)
        self._markers = []
        self._last_paint = None
        self._shape = (0, 0)
        self.painting = False

    def set_image(self, array: np.ndarray, *, fit: bool = True, pixel_spacing=(1, 1)):
        self._image.setPixmap(array_pixmap(array))
        self._shape = array.shape[:2]
        height, width = self._shape
        sx, sy = pixel_spacing
        transform = QTransform.fromScale(sx, sy)
        self._image.setTransform(transform)
        self._overlay.setTransform(transform)
        if fit or self._fit_bounds is None:
            self._fit_bounds = QRectF(0, 0, width * sx, height * sy)
            self.scene().setSceneRect(self._fit_bounds)
            self.fit_content()

    def clear_image(self):
        self._image.setPixmap(QPixmap())
        self._overlay.setPixmap(QPixmap())
        self._shape = (0, 0)
        self._fit_bounds = None

    def set_overlay(self, rgba: np.ndarray | None):
        self._overlay.setPixmap(array_pixmap(rgba) if rgba is not None else QPixmap())

    def set_opacity(self, opacity: float):
        self._overlay.setOpacity(opacity)

    def set_markers(self, markers: Iterable[tuple[tuple[float, float], tuple[float, float]]]):
        for item in self._markers:
            self.scene().removeItem(item)
        self._markers.clear()
        pen = outline_pen(_MARKER, 2)
        for start, end in markers:
            self._markers.append(self.scene().addLine(*start, *end, pen))

    def _pixel(self, event) -> tuple[int, int] | None:
        mapped = self._image.mapFromScene(self.mapToScene(event.position().toPoint()))
        height, width = self._shape
        if 0 <= mapped.x() < width and 0 <= mapped.y() < height:
            return int(mapped.x()), int(mapped.y())
        return None

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and (pixel := self._pixel(event)):
            if self.painting:
                self._last_paint = pixel
                self.stroke_started.emit()
                self.stroke.emit(*pixel, *pixel)
            else:
                self.clicked.emit(*pixel)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if pixel := self._pixel(event):
            self.position_changed.emit(*pixel)
            if self._last_paint is not None:
                if pixel != self._last_paint:
                    self.stroke.emit(*self._last_paint, *pixel)
                    self._last_paint = pixel
                event.accept()
                return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._last_paint is not None:
            self._last_paint = None
            self.stroke_finished.emit()
            event.accept()
            return
        super().mouseReleaseEvent(event)


class LayoutCanvas(GeometryView):
    clicked = Signal(float, float)
    position_changed = Signal(float, float)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setRenderHint(QPainter.RenderHint.Antialiasing)
        self.setMouseTracking(True)
        self._guides = []

    def set_polygons(self, polygons: Iterable[np.ndarray]):
        self.scene().clear()
        self._guides.clear()
        fill = QBrush(QColor("#233e50"))
        pen = outline_pen(QColor("#5abdc4"), 1.15)
        for polygon in polygons:
            points = QPolygonF([QPointF(float(x), -float(y)) for x, y in polygon])
            self.scene().addPolygon(points, pen, fill)
        bounds = self.scene().itemsBoundingRect()
        if bounds.isEmpty():
            bounds = QRectF(0, -1, 1, 1)
        padding = max(bounds.width(), bounds.height()) * 0.07
        self._fit_bounds = bounds.adjusted(-padding, -padding, padding, padding)
        self.scene().setSceneRect(self._fit_bounds)
        self.fit_content()

    def set_guides(self, box=None, cut=None, transverse=None, anchor=None, reference=None):
        for item in self._guides:
            self.scene().removeItem(item)
        self._guides.clear()
        if box is not None:
            pen = outline_pen(QColor("#e0eef3"), 1.5)
            pen.setStyle(Qt.PenStyle.DashLine)
            points = QPolygonF([QPointF(float(x), -float(y)) for x, y in box])
            self._guides.append(self.scene().addPolygon(points, pen))
        for endpoints, color, width in ((cut, _MARKER, 2.3), (transverse, QColor("#db81ca"), 1.8)):
            if endpoints is not None:
                (x0, y0), (x1, y1) = endpoints
                self._guides.append(self.scene().addLine(x0, -y0, x1, -y1, outline_pen(color, width)))
        for point, color in ((anchor, _MARKER), (reference, QColor("#82e7bf"))):
            if point is not None:
                dot = self.scene().addEllipse(-3.3, -3.3, 6.6, 6.6, outline_pen(_BACKGROUND), QBrush(color))
                dot.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIgnoresTransformations)
                dot.setPos(float(point[0]), -float(point[1]))
                self._guides.append(dot)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._fit_bounds:
            pt = self.mapToScene(event.position().toPoint())
            self.clicked.emit(pt.x(), -pt.y())
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._fit_bounds:
            pt = self.mapToScene(event.position().toPoint())
            self.position_changed.emit(pt.x(), -pt.y())
        super().mouseMoveEvent(event)
