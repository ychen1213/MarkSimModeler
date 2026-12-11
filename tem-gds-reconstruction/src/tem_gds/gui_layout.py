"""Graphical one-period and TEM cut registration for the desktop workflow."""

from pathlib import Path

import gdstk
import numpy as np
from PySide6.QtCore import QSignalBlocker, Qt, Signal
from PySide6.QtGui import QColor, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout, QLineEdit, QScrollArea,
    QToolButton, QVBoxLayout, QWidget,
)

from .auto_registration import detect_period, suggest_bf_cut, suggest_cut
from .geometry import _cut_interval, list_layout, load_layout
from .gui_canvas import LayoutCanvas, outline_pen
from .gui_edit import controls_button, field_row, get_values, label, number, set_values


class RegistrationEditor(QWidget):
    changed = Signal()
    problem = Signal(str)
    open_gds = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.path = None
        self.period_ready = False
        self.cut_ready = False
        self.tem_span_nm = None
        self._tem_profile = None
        self._tem_materials = ()
        self._period_roi_nm = None
        self._roi_item = None
        self._polygons = []
        self._spacing_manual = False
        self._cells = {}
        self._action = None
        self._first = None
        self._cursor = None
        self._instruction = None
        self._preview_available = False

        self.canvas = LayoutCanvas()
        self.canvas.setToolTip("滚轮缩放，中键拖动版图。按 Esc 取消点选。")
        self.canvas.clicked.connect(self._point)
        self.canvas.position_changed.connect(self._position)
        self.caption = label("")
        self.cell = QComboBox()
        self.layer = QComboBox()
        self.cell.currentIndexChanged.connect(self._select_cell)
        self.layer.currentIndexChanged.connect(self._select_layer)
        self.cell_choice = field_row((label("版图单元"), self.cell))
        self.layer_choice = field_row((label("图层 / 数据类型"), self.layer))
        self.structure_type = QComboBox()
        self.structure_type.addItem("通用结构", "general")
        self.structure_type.addItem("分段 BF mark", "segmented_bf")
        self.structure_type.setToolTip("选用分段 BF mark 时，条纹方向按长硅条纹方向定义。")
        self.bf_stripe_axis = QComboBox()
        self.bf_stripe_axis.addItem("条纹沿 X", "x")
        self.bf_stripe_axis.addItem("条纹沿 Y", "y")
        self.bf_stripe_axis.setCurrentIndex(1)
        self.bf_stripe_axis.setToolTip("选择单胞局部坐标中长硅条纹延伸的轴。")
        self.bf_mask_polarity = QComboBox()
        self.bf_mask_polarity.addItem("保留的硅", "silicon")
        self.bf_mask_polarity.addItem("刻蚀的沟槽", "trench")
        self.bf_roi_button = controls_button("圈定检测范围…", lambda: self._begin("roi"))
        self.bf_roi_button.setToolTip("可在同一版图层里圈出需要检测的 BF 臂，排除范围外的图形。")
        self.bf_roi_clear = controls_button("清除检测范围", self._clear_detection_range)
        self.bf_controls = field_row((self.bf_stripe_axis, label("GDS 图形表示"), self.bf_mask_polarity,
                                      self.bf_roi_button, self.bf_roi_clear))

        sources = QHBoxLayout()
        sources.addWidget(controls_button("打开 GDS…", self.open_gds.emit))
        sources.addWidget(self.cell_choice)
        sources.addWidget(self.layer_choice)
        sources.addWidget(field_row((label("结构"), self.structure_type)))
        sources.addStretch()
        self.fit_button = controls_button("适应视图", self.canvas.fit_content)
        sources.addWidget(self.fit_button)

        self.period_button = controls_button("圈出一个周期", lambda: self._begin("period"))
        self.auto_period = controls_button("检测周期…", self._offer_period)
        self.exact_size = controls_button("精确填写周期…", self._edit_period_size)
        self.cut_button = controls_button("标出 TEM 切线", lambda: self._begin("cut"))
        self.auto_cut = controls_button("建议 TEM 切线…", self._offer_cut)
        self.move_button = controls_button("移动起点", lambda: self._begin("move"))
        self.exact_cut = controls_button("调整切线坐标…", self._edit_cut)
        self.cancel_button = controls_button("取消点选", self._cancel)
        actions = QHBoxLayout()
        for button in (self.auto_period, self.period_button, self.exact_size, self.auto_cut, self.cut_button,
                       self.move_button, self.exact_cut, self.cancel_button):
            actions.addWidget(button)
        actions.addStretch()
        self.escape = QShortcut(QKeySequence(Qt.Key.Key_Escape), self)
        self.escape.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.escape.activated.connect(self._cancel)

        self.advanced = self._advanced_panel()
        self.advanced_toggle = QToolButton()
        self.advanced_toggle.setText("高级设置")
        self.advanced_toggle.setCheckable(True)
        self.advanced_toggle.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.advanced_toggle.setArrowType(Qt.ArrowType.RightArrow)
        self.advanced_toggle.toggled.connect(self._toggle_advanced)

        layout = QVBoxLayout(self)
        layout.addLayout(sources)
        layout.addWidget(self.bf_controls, alignment=Qt.AlignmentFlag.AlignLeft)
        layout.addLayout(actions)
        layout.addWidget(self.caption)
        layout.addWidget(self.canvas, 1)
        layout.addWidget(self.advanced_toggle, alignment=Qt.AlignmentFlag.AlignLeft)
        layout.addWidget(self.advanced)
        for option in (self.structure_type, self.bf_stripe_axis, self.bf_mask_polarity):
            option.currentIndexChanged.connect(self._profile_edited)
        self._refresh()

    def _advanced_panel(self):
        panel = QWidget()
        form = QFormLayout(panel)
        self.origin_nm = (number(decimals=6), number(decimals=6))
        self.period_nm = (number(1000, 0.0001, decimals=6), number(1000, 0.0001, decimals=6))
        self.angle_deg = number(decimals=6)
        self.rotated_selection = QCheckBox("按设定转角圈选周期")
        form.addRow("版图原点 X / Y（nm）", field_row(self.origin_nm))
        form.addRow("周期边长 X / Y（nm）", field_row(self.period_nm))
        form.addRow("单胞逆时针转角（°）", self.angle_deg)
        form.addRow(self.rotated_selection, controls_button("采用数字周期", self._confirm_period))

        self.cut_anchor_nm = (number(decimals=6), number(decimals=6))
        self.cut_direction = (number(1, decimals=10), number(0, decimals=10))
        form.addRow("局部切线起点 X / Y（nm）", field_row(self.cut_anchor_nm))
        form.addRow("局部切线方向 X / Y", field_row(self.cut_direction))
        self.reference_preview = QCheckBox("显示正交参考线")
        self.reference_preview.toggled.connect(self._guides)
        form.addRow(self.reference_preview, controls_button("采用数字切线", self._confirm_cut))

        self.spacing_nm = tuple(number(10, 0.0001, decimals=6) for _ in range(3))
        self.band_enabled = QCheckBox("限定标记的 Z 区间")
        self.depth_band_nm = (number(-150, decimals=6), number(0, decimals=6))
        self.radius_enabled = QCheckBox("指定截面修正范围")
        self.radius = number(100, 0.0001, decimals=6)
        self.film_enabled = QCheckBox("指定膜厚参考位置")
        self.film_reference_nm = (number(decimals=6), number(decimals=6))
        self.film_pick = controls_button("在版图上标出膜厚参考位置", lambda: self._begin("film"))
        self.fallback = QLineEdit()
        self.fallback.setPlaceholderText("例如 4=0, 7=1")
        self.fallback.setToolTip("目标 GDS 边索引=实测剖面索引，索引从 0 开始。")
        form.addRow("体素步长 X / Y / Z（nm）", field_row(self.spacing_nm))
        form.addRow(self.band_enabled, field_row(self.depth_band_nm))
        form.addRow(self.radius_enabled, self.radius)
        form.addRow(self.film_enabled, field_row(self.film_reference_nm))
        form.addRow(self.film_pick)
        form.addRow("边缘剖面映射", self.fallback)

        for field in (self.origin_nm + self.period_nm + (self.angle_deg,)
                      + self.cut_anchor_nm + self.cut_direction + self.film_reference_nm):
            field.valueChanged.connect(self._coordinate_edited)
        for field in self.spacing_nm:
            field.valueChanged.connect(self._mark_manual_spacing)
        for field in self.depth_band_nm + (self.radius,):
            field.valueChanged.connect(lambda _: self.changed.emit())
        for checkbox in (self.band_enabled, self.radius_enabled):
            checkbox.toggled.connect(lambda _: self.changed.emit())
        self.film_enabled.toggled.connect(self._coordinate_edited)
        self.fallback.textEdited.connect(lambda _: self.changed.emit())

        scroll = QScrollArea()
        scroll.setWidget(panel)
        scroll.setWidgetResizable(True)
        scroll.setMinimumHeight(170)
        scroll.setMaximumHeight(255)
        scroll.setVisible(False)
        return scroll

    def _toggle_advanced(self, expanded):
        self.advanced.setVisible(expanded)
        self.advanced_toggle.setArrowType(Qt.ArrowType.DownArrow if expanded else Qt.ArrowType.RightArrow)

    @staticmethod
    def _rotation(angle):
        angle = np.deg2rad(angle)
        cos, sin = np.cos(angle), np.sin(angle)
        return np.array([[cos, -sin], [sin, cos]])

    def _local(self, world):
        return self._rotation(self.angle_deg.value()).T @ (np.asarray(world) - get_values(self.origin_nm))

    def _world(self, local):
        return self._rotation(self.angle_deg.value()) @ np.asarray(local) + get_values(self.origin_nm)

    def _valid_cut(self, anchor=None, direction=None):
        anchor = np.asarray(get_values(self.cut_anchor_nm) if anchor is None else anchor)
        direction = np.asarray(get_values(self.cut_direction) if direction is None else direction)
        norm = np.linalg.norm(direction)
        if norm <= 1e-8:
            return False
        try:
            _cut_interval(anchor, direction / norm, np.asarray(get_values(self.period_nm)))
        except ValueError:
            return False
        return True

    def _coordinate_edited(self, *_):
        if self.cut_ready and not self._valid_cut():
            self.cut_ready = False
        self._refresh()
        self.changed.emit()

    def _set_instruction(self, text):
        self._instruction = text
        self._refresh()

    def _is_bf(self):
        return self.structure_type.currentData() == "segmented_bf"

    def _profile_edited(self):
        if self._action == "roi" and not self._is_bf():
            self._cancel()
        self._instruction = None
        self._refresh()
        self.changed.emit()

    def _bf_period_caption(self, period):
        along = 0 if self.bf_stripe_axis.currentData() == "x" else 1
        axes = ("X", "Y")
        return f"主周期沿 {axes[1 - along]} 为 {period[1 - along]:.7g} nm，分段周期沿 {axes[along]} 为 {period[along]:.7g} nm。"

    def _mark_manual_spacing(self, _):
        self._spacing_manual = True
        self.changed.emit()

    def set_tem_profile(self, labels, pixel_nm=None, tem_anchor_px=None, flip_x=False, *, materials=None):
        """Receive the already calibrated section solely for proposals and new defaults."""
        self._tem_profile = None if labels is None else (labels, pixel_nm, tem_anchor_px, flip_x)
        self._tem_materials = tuple(materials) if materials is not None else ()
        self._suggest_spacing()
        self._refresh()

    def _suggest_spacing(self):
        if self._spacing_manual or self._tem_profile is None or not self.period_ready:
            return
        labels, (sx, sz), _, _ = self._tem_profile
        periods = np.asarray(get_values(self.period_nm))
        horizontal = np.maximum(sx, periods / 512)
        estimate = np.prod(np.ceil(periods / horizontal)) * labels.shape[0]
        if estimate > 6_000_000:
            horizontal *= np.sqrt(estimate / 6_000_000)
        set_values(self.spacing_nm, (*horizontal, sz))

    def _begin(self, action):
        if not self._preview_available or (action not in {"period", "roi"} and not self.period_ready):
            return
        self._action, self._first, self._cursor = action, None, None
        self._instruction = None
        self._refresh()
        self.canvas.setFocus()

    def _cancel(self):
        self._action = self._first = self._cursor = self._instruction = None
        self._refresh()

    def _clear_detection_range(self):
        self._period_roi_nm = None
        self._cancel()

    def _finish(self):
        self._cancel()
        self.changed.emit()

    def _edit_period_size(self):
        dialog = QDialog(self)
        dialog.setWindowTitle("周期尺寸")
        form = QFormLayout(dialog)
        offsets = tuple(number(value, minimum=0.0001) for value in get_values(self.period_nm))
        for axis, field in zip(("X", "Y"), offsets, strict=True):
            form.addRow(f"{axis} 周期 (nm)", field)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("应用")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            set_values(self.period_nm, get_values(offsets))
            self._confirm_period()

    @staticmethod
    def _dialog_buttons(form, dialog):
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("应用")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)
        return buttons.button(QDialogButtonBox.StandardButton.Ok)

    def _offer_period(self):
        descriptor = self.layer.currentData()
        if self.path is None or descriptor is None:
            return
        roi = self._period_roi_nm if self._is_bf() else None
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            detection = detect_period(self.path, self.cell.currentText(), *descriptor, roi_nm=roi)
        except (ValueError, OSError, RuntimeError) as error:
            self._set_instruction(str(error))
            return
        finally:
            QApplication.restoreOverrideCursor()
        if not detection.candidates:
            self._set_instruction(detection.message)
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("检测版图周期")
        dialog.setMinimumWidth(430)
        form = QFormLayout(dialog)
        form.addRow(label(detection.message))
        if roi is not None:
            form.addRow(label("候选周期已在绿色虚线圈出的检测范围内验证。"))
        choices = QComboBox()
        for candidate in detection.candidates:
            x, y = candidate.period_nm
            choices.addItem(f"{x:.7g} × {y:.7g} nm · {candidate.angle_deg:.4g}° · 吻合 {candidate.confidence:.1%}")
        form.addRow("周期候选", choices)
        detail = label("")
        form.addRow(detail)

        def update(index):
            candidate = detection.candidates[index]
            x, y = candidate.origin_nm
            rx, ry = candidate.repetitions
            evidence = "GDS 重复单元" if candidate.method == "hierarchy" else "展平图形平移"
            text = f"{evidence} · 可见约 {rx} × {ry} 次重复 · 建议原点 ({x:.7g}, {y:.7g}) nm"
            if self._is_bf():
                text += "\n" + self._bf_period_caption(candidate.period_nm)
            detail.setText(text)

        choices.currentIndexChanged.connect(update)
        update(0)
        self._dialog_buttons(form, dialog)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            candidate = detection.candidates[choices.currentIndex()]
            self._apply_period(candidate.origin_nm, candidate.period_nm, candidate.angle_deg)

    def _cut_suggestions(self, labels, pixel_nm, tem_anchor_px, flip, direction):
        parameters = dict(
            origin_nm=get_values(self.origin_nm), period_nm=get_values(self.period_nm),
            angle_deg=self.angle_deg.value(), pixel_nm=pixel_nm, tem_anchor_px=tem_anchor_px, flip_x=flip,
            direction_hint=None if direction == "bf_transverse" else direction,
            anchor_hint_nm=get_values(self.cut_anchor_nm) if self.cut_ready else None,
        )
        if self._is_bf():
            return suggest_bf_cut(self._polygons, labels, materials=self._tem_materials,
                                  bf_stripe_axis=self.bf_stripe_axis.currentData(),
                                  bf_mask_polarity=self.bf_mask_polarity.currentData(), **parameters)
        return suggest_cut(self._polygons, labels, **parameters)

    def _offer_cut(self):
        if self._tem_profile is None or not self.period_ready:
            return
        labels, pixel_nm, tem_anchor_px, flip = self._tem_profile
        bf_mode = self._is_bf()
        dialog = QDialog(self)
        dialog.setWindowTitle("建议 TEM 切线")
        dialog.setMinimumWidth(475)
        form = QFormLayout(dialog)
        hint = QComboBox()
        if bf_mode:
            along_x = self.bf_stripe_axis.currentData() == "x"
            hint.addItem(f"垂直条纹（±{'Y' if along_x else 'X'}，推荐）", "bf_transverse")
        else:
            hint.addItem("比较 X 和 Y 方向", None)
        for name, direction in (("沿 +X", (1, 0)), ("沿 −X", (-1, 0)), ("沿 +Y", (0, 1)), ("沿 −Y", (0, -1))):
            hint.addItem(name, direction)
        cut_direction = np.asarray(get_values(self.cut_direction))
        angle = number(float(np.rad2deg(np.arctan2(cut_direction[1], cut_direction[0]))), -360, 360, 5)
        hint.addItem("使用指定角度", "angle")
        if not bf_mode and self.cut_ready and min(abs(cut_direction)) > 1e-6:
            hint.setCurrentIndex(hint.findData("angle"))
        angle.setVisible(False)
        hint_row = field_row((hint, angle))
        form.addRow("方向提示", hint_row)
        guidance = label("")
        form.addRow(guidance)
        choices = QComboBox()
        form.addRow("切线候选", choices)
        anchor = number(decimals=6), number(decimals=6)
        form.addRow("局部起点 X / Y（nm）", field_row(anchor))
        detail = label("")
        form.addRow(detail)
        apply = self._dialog_buttons(form, dialog)
        candidates = ()

        def load_choice(index):
            if not 0 <= index < len(candidates):
                detail.clear()
                return
            candidate = candidates[index]
            set_values(anchor, candidate.cut_anchor_nm)
            interval = candidate.offset_range_nm
            equivalent = candidate.equivalent_offset_ranges_nm
            if interval is not None and (len(equivalent) > 1 or interval[1] - interval[0] > pixel_nm[0] * 2):
                along = int(abs(candidate.cut_direction[1]) > 0.5)
                ranges = "、".join(f"{low:.6g}–{high:.6g}" for low, high in (equivalent or (interval,)))
                detail.setText(f"{'XY'[1 - along]} = {ranges} nm 内的版图剖面相同。可按已知取样位置修改起点。")
            else:
                detail.setText("可直接微调这里的起点，或回到版图中点选。")

        def calculate(*_):
            nonlocal candidates
            direction = hint.currentData()
            use_angle = direction == "angle"
            angle.setVisible(use_angle)
            if use_angle:
                theta = np.deg2rad(angle.value())
                direction = (float(np.cos(theta)), float(np.sin(theta)))
            QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
            try:
                result = self._cut_suggestions(labels, pixel_nm, tem_anchor_px, flip, direction)
                candidates = result.candidates
                guidance.setText(result.message)
            except (ValueError, RuntimeError) as error:
                candidates = ()
                guidance.setText(str(error))
            finally:
                QApplication.restoreOverrideCursor()
            with QSignalBlocker(choices):
                choices.clear()
                for candidate in candidates:
                    x, y = candidate.cut_anchor_nm
                    dx, dy = candidate.cut_direction
                    theta = np.rad2deg(np.arctan2(dy, dx))
                    choices.addItem(f"({x:.6g}, {y:.6g}) nm · {theta:.4g}° · 轮廓相似度 {candidate.score:.1%}")
            apply.setEnabled(bool(candidates))
            load_choice(choices.currentIndex())

        choices.currentIndexChanged.connect(load_choice)
        hint.currentIndexChanged.connect(calculate)
        angle.editingFinished.connect(calculate)
        calculate()
        if dialog.exec() == QDialog.DialogCode.Accepted and choices.currentIndex() >= 0:
            candidate = candidates[choices.currentIndex()]
            self._set_cut(np.asarray(get_values(anchor)), np.asarray(candidate.cut_direction))

    def _edit_cut(self):
        if not self.cut_ready:
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("调整切线坐标")
        form = QFormLayout(dialog)
        fields = tuple(number(value, decimals=6) for value in get_values(self.cut_anchor_nm))
        dx, dy = get_values(self.cut_direction)
        angle = number(float(np.rad2deg(np.arctan2(dy, dx))), -360, 360, 6)
        form.addRow("局部起点 X / Y（nm）", field_row(fields))
        form.addRow("相对局部 +X 方向（°）", angle)
        self._dialog_buttons(form, dialog)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            theta = np.deg2rad(angle.value())
            self._set_cut(np.asarray(get_values(fields)), np.asarray((np.cos(theta), np.sin(theta))))

    def _refresh(self):
        self.cell_choice.setVisible(len(self._cells) > 1)
        self.layer_choice.setVisible(self.layer.count() > 1)
        self.bf_controls.setVisible(self._is_bf())
        self.bf_roi_button.setEnabled(self._preview_available)
        self.bf_roi_clear.setVisible(self._period_roi_nm is not None)
        self.period_button.setEnabled(self._preview_available)
        self.auto_period.setEnabled(self._preview_available)
        self.exact_size.setVisible(self.period_ready and self._action is None)
        self.cut_button.setEnabled(self._preview_available and self.period_ready)
        self.auto_cut.setVisible(self.period_ready and self._tem_profile is not None and self._action is None)
        self.move_button.setVisible(self.cut_ready)
        self.exact_cut.setVisible(self.cut_ready and self._action is None)
        self.film_pick.setEnabled(self._preview_available and self.period_ready)
        self.fit_button.setEnabled(self._preview_available)
        self.cancel_button.setVisible(self._action is not None)
        if self._instruction:
            instruction = self._instruction
        elif self._action == "period":
            instruction = "点击周期矩形的第一个角。" if self._first is None else "点击周期矩形的对角，框选一个完整的 XY 周期。"
        elif self._action == "roi":
            instruction = ("点击检测范围的第一个角。" if self._first is None
                           else "点击对角，圈住目标 BF 臂上的多组重复图形。")
        elif self._action == "cut":
            instruction = ("点击和 TEM 参考点对应的版图位置。" if self._first is None
                           else "点击第二点以指定 TEM 截面的正向。")
        elif self._action == "move":
            instruction = "点击新的起点。切线沿原方向平移。"
        elif self._action == "film":
            instruction = "点击膜厚参考位置。"
        elif not self._preview_available:
            instruction = "打开 GDS 版图后，在图上圈出一个周期。"
        elif not self.period_ready:
            instruction = "可检测重复周期，也可在版图上点两处对角来圈出一个周期。"
        elif not self.cut_ready:
            instruction = "可建议 TEM 切线，或手动点击对应点及截面正向。"
        else:
            instruction = "虚线是周期边界，黄色圆点与 TEM 中选定的点对应。"
        if self._action is None:
            if self.period_ready:
                period = get_values(self.period_nm)
                dimensions = self._bf_period_caption(period) if self._is_bf() else f"周期 {period[0]:g} × {period[1]:g} nm。"
                instruction = dimensions + " " + instruction
            if self._is_bf():
                instruction += " TEM 应横穿长条纹，并在同一高度看到硅与 SOD。"
                if self._period_roi_nm is not None:
                    instruction += " 绿色虚线为检测范围。"
        self.caption.setText(instruction)
        self._guides()

    def _draft_box(self, first, second):
        angle = self.angle_deg.value() if self.rotated_selection.isChecked() else 0
        transform = self._rotation(angle)
        diagonal = transform.T @ (second - first)
        side = np.abs(diagonal)
        origin = first + transform @ np.minimum(diagonal, 0)
        return origin, side, angle, transform

    def _guides(self, *_):
        if not self._preview_available:
            return
        px, py = get_values(self.period_nm)
        box = [self._world(point) for point in ((0, 0), (px, 0), (px, py), (0, py))] if self.period_ready else None
        cut = transverse = dot = None
        if self.cut_ready:
            anchor = np.asarray(get_values(self.cut_anchor_nm))
            direction = np.asarray(get_values(self.cut_direction))
            length = float(np.hypot(px, py))
            direction /= np.linalg.norm(direction)
            low, high = self.tem_span_nm or (-length / 2, length / 2)
            cut = (self._world(anchor + low * direction), self._world(anchor + high * direction))
            dot = self._world(anchor)
            if self.reference_preview.isChecked():
                offset = length / 2 * np.array([-direction[1], direction[0]])
                transverse = self._world(anchor - offset), self._world(anchor + offset)
        if self._first is not None:
            if self._action != "roi":
                dot = self._first
            if self._cursor is not None and self._action == "period":
                origin, (width, height), _, transform = self._draft_box(self._first, self._cursor)
                box = [origin + transform @ point for point in ((0, 0), (width, 0), (width, height), (0, height))]
            elif self._cursor is not None and self._action == "cut":
                cut, transverse = (self._first, self._cursor), None
        reference = self._world(get_values(self.film_reference_nm)) if self.film_enabled.isChecked() else None
        self.canvas.set_guides(box, cut, transverse, dot, reference)
        self._draw_detection_range()

    def _draw_detection_range(self):
        roi = self._period_roi_nm if self._is_bf() else None
        if self._action == "roi" and self._first is not None and self._cursor is not None:
            roi = (*np.minimum(self._first, self._cursor), *np.maximum(self._first, self._cursor))
        if roi is None:
            if self._roi_item is not None:
                self._roi_item.hide()
            return
        xmin, ymin, xmax, ymax = roi
        if self._roi_item is None:
            pen = outline_pen(QColor("#82e7bf"), 1.4)
            pen.setStyle(Qt.PenStyle.DashLine)
            self._roi_item = self.canvas.scene().addRect(xmin, -ymax, xmax - xmin, ymax - ymin, pen)
            self._roi_item.setZValue(1)
        else:
            self._roi_item.setRect(xmin, -ymax, xmax - xmin, ymax - ymin)
            self._roi_item.show()

    def set_tem_span(self, width, anchor_column, nm_per_px, flip):
        if width is None:
            self.tem_span_nm = None
        else:
            sign = -1 if flip else 1
            self.tem_span_nm = tuple(sorted(
                (coordinate - anchor_column) * nm_per_px * sign for coordinate in (-0.5, width - 0.5)
            ))
        self._guides()

    def _position(self, x, y):
        if self._first is not None:
            self._cursor = np.array([x, y])
            self._guides()

    def _set_period(self, first, second):
        origin, sides, angle, _ = self._draft_box(first, second)
        if np.min(sides) < 1e-4:
            self._set_instruction("两个角在周期的 X 和 Y 方向都须有间距，请重选对角。")
            return
        self._apply_period(origin, sides, angle)

    def _apply_period(self, origin, sides, angle):
        old_rotation = self._rotation(self.angle_deg.value())
        rotation = self._rotation(angle)
        old_cut = self._world(get_values(self.cut_anchor_nm))
        old_direction = old_rotation @ get_values(self.cut_direction)
        old_reference = self._world(get_values(self.film_reference_nm))
        set_values(self.origin_nm, origin)
        set_values(self.period_nm, sides)
        set_values((self.angle_deg,), (angle,))
        if self.cut_ready:
            set_values(self.cut_anchor_nm, self._local(old_cut))
            set_values(self.cut_direction, rotation.T @ old_direction)
            self.cut_ready = self._valid_cut()
        if self.film_enabled.isChecked():
            set_values(self.film_reference_nm, self._local(old_reference))
        self.period_ready = True
        self._suggest_spacing()
        self._finish()

    def _set_cut(self, anchor, direction):
        if not self._valid_cut(anchor, direction):
            self._set_instruction("切线须穿过选定周期。请选取不同的点，或取消后重新标记。")
            return
        set_values(self.cut_anchor_nm, anchor)
        set_values(self.cut_direction, direction / np.linalg.norm(direction))
        self.cut_ready = True
        self._finish()

    def _point(self, x, y):
        if not self._preview_available or self._action is None:
            return
        point = np.array([x, y])
        if self._action == "move":
            self._set_cut(self._local(point), np.asarray(get_values(self.cut_direction)))
        elif self._action == "film":
            set_values(self.film_reference_nm, self._local(point))
            with QSignalBlocker(self.film_enabled):
                self.film_enabled.setChecked(True)
            self._finish()
        elif self._first is None:
            self._first, self._cursor, self._instruction = point, None, None
            self._refresh()
        elif self._action == "period":
            self._set_period(self._first, point)
        elif self._action == "roi":
            low, high = np.minimum(self._first, point), np.maximum(self._first, point)
            if np.any(high - low < 1e-4):
                self._set_instruction("检测范围的两个对角须在 X 和 Y 方向均有间距。")
                return
            self._period_roi_nm = tuple(map(float, (*low, *high)))
            self._cancel()
            self._offer_period()
        else:
            anchor = self._local(self._first)
            self._set_cut(anchor, self._local(point) - anchor)

    def _confirm_period(self):
        if not self._preview_available:
            return
        self.period_ready = True
        self.cut_ready = self.cut_ready and self._valid_cut()
        self._suggest_spacing()
        self._finish()

    def _confirm_cut(self):
        if not self.period_ready:
            self._set_instruction("请先圈选一个周期或采用数字周期。")
            return
        self._set_cut(np.asarray(get_values(self.cut_anchor_nm)), np.asarray(get_values(self.cut_direction)))

    def _layers(self, preferred=None):
        entries = self._cells[self.cell.currentText()]
        with QSignalBlocker(self.layer):
            self.layer.clear()
            for layer, datatype in entries:
                self.layer.addItem(f"{layer} / {datatype}", (layer, datatype))
            if preferred is not None:
                self.layer.setCurrentIndex(entries.index(preferred))

    def _select_cell(self):
        if self.cell.currentText() in self._cells:
            self.period_ready = self.cut_ready = False
            self._layers()
            self._select_layer()

    def _select_layer(self):
        descriptor = self.layer.currentData()
        if self.path is None or descriptor is None:
            return
        self._period_roi_nm = self._roi_item = None
        try:
            polygons = load_layout(self.path, self.cell.currentText(), *descriptor)
        except Exception as error:
            self._preview_available = False
            self._polygons = []
            self.period_ready = self.cut_ready = False
            self.canvas.set_polygons([])
            self.problem.emit(str(error))
        else:
            self._preview_available = True
            self._polygons = polygons
            self.canvas.set_polygons(polygons)
        self._finish()

    def set_layout(self, path, cell=None, layer=None, datatype=None):
        path = Path(path)
        cells = {name: layers for name, layers in list_layout(path).items() if layers}
        if not cells:
            raise ValueError("此 GDS 中没有可显示的多边形。")
        library = gdstk.read_gds(str(path))
        roots = sorted(library.top_level(), key=lambda item: (-len(item.references), item.name))
        preferred = next((root.name for root in roots if root.name in cells), next(iter(cells)))
        selected = cell or preferred
        if selected not in cells:
            raise ValueError(f"GDS 中没有包含图形的单元 {selected}。")
        descriptor = (layer, datatype if datatype is not None else 0) if layer is not None else cells[selected][0]
        if descriptor not in cells[selected]:
            raise ValueError(f"GDS 单元 {selected} 无 {descriptor[0]} / {descriptor[1]} 图层。")
        polygons = load_layout(path, selected, *descriptor)
        self.path, self._cells = path, cells
        with QSignalBlocker(self.cell):
            self.cell.clear()
            order = [root.name for root in roots if root.name in cells]
            self.cell.addItems(order + [name for name in cells if name not in order])
            self.cell.setCurrentText(selected)
        self._layers(descriptor)
        set_values(self.origin_nm + (self.angle_deg,), (0, 0, 0))
        set_values(self.period_nm, (1000, 1000))
        set_values(self.cut_anchor_nm + self.cut_direction, (0, 0, 1, 0))
        set_values(self.film_reference_nm, (0, 0))
        with QSignalBlocker(self.film_enabled):
            self.film_enabled.setChecked(False)
        self.fallback.clear()
        self.rotated_selection.setChecked(False)
        self.period_ready = self.cut_ready = False
        self._preview_available = True
        self._polygons = polygons
        self._period_roi_nm = self._roi_item = None
        self.canvas.set_polygons(polygons)
        self._finish()

    def set_project(self, project):
        with QSignalBlocker(self):
            self.set_layout(project.gds_path, project.cell, project.layer, project.datatype)
            for field, value in (
                (self.structure_type, getattr(project, "structure_type", "general")),
                (self.bf_stripe_axis, getattr(project, "bf_stripe_axis", "y")),
                (self.bf_mask_polarity, getattr(project, "bf_mask_polarity", "silicon")),
            ):
                with QSignalBlocker(field):
                    field.setCurrentIndex(field.findData(value))
            for key in ("origin_nm", "period_nm", "cut_anchor_nm", "cut_direction", "spacing_nm"):
                set_values(getattr(self, key), getattr(project, key))
            set_values((self.angle_deg,), (project.angle_deg,))
            self.rotated_selection.setChecked(abs(project.angle_deg) > 1e-8)
            self.band_enabled.setChecked(project.depth_band_nm is not None)
            self.radius_enabled.setChecked(project.profile_radius_nm is not None)
            self.film_enabled.setChecked(project.film_reference_nm is not None)
            if project.depth_band_nm is not None:
                set_values(self.depth_band_nm, project.depth_band_nm)
            if project.profile_radius_nm is not None:
                set_values((self.radius,), (project.profile_radius_nm,))
            if project.film_reference_nm is not None:
                set_values(self.film_reference_nm, project.film_reference_nm)
            self.fallback.setText(", ".join(f"{target}={source}" for target, source in project.fallback_edges.items()))
            self.period_ready = self.cut_ready = True
            self._spacing_manual = True
        self._finish()

    def _edge_overrides(self):
        text = self.fallback.text().strip().replace("，", ",").replace("＝", "=")
        assignments = {}
        if not text:
            return assignments
        try:
            for entry in text.split(","):
                target, source = (int(value.strip()) for value in entry.split("="))
                if min(target, source) < 0 or str(target) in assignments:
                    raise ValueError
                assignments[str(target)] = source
        except ValueError as error:
            raise ValueError("边缘剖面映射需要不重复的非负索引，格式如 4=0, 7=1。") from error
        return assignments

    def values(self):
        layer = self.layer.currentData()
        if self.path is None or layer is None or not self._preview_available:
            raise ValueError("请载入 GDS 并选择有效图层。")
        if not self.period_ready:
            raise ValueError("请在 GDS 版图上圈出一个周期。")
        if not self.cut_ready:
            raise ValueError("请在 GDS 版图上标出 TEM 切线。")
        return dict(
            gds_path=self.path, cell=self.cell.currentText(), layer=layer[0], datatype=layer[1],
            origin_nm=get_values(self.origin_nm), period_nm=get_values(self.period_nm),
            angle_deg=self.angle_deg.value(), cut_anchor_nm=get_values(self.cut_anchor_nm),
            cut_direction=get_values(self.cut_direction), spacing_nm=get_values(self.spacing_nm),
            depth_band_nm=get_values(self.depth_band_nm) if self.band_enabled.isChecked() else None,
            profile_radius_nm=self.radius.value() if self.radius_enabled.isChecked() else None,
            fallback_edges=self._edge_overrides(),
            film_reference_nm=get_values(self.film_reference_nm) if self.film_enabled.isChecked() else None,
            structure_type=self.structure_type.currentData(),
            bf_stripe_axis=self.bf_stripe_axis.currentData(),
            bf_mask_polarity=self.bf_mask_polarity.currentData(),
        )
