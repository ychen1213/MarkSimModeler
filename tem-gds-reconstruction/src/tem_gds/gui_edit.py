"""Guided TEM material segmentation and image calibration."""

import cv2
import numpy as np
from PySide6.QtCore import QSignalBlocker, Qt, Signal
from PySide6.QtGui import QColor, QIcon, QPixmap
from PySide6.QtWidgets import (
    QCheckBox, QColorDialog, QComboBox, QDoubleSpinBox, QFormLayout, QGridLayout,
    QGroupBox, QHBoxLayout, QHeaderView, QInputDialog, QLabel, QMenu, QPushButton,
    QScrollArea, QSizePolicy, QSlider, QSpinBox, QSplitter, QTableWidget, QTableWidgetItem,
    QToolButton, QVBoxLayout, QWidget,
)

from .gui_canvas import ImageCanvas, label_colors
from .project import Material, UNKNOWN
from .segmentation import colors_to_labels, seeds_to_labels


def controls_button(text, callback):
    button = QPushButton(text)
    button.clicked.connect(lambda: callback())
    return button


def number(default=0, minimum=-1e9, maximum=1e9, decimals=4):
    edit = QDoubleSpinBox()
    edit.setRange(minimum, maximum)
    edit.setDecimals(decimals)
    edit.setValue(default)
    edit.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
    edit.setMinimumWidth(68)
    return edit


def set_values(fields, values):
    for field, value in zip(fields, values, strict=True):
        with QSignalBlocker(field):
            field.setValue(value)


def get_values(fields):
    return tuple(field.value() for field in fields)


def field_row(fields):
    row = QWidget()
    layout = QHBoxLayout(row)
    layout.setContentsMargins(0, 0, 0, 0)
    for field in fields:
        layout.addWidget(field)
    return row


def label(text):
    widget = QLabel(text)
    widget.setWordWrap(True)
    return widget


def split_panel(panel, canvas, caption):
    scroll = QScrollArea()
    scroll.setWidgetResizable(True)
    scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    scroll.setWidget(panel)
    scroll.setMinimumWidth(355)
    viewer = QWidget()
    viewer_layout = QVBoxLayout(viewer)
    viewer_layout.setContentsMargins(2, 0, 0, 0)
    viewer_layout.addWidget(canvas, 1)
    viewer_layout.addWidget(caption)
    splitter = QSplitter(Qt.Orientation.Horizontal)
    splitter.addWidget(scroll)
    splitter.addWidget(viewer)
    splitter.setCollapsible(0, False)
    splitter.setCollapsible(1, False)
    splitter.setSizes([380, 700])
    splitter.setStretchFactor(1, 1)
    return splitter


class TemEditor(QWidget):
    changed = Signal()
    status = Signal(str)
    problem = Signal(str)
    open_image = Signal()
    open_mask = Signal()

    PALETTE = ((13, 26, 39), (89, 145, 197), (238, 186, 90), (99, 202, 162),
               (226, 125, 121), (164, 133, 204), (109, 199, 221))

    def __init__(self, parent=None):
        super().__init__(parent)
        self.image = None
        self.labels = None
        self.seeds = None
        self._history = []
        self._scale_points = []
        self._scale_axes = set()
        self.scale_ready = False
        self.anchor_ready = False
        self.segmentation_ready = False
        self._cue = "导入 TEM 后，按左侧步骤处理。"

        self.canvas = ImageCanvas()
        self.canvas.clicked.connect(self._image_click)
        self.canvas.stroke_started.connect(self._remember)
        self.canvas.stroke.connect(self._brush)
        self.canvas.stroke_finished.connect(self._finish_stroke)
        self.canvas.position_changed.connect(self._position)
        self.caption = label(self._cue)

        panel = QWidget()
        controls = QVBoxLayout(panel)
        self.correction = self._segmentation_group()
        self.advanced = self._advanced_group()
        self.advanced.hide()
        controls.addWidget(self._material_group())
        controls.addWidget(self._calibration_group())
        self.advanced_toggle = QToolButton()
        self.advanced_toggle.setText("高级选项")
        self.advanced_toggle.setCheckable(True)
        self.advanced_toggle.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.advanced_toggle.setArrowType(Qt.ArrowType.RightArrow)
        self.advanced_toggle.toggled.connect(self._toggle_advanced)
        controls.addWidget(self.advanced_toggle, alignment=Qt.AlignmentFlag.AlignLeft)
        controls.addWidget(self.advanced)
        controls.addStretch()
        layout = QVBoxLayout(self)
        layout.addWidget(split_panel(panel, self.canvas, self.caption))
        self.set_materials(self._default_materials())
        self._mode_changed()
        self._refresh_progress()

    def _default_materials(self):
        return Material(0, "空气", self.PALETTE[0]), Material(1, "材料 1", self.PALETTE[1])

    def _material_group(self):
        group = QGroupBox("1 · 标注材料")
        layout = QVBoxLayout(group)
        self.auto_color = controls_button("识别彩色区域", self._auto_colors)
        self.auto_color.setProperty("role", "primary")
        self.auto_color.setToolTip("适合不同材料已用不同颜色标出的截面图。")
        layout.addWidget(self.auto_color)
        self.segmentation_state = label("彩色分区图可一键识别。灰度图可用种子修正。")
        layout.addWidget(self.segmentation_state)
        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["ID", "名称", "取样色", "Lumerical"])
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        rows = self.table.verticalHeader()
        rows.setMinimumSectionSize(20)
        rows.setDefaultSectionSize(23)
        rows.hide()
        self.table.setSelectionBehavior(self.table.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(self.table.SelectionMode.SingleSelection)
        self.table.setMinimumHeight(82)
        self.table.setMaximumHeight(139)
        self.table.setColumnHidden(0, True)
        self.table.setColumnHidden(3, True)
        self.table.cellChanged.connect(self._materials_changed)
        self.table.cellDoubleClicked.connect(self._choose_color)
        layout.addWidget(self.table)
        self.correction_toggle = QToolButton()
        self.correction_toggle.setText("修正分区")
        self.correction_toggle.setCheckable(True)
        self.correction_toggle.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.correction_toggle.setArrowType(Qt.ArrowType.RightArrow)
        self.correction_toggle.toggled.connect(self._toggle_correction)
        layout.addWidget(self.correction_toggle, alignment=Qt.AlignmentFlag.AlignLeft)
        layout.addWidget(self.correction)
        self.correction.hide()
        return group

    def _segmentation_group(self):
        group = QWidget()
        form = QFormLayout(group)
        form.setContentsMargins(0, 0, 0, 0)
        self.mode = QComboBox()
        for name, key in (("浏览", "inspect"), ("涂抹材料", "paint"), ("擦除标注", "erase"),
                          ("涂抹灰度种子", "seed"), ("擦除灰度种子", "clear_seed"),
                          ("取样颜色", "sample"), ("标定比例尺", "scale"), ("选择对应点", "anchor")):
            self.mode.addItem(name, key)
        self.mode.currentIndexChanged.connect(self._mode_changed)
        self.brush_size = QSpinBox()
        self.brush_size.setRange(1, 1000)
        self.brush_size.setValue(9)
        self.tolerance = number(14, 0, 200, 2)
        self.opacity = QSlider(Qt.Orientation.Horizontal)
        self.opacity.setRange(0, 100)
        self.opacity.setValue(48)
        self.opacity.valueChanged.connect(lambda value: self.canvas.set_opacity(value / 100))
        form.addRow("修正工具", self.mode)
        form.addRow("笔刷直径 (px)", self.brush_size)
        air = QToolButton()
        air.setText("空气设置")
        air.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        menu = QMenu(air)
        menu.addAction("将所选颜色设为空气", self._set_air)
        menu.addAction("截面没有空气区域", self._clear_air)
        air.setMenu(menu)
        form.addRow(field_row([
            controls_button("添加材料", self._add_material), air, controls_button("撤销", self._undo),
        ]))
        form.addRow(controls_button("按种子分区", self._by_seeds))
        self.canvas.set_opacity(0.48)
        return group

    def _calibration_group(self):
        scale = QGroupBox("2 · 标定尺寸")
        scale_box = QVBoxLayout(scale)
        self.scale_button = controls_button("点击比例尺两端", lambda: self._select_mode("scale"))
        scale_box.addWidget(self.scale_button)
        self.scale_state = label("未标定")
        self.scale_state.setToolTip("点击比例尺两端，然后输入实际长度（nm）。")
        scale_box.addWidget(self.scale_state)
        anchor = QGroupBox("3 · 选择对应点")
        anchor_box = QVBoxLayout(anchor)
        self.anchor_button = controls_button("在图像中选一点", lambda: self._select_mode("anchor"))
        anchor_box.addWidget(self.anchor_button)
        self.anchor_state = label("未选点")
        self.anchor_state.setToolTip("选一个可在 GDS 切线上对应的位置。此点的截面高度设为零。")
        anchor_box.addWidget(self.anchor_state)
        return field_row((scale, anchor))

    def _advanced_group(self):
        group = QWidget()
        form = QFormLayout(group)
        form.setContentsMargins(0, 0, 0, 0)
        self.pixel_nm = (number(1, 0.0001), number(1, 0.0001))
        self.anchor_px = (number(), number())
        self.flip_x = QCheckBox("翻转 TEM 水平映射")
        self.scale_axis = QComboBox()
        self.scale_axis.addItem("各向同性标尺", "isotropic")
        self.scale_axis.addItem("仅校准水平轴", "x")
        self.scale_axis.addItem("仅校准竖直轴", "z")
        for field in self.pixel_nm:
            field.valueChanged.connect(lambda _: self._manual_calibration_edited(scale=True))
        for field in self.anchor_px:
            field.valueChanged.connect(lambda _: self._manual_calibration_edited(scale=False))
        self.flip_x.toggled.connect(lambda _: self.changed.emit())
        form.addRow("比例尺方向", self.scale_axis)
        form.addRow("水平 / 竖直 (nm/px)", field_row(self.pixel_nm))
        form.addRow(controls_button("确认手动标定", self._confirm_scale))
        form.addRow("对应点列 / 行 (px)", field_row(self.anchor_px))
        form.addRow(controls_button("确认对应点坐标", self._confirm_anchor))
        form.addRow(self.flip_x)
        form.addRow("颜色容差 (Lab)", self.tolerance)
        form.addRow("叠加透明度", self.opacity)
        form.addRow(field_row([
            controls_button("按取样颜色分区", self._by_color), controls_button("移除所选材料", self._remove_material),
        ]))
        form.addRow(field_row([
            controls_button("更换 TEM 图像…", self.open_image.emit), controls_button("导入 ID 掩膜…", self.open_mask.emit),
        ]))
        return group

    def _row_material(self, row):
        cells = [self.table.item(row, col) for col in range(4)]
        color = cells[2].background().color()
        return Material(int(cells[0].text()), cells[1].text(),
                        (color.red(), color.green(), color.blue()), cells[3].text())

    def materials(self):
        return tuple(self._row_material(row) for row in range(self.table.rowCount()))

    def set_materials(self, materials):
        with QSignalBlocker(self.table):
            self.table.setRowCount(0)
            for material in materials:
                self._append_material(material)
        if self.table.rowCount():
            self.table.selectRow(min(1, self.table.rowCount() - 1))
        self._refresh_overlay()

    def _append_material(self, material):
        row = self.table.rowCount()
        self.table.insertRow(row)
        key = QTableWidgetItem(str(material.id))
        key.setFlags(key.flags() & ~Qt.ItemFlag.ItemIsEditable)
        swatch = QTableWidgetItem()
        swatch.setFlags(swatch.flags() & ~Qt.ItemFlag.ItemIsEditable)
        color = QColor(*material.color)
        self._display_swatch(swatch, color)
        for index, item in enumerate((key, QTableWidgetItem(material.name), swatch,
                                       QTableWidgetItem(material.lumerical))):
            self.table.setItem(row, index, item)

    def _add_material(self):
        identifier = self._next_material_id()
        if identifier is None:
            return
        color = self.PALETTE[identifier % len(self.PALETTE)]
        with QSignalBlocker(self.table):
            self._append_material(Material(identifier, f"材料 {identifier}", color))
        self.table.selectRow(self.table.rowCount() - 1)
        self.changed.emit()

    def _next_material_id(self):
        taken = {int(self.table.item(row, 0).text()) for row in range(self.table.rowCount())}
        return next((value for value in range(1, UNKNOWN) if value not in taken), None)

    def _set_air(self):
        row = self.table.currentRow()
        if self.labels is None or row < 0:
            return
        try:
            chosen = self._row_material(row)
            materials = self.materials()
        except ValueError as error:
            self.problem.emit(str(error))
            return
        if chosen.id == 0:
            return
        self._remember("all")
        mapping = {0: chosen.id, chosen.id: 0}
        palette = []
        for material in materials:
            target = mapping.get(material.id, material.id)
            if target == 0:
                palette.append(Material(0, "空气", material.color))
            elif material.id == 0:
                palette.append(Material(target, f"材料 {target}", material.color))
            else:
                palette.append(material)
        self._swap_air_labels(chosen.id, swap=True)
        self.set_materials(tuple(sorted(palette, key=lambda material: material.id)))
        self._refresh_progress()
        self.changed.emit()

    def _clear_air(self):
        if self.labels is None or not (np.any(self.labels == 0) or np.any(self.seeds == 0)):
            return
        identifier = self._next_material_id()
        if identifier is None:
            return
        try:
            materials = self.materials()
        except ValueError as error:
            self.problem.emit(str(error))
            return
        self._remember("all")
        color = next(material.color for material in materials if material.id == 0)
        self._swap_air_labels(identifier, swap=False)
        self.set_materials(materials + (Material(identifier, f"材料 {identifier}", color),))
        self._refresh_progress()
        self.changed.emit()

    def _swap_air_labels(self, identifier, *, swap):
        for grid in (self.labels, self.seeds):
            former_air = grid == 0
            if swap:
                grid[grid == identifier] = 0
            grid[former_air] = identifier

    def _remove_material(self):
        row = self.table.currentRow()
        if row < 0 or int(self.table.item(row, 0).text()) == 0:
            return
        identifier = int(self.table.item(row, 0).text())
        if self.labels is not None and (np.any(self.labels == identifier) or np.any(self.seeds == identifier)):
            self.problem.emit("此 ID 仍用于标签或种子。请先擦除相应区域。")
            return
        self.table.removeRow(row)
        self._history.clear()
        self.changed.emit()

    @staticmethod
    def _display_swatch(item, color):
        sample = QPixmap(18, 12)
        sample.fill(color)
        item.setBackground(color)
        item.setIcon(QIcon(sample))
        item.setToolTip(color.name())

    def _choose_color(self, row, column):
        if column == 2:
            color = QColorDialog.getColor(self.table.item(row, 2).background().color(), self, "材料取样色")
            if color.isValid():
                self._set_material_color(row, color)

    def _set_material_color(self, row, color):
        with QSignalBlocker(self.table):
            self._display_swatch(self.table.item(row, 2), color)
        self._materials_changed()

    def _materials_changed(self):
        self._refresh_overlay()
        self.changed.emit()

    def set_data(self, image, labels, *, reset_registration=True):
        if image is not None and labels is not None and image.shape[:2] != labels.shape:
            raise ValueError("TEM 图像和掩膜像素尺寸必须一致。")
        self.image = image
        self.labels = labels.copy() if labels is not None else None
        if self.labels is None and image is not None:
            self.labels = np.full(image.shape[:2], UNKNOWN, dtype=np.uint16)
        self.seeds = (np.full_like(self.labels, UNKNOWN) if self.labels is not None else None)
        self._history.clear()
        self._scale_points.clear()
        if reset_registration:
            self.scale_ready = self.anchor_ready = False
            self._scale_axes.clear()
            set_values(self.pixel_nm, (1, 1))
            set_values(self.anchor_px, (0, 0))
            with QSignalBlocker(self.flip_x):
                self.flip_x.setChecked(False)
            self.scale_axis.setCurrentIndex(0)
            self.correction_toggle.setChecked(False)
            self.advanced_toggle.setChecked(False)
            if labels is None:
                self.set_materials(self._default_materials())
        if image is not None:
            self.canvas.set_image(image)
        else:
            self.canvas.clear_image()
        self._select_mode("inspect")
        self._refresh_overlay()
        self._markers()
        self._refresh_progress()

    def set_project(self, project, image, labels):
        self.set_materials(project.materials)
        self.set_data(image, labels)
        set_values(self.pixel_nm, project.pixel_nm)
        set_values(self.anchor_px, project.tem_anchor_px)
        with QSignalBlocker(self.flip_x):
            self.flip_x.setChecked(project.flip_x)
        self.scale_ready = self.anchor_ready = True
        self._scale_axes = {"x", "z"}
        self._markers()
        self._refresh_progress()

    def _toggle_correction(self, visible):
        self.correction.setVisible(visible)
        self.correction_toggle.setArrowType(Qt.ArrowType.DownArrow if visible else Qt.ArrowType.RightArrow)
        if visible and self.mode.currentData() == "inspect":
            self._select_mode("paint")
        elif not visible and self.mode.currentData() not in {"inspect", "anchor", "scale"}:
            self._select_mode("inspect")
        self._refresh_progress()

    def _toggle_advanced(self, visible):
        self.advanced.setVisible(visible)
        self.advanced_toggle.setArrowType(Qt.ArrowType.DownArrow if visible else Qt.ArrowType.RightArrow)
        self.table.setColumnHidden(0, not visible)
        self.table.setColumnHidden(3, not visible)

    def _select_mode(self, key):
        index = self.mode.findData(key)
        if index == self.mode.currentIndex():
            self._mode_changed()
        else:
            self.mode.setCurrentIndex(index)

    def _mode_changed(self):
        key = self.mode.currentData()
        self.canvas.painting = key in {"paint", "erase", "seed", "clear_seed"}
        self._scale_points.clear()
        cues = {
            "inspect": "滚轮缩放 · 中键平移",
            "paint": "先选材料，再在图中涂抹。",
            "erase": "涂抹要标为未知的区域。",
            "seed": "每种材料内部画几笔，薄膜放大后沿膜内画，再点「按种子分区」。",
            "clear_seed": "涂抹需要删除的种子。",
            "sample": "选中材料，再点图像内对应颜色。",
            "scale": "在图像内点击比例尺的第一个端点。",
            "anchor": "选一个可在 GDS 切线上对应的位置。此点的截面高度设为零。",
        }
        self._show_cue(cues[key])
        self._markers()
        self._refresh_overlay()

    def _show_cue(self, text):
        self._cue = text
        self.caption.setText(text)

    def _refresh_progress(self):
        if self.labels is None:
            self.segmentation_ready = False
        else:
            ids, counts = np.unique(self.labels, return_counts=True)
            solids = ids[(ids != 0) & (ids != UNKNOWN)]
            self.segmentation_ready = bool(len(solids))
            if self.segmentation_ready:
                total = len(ids) - int(UNKNOWN in ids)
                unknown = counts[-1] if ids[-1] == UNKNOWN else 0
                state = f"已标注 {total} 类材料。双击名称可修改。"
                if unknown:
                    state += f" {unknown / self.labels.size:.1%} 像素未标注。"
                self.segmentation_state.setText(state)
            else:
                self.segmentation_state.setText("彩色分区图可一键识别。灰度图可用种子修正。")
        self.table.setVisible(self.segmentation_ready or self.correction_toggle.isChecked())
        self.auto_color.setEnabled(self.image is not None)
        self.scale_button.setEnabled(self.labels is not None)
        self.anchor_button.setEnabled(self.labels is not None)
        sx, sz = get_values(self.pixel_nm)
        if self.scale_ready:
            text = f"已标定 · {sx:.5g} nm/px" if sx == sz else f"已标定 · 横向 {sx:.5g} / 竖向 {sz:.5g} nm/px"
        else:
            text = "未标定"
        self.scale_state.setText(text)
        self.anchor_state.setText("已选对应点" if self.anchor_ready else "未选点")

    def _remember(self, target=None):
        if self.labels is None:
            return
        if target is None:
            target = "seeds" if self.mode.currentData() in {"seed", "clear_seed"} else "labels"
        if target == "all":
            self._history.append((target, (self.labels.copy(), self.seeds.copy(), self.materials())))
        else:
            self._history.append((target, getattr(self, target).copy()))
        count = min(20, max(1, 40_000_000 // self.labels.nbytes))
        del self._history[:-count]

    def _undo(self):
        if self._history:
            target, data = self._history.pop()
            if target == "all":
                self.labels, self.seeds, materials = data
                self.set_materials(materials)
            else:
                setattr(self, target, data)
            self._refresh_overlay()
            self._refresh_progress()
            self.changed.emit()

    def _finish_stroke(self):
        self._refresh_progress()
        self.changed.emit()

    def _brush(self, x0, y0, x1, y1):
        mode = self.mode.currentData()
        row = self.table.currentRow()
        erasing = mode in {"erase", "clear_seed"}
        if self.labels is None or (row < 0 and not erasing):
            return
        chosen = UNKNOWN if erasing else int(self.table.item(row, 0).text())
        data = self.seeds if mode in {"clear_seed", "seed"} else self.labels
        cv2.line(data, (x0, y0), (x1, y1), chosen, thickness=self.brush_size.value())
        self._refresh_overlay()

    def _image_click(self, x, y):
        key = self.mode.currentData()
        if key == "sample" and self.image is not None and self.table.currentRow() >= 0:
            self._set_material_color(self.table.currentRow(), QColor(*(int(v) for v in self.image[y, x])))
        if key == "anchor":
            set_values(self.anchor_px, (x, y))
            self._confirm_anchor()
        if key == "scale":
            self._scale_points.append((x, y))
            self._markers()
            if len(self._scale_points) == 2:
                self._calibrate()
            else:
                self._show_cue("点击比例尺的第二个端点。")

    def _confirm_anchor(self):
        if self.labels is None:
            return
        x, y = get_values(self.anchor_px)
        height, width = self.labels.shape
        if not (-0.5 <= x <= width - 0.5 and -0.5 <= y <= height - 0.5):
            self.problem.emit("锚点应在当前图像范围内。")
            return
        self.anchor_ready = True
        self._select_mode("inspect")
        self._refresh_progress()
        self.changed.emit()

    def _confirm_scale(self):
        if self.labels is not None:
            self._scale_axes = {"x", "z"}
            self.scale_ready = True
            self._refresh_progress()
            self.changed.emit()

    def _manual_calibration_edited(self, *, scale):
        if scale:
            self.scale_ready = False
            self._scale_axes.clear()
        else:
            self.anchor_ready = False
            self._markers()
        self._refresh_progress()
        self.changed.emit()

    def _calibrate(self):
        (x0, y0), (x1, y1) = self._scale_points
        axis = self.scale_axis.currentData()
        distance = {"x": abs(x1 - x0), "z": abs(y1 - y0),
                    "isotropic": np.hypot(x1 - x0, y1 - y0)}[axis]
        self._scale_points.clear()
        if distance == 0:
            self.problem.emit("请选择在当前标定轴方向上分开的两点。")
            self._markers()
            self._show_cue("重新点击比例尺的第一个端点。")
            return
        physical, ok = QInputDialog.getDouble(self, "标定 TEM", "标尺长度 (nm)", 100, 0.0001, 1e9, 4)
        if ok:
            sx, sz = get_values(self.pixel_nm)
            step = physical / distance
            set_values(self.pixel_nm, (sx if axis == "z" else step, sz if axis == "x" else step))
            self._scale_axes.update({"x", "z"} if axis == "isotropic" else {axis})
            self.scale_ready = len(self._scale_axes) == 2
            self._select_mode("inspect")
            self._refresh_progress()
            self.changed.emit()
        else:
            self._show_cue("尚未修改比例尺。点击图中两个比例尺端点可重试。")
        self._markers()

    def _markers(self):
        if self.labels is None:
            self.canvas.set_markers([])
            return
        x, y = get_values(self.anchor_px)
        x, y = x + 0.5, y + 0.5
        markers = [((x - 8, y), (x + 8, y)), ((x, y - 8), (x, y + 8))] if self.anchor_ready else []
        if len(self._scale_points) == 2:
            start, end = self._scale_points
            markers.append((start, end))
        elif self._scale_points:
            px, py = self._scale_points[0]
            markers.append(((px - 5, py - 5), (px + 5, py + 5)))
        self.canvas.set_markers(markers)

    def _position(self, x, y):
        if self.mode.currentData() != "inspect" or self.labels is None:
            return
        value = int(self.labels[y, x])
        name = next((self.table.item(row, 1).text() for row in range(self.table.rowCount())
                     if int(self.table.item(row, 0).text()) == value), "未标注")
        self.caption.setText(f"{self._cue}    当前区域 {name}")

    def _refresh_overlay(self):
        if self.labels is None:
            return
        valid = {}
        for row in range(self.table.rowCount()):
            identifier = self.table.item(row, 0)
            swatch = self.table.item(row, 2)
            if identifier is not None and swatch is not None:
                valid[int(identifier.text())] = swatch.background().color().getRgb()[:3]
        data = self.seeds if self.mode.currentData() in {"seed", "clear_seed"} else self.labels
        rgb = label_colors(data, valid)
        if self.image is None:
            self.canvas.set_image(label_colors(self.labels, valid), fit=False)
        alpha = np.where(data == UNKNOWN, 0, 255).astype(np.uint8)
        self.canvas.set_overlay(np.dstack((rgb, alpha)))

    def _replace_labels(self, callback):
        if self.image is None:
            self.problem.emit("请先载入 TEM 图像。")
            return
        try:
            result = callback()
        except (ValueError, cv2.error) as error:
            self.problem.emit(str(error))
            return
        self._remember("labels")
        self.labels = result
        self._select_mode("inspect")
        self._refresh_overlay()
        self._refresh_progress()
        missing = np.count_nonzero(self.labels == UNKNOWN)
        self.status.emit(f"分区完成。剩余未知像素 {missing:,}。")
        self.changed.emit()

    def _auto_colors(self):
        if self.image is None:
            return
        pixels = self.image.reshape(-1, 3)
        stride = max(1, (len(pixels) + 999_999) // 1_000_000)
        colors, counts = np.unique(pixels[::stride], axis=0, return_counts=True)
        limit = 24
        frequent = np.argsort(-counts, kind="stable")[:limit]
        if counts[frequent].sum() / counts.sum() < 0.98:
            self._show_cue("图像有连续色调，请用「修正分区」中的灰度种子，或先取样材料颜色。")
            self.status.emit(self._cue)
            self.correction_toggle.setChecked(True)
            self._select_mode("seed")
            return
        palette = [tuple(int(channel) for channel in colors[index]) for index in frequent]
        try:
            previous = {material.color: material for material in self.materials()}
            prior_air = next((material.color for material in previous.values() if material.id == 0), None)
            has_air = np.any(self.labels == 0)
            existing_air = self.segmentation_ready and has_air and prior_air in palette
            if len(palette) == 1 or (self.segmentation_ready and not has_air):
                air = None
            elif existing_air:
                air = prior_air
            else:
                # The topmost border is the initial air guess in a top-to-bottom TEM image.
                top_colors, top_counts = np.unique(self.image[0], axis=0, return_counts=True)
                air = next((tuple(int(v) for v in top_colors[index])
                            for index in np.argsort(-top_counts, kind="stable")
                            if tuple(top_colors[index]) in palette), palette[0])
            materials = [Material(0, "空气", air if air is not None else self.PALETTE[0])]
            retained_ids = {material.id for color, material in previous.items()
                            if color in palette and color != air}
            available_ids = (index for index in range(1, UNKNOWN) if index not in retained_ids)
            for color in palette:
                if color == air:
                    continue
                material = previous.get(color)
                if material is not None and material.id == 0:
                    material = None
                if material is None:
                    identifier = next(available_ids)
                    material = Material(identifier, f"材料 {identifier}", color)
                materials.append(material)
            result = colors_to_labels(self.image, tuple(materials if air is not None else materials[1:]),
                                      self.tolerance.value())
            self._remember("all")
        except (ValueError, cv2.error) as error:
            self.problem.emit(str(error))
            return
        self.labels = result
        self.seeds.fill(UNKNOWN)
        self.set_materials(tuple(materials))
        self._select_mode("inspect")
        self._refresh_progress()
        message = "已识别彩色区域。检查材料名称后，继续标定比例尺。"
        if air is not None and not existing_air:
            message = "已识别彩色区域。顶边主色暂设为空气，可在「修正分区」更改。"
        self._show_cue(message)
        self.status.emit(message)
        self.changed.emit()

    def _by_color(self):
        def classify():
            materials = self.materials()
            if self.segmentation_ready and not np.any(self.labels == 0):
                materials = tuple(material for material in materials if material.id != 0)
            return colors_to_labels(self.image, materials, self.tolerance.value())

        self._replace_labels(classify)

    def _by_seeds(self):
        self._replace_labels(lambda: seeds_to_labels(self.image, self.seeds))
