"""Section inspection and rotating, material-aware reconstruction preview."""

import json
from dataclasses import replace
from html import escape

import numpy as np
from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg
from matplotlib.figure import Figure
from matplotlib.ticker import MaxNLocator
from mpl_toolkits.mplot3d.art3d import Poly3DCollection
from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QSlider,
    QStackedWidget,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from .export import interface_mesh
from .gui_canvas import ImageCanvas, label_colors
from .project import UNKNOWN, load_mask
from .workflow import bf_section, section


_VIEW_BACKGROUND = "#18242e"
_TEXT_ON_DARK = "#d4e1e8"


class ResultsView(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.grid = None
        self.project = None
        self._mesh = None
        self._palette = {}
        self._comparison_direct = None
        self._slice_mode = None
        self.source_image = None
        self.source_mask = None
        self.summary = QLabel()
        self.summary.setWordWrap(True)
        self.details = QPushButton("质量详情")
        self.details.clicked.connect(self._show_details)

        self.pages = QStackedWidget()
        empty = QLabel("完成配准后，点击「生成 3D」检查截面和模型。")
        empty.setWordWrap(True)
        empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty.setObjectName("resultEmpty")
        self.pages.addWidget(empty)
        result_page = QWidget()
        result_layout = QVBoxLayout(result_page)
        result_layout.setContentsMargins(0, 0, 0, 0)
        header = QHBoxLayout()
        header.addWidget(self.summary, 1)
        header.addWidget(self.details)
        result_layout.addLayout(header)
        self.bf_status = QLabel()
        self.bf_status.setWordWrap(True)
        self.bf_status.setStyleSheet("color: #774e15;")
        self.bf_status.hide()
        result_layout.addWidget(self.bf_status)
        self.tabs = QTabWidget()
        result_layout.addWidget(self.tabs, 1)
        self.pages.addWidget(result_page)

        self.section_image = ImageCanvas()
        self.section_image.set_opacity(0.55)
        self.original_image = ImageCanvas()
        self.original_title = QLabel("TEM 原图（已配准）")
        self.unit_cell = QCheckBox("单胞范围")
        self.unit_cell.setChecked(True)
        self.unit_cell.setToolTip("在单周期宽度和整张 TEM 的宽度之间切换")
        self.coverage = QCheckBox("标出补全区")
        self.coverage.setChecked(True)
        self.provenance_text = QLabel()
        self.provenance_text.setWordWrap(True)
        self.provenance_text.setTextFormat(Qt.TextFormat.RichText)

        comparison = QWidget()
        comparison_box = QVBoxLayout(comparison)
        panes = QHBoxLayout()
        for title, canvas in ((self.original_title, self.original_image),
                              (QLabel("同位置的重建截面"), self.section_image)):
            pane = QVBoxLayout()
            pane.addWidget(title)
            pane.addWidget(canvas, 1)
            panes.addLayout(pane, 1)
        comparison_box.addLayout(panes, 1)
        comparison_controls = QHBoxLayout()
        comparison_controls.addWidget(self.unit_cell)
        comparison_controls.addWidget(self.coverage)
        comparison_controls.addStretch()
        comparison_box.addLayout(comparison_controls)
        comparison_box.addWidget(self.provenance_text)
        self.tabs.addTab(comparison, "原图对照")

        self.slice_image = ImageCanvas()
        self.section_mode = QComboBox()
        self.section_mode.addItem("正交切面", "orthogonal")
        self.section_mode.addItem("水平 XY 切面", "xy")
        self.section_mode.addItem("平行切面", "measured")
        self.section_mode.setAccessibleName("切面方向")
        self.offset = QSlider(Qt.Orientation.Horizontal)
        self.offset.setAccessibleName("移动切面")
        self.offset_text = QLabel()
        self.center = QPushButton("居中")
        self.center.setToolTip("将切面移回初始位置")
        self.slice_note = QLabel()
        self.slice_note.setWordWrap(True)
        section_widget = QWidget()
        section_box = QVBoxLayout(section_widget)
        section_box.addWidget(self.slice_image, 1)
        controls = QHBoxLayout()
        controls.addWidget(self.section_mode)
        controls.addWidget(self.offset, 1)
        controls.addWidget(self.offset_text)
        controls.addWidget(self.center)
        section_box.addLayout(controls)
        section_box.addWidget(self.slice_note)
        self.tabs.addTab(section_widget, "浏览切面")

        self.figure = Figure(layout="constrained", facecolor=_VIEW_BACKGROUND)
        self.figure_canvas = FigureCanvasQTAgg(self.figure)
        self.figure_canvas.setMinimumHeight(250)
        self.material_filter = QComboBox()
        self.material_filter.setAccessibleName("预览材料")
        self.show_air = QCheckBox("显示空气")
        self.legend = QLabel()
        self.legend.setWordWrap(True)
        mesh_widget = QWidget()
        mesh_box = QVBoxLayout(mesh_widget)
        mesh_box.addWidget(self.figure_canvas, 1)
        mesh_controls = QHBoxLayout()
        mesh_controls.addWidget(QLabel("显示材料"))
        mesh_controls.addWidget(self.material_filter)
        mesh_controls.addWidget(self.show_air)
        mesh_controls.addStretch()
        mesh_box.addLayout(mesh_controls)
        mesh_box.addWidget(self.legend)
        self.mesh_note = QLabel("拖动旋转模型。")
        mesh_box.addWidget(self.mesh_note)
        self.tabs.addTab(mesh_widget, "3D 预览")

        self.bf_titles = (QLabel(), QLabel())
        self.bf_images = (ImageCanvas(), ImageCanvas())
        self.bf_empty = QLabel("当前版图未识别到可并排比较的普通条纹和分段相位。")
        self.bf_empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.bf_empty.setWordWrap(True)
        bf_widget = QWidget()
        bf_layout = QVBoxLayout(bf_widget)
        self.bf_panes = QWidget()
        pane_layout = QHBoxLayout(self.bf_panes)
        pane_layout.setContentsMargins(0, 0, 0, 0)
        for title, image in zip(self.bf_titles, self.bf_images, strict=True):
            row = QVBoxLayout()
            title.setWordWrap(True)
            row.addWidget(title)
            row.addWidget(image, 1)
            pane_layout.addLayout(row, 1)
        bf_layout.addWidget(self.bf_panes, 1)
        bf_layout.addWidget(self.bf_empty, 1)
        self.bf_compare_status = QLabel()
        self.bf_compare_status.setWordWrap(True)
        bf_layout.addWidget(self.bf_compare_status)
        self.bf_tab = self.tabs.addTab(bf_widget, "BF 分段对照")
        self.tabs.setTabVisible(self.bf_tab, False)
        self._bf_rendered = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.pages)
        self.tabs.currentChanged.connect(self._refresh_tab)
        self.section_mode.currentIndexChanged.connect(self._reset_offset)
        self.offset.valueChanged.connect(self._show_section)
        self.center.clicked.connect(self._reset_offset)
        self.unit_cell.toggled.connect(self._show_comparison)
        self.coverage.toggled.connect(self._show_completion)
        self.material_filter.currentIndexChanged.connect(self._show_mesh)
        self.show_air.toggled.connect(self._show_mesh)

    def set_result(self, grid, project, source_image=None, source_mask=None):
        self.grid, self.project = grid, project
        self.source_image = source_image
        self.source_mask = source_mask.copy() if source_mask is not None else load_mask(project.mask_path)
        self._mesh = None
        self._comparison_direct = None
        self._slice_mode = None
        self._bf_rendered = False
        z, y, x = grid.labels.shape
        dx, dy, dz = grid.spacing_nm
        self._palette = {material.id: material.color for material in project.materials}
        if project.structure_type == "segmented_bf":
            along = "xy".index(project.bf_stripe_axis)
            periods = (x * dx, y * dy)
            self.summary.setText(f"BF 主条纹周期 {periods[1 - along]:.4g} nm · 沿条纹分段周期 {periods[along]:.4g} nm")
        else:
            self.summary.setText(f"单胞尺寸  {x * dx:.4g} × {y * dy:.4g} × {z * dz:.4g} nm")
        bf = grid.metadata.get("segmented_bf", {})
        bf_problem = project.structure_type == "segmented_bf" and bf.get("status") not in (None, "ready")
        self.bf_status.setVisible(bf_problem)
        self.bf_status.setText(bf.get("message", "") if bf_problem else "")
        with QSignalBlocker(self.material_filter):
            self.material_filter.clear()
            self.material_filter.addItem("所有材料", None)
            for material in project.materials:
                self.material_filter.addItem(material.name, material.id)
        with QSignalBlocker(self.tabs), QSignalBlocker(self.section_mode):
            self.tabs.setTabVisible(self.bf_tab, project.structure_type == "segmented_bf")
            self.tabs.setCurrentIndex(0)
            self.section_mode.setCurrentIndex(0)
        self.pages.setCurrentIndex(1)
        self._reset_offset()
        self._refresh_tab()

    def clear_result(self):
        self.grid = self.project = self._mesh = None
        self._comparison_direct = self._slice_mode = None
        self._bf_rendered = False
        self.source_image = self.source_mask = None
        self.pages.setCurrentIndex(0)
        self.summary.clear()
        self.section_image.clear_image()
        self.original_image.clear_image()
        self.slice_image.clear_image()
        self.figure.clear()
        self.figure_canvas.draw_idle()
        self.material_filter.clear()
        self.legend.clear()
        self.offset_text.clear()
        self.provenance_text.clear()
        self.bf_status.hide()
        for canvas in self.bf_images:
            canvas.clear_image()

    @staticmethod
    def _json_value(value):
        return value.tolist() if isinstance(value, (np.ndarray, np.generic)) else str(value)

    def _refresh_tab(self):
        index = self.tabs.currentIndex()
        if index == 0:
            if self._comparison_direct is None:
                self._show_comparison()
        elif index == 1:
            self._show_section()
        elif index == 2:
            self._show_mesh()
        elif index == self.bf_tab:
            self._show_bf_comparison()

    def _show_bf_comparison(self):
        if self.grid is None or self._bf_rendered:
            return
        phases = self.grid.metadata.get("bf_phase_comparison", [])
        self.bf_empty.setVisible(not phases)
        self.bf_panes.setVisible(bool(phases))
        swatches = []
        names = {"ordinary": "普通条纹位置", "bridge": "硅横桥内", "slot": "切槽内", "segment": "分段位置"}
        axis = self.project.bf_stripe_axis.upper()
        for phase, title, canvas in zip(phases, self.bf_titles, self.bf_images):
            position = phase["coordinate_nm"]
            evidence = "TEM 经过同类位置" if phase["seen_in_tem"] else "由版图和已测轮廓推断"
            title.setText(f"{names[phase['kind']]} · {axis} = {position:.2f} nm · {evidence}")
            s, z, labels = bf_section(self.grid, self.project, position)
            canvas.set_image(label_colors(labels[::-1], self._palette), pixel_spacing=self._section_spacing(s, z))
        if phases:
            caption = "两个位置都沿垂直于条纹的方向切开。"
            segment = self.grid.metadata.get("bf_segment_dimensions")
            if segment:
                caption += (f"　沿条纹节距 {segment['period_nm']:.4g} nm"
                            f" · 分段宽 {segment['width_nm']:.4g} nm")
            for material in self.project.materials:
                if material.id:
                    r, g, b = material.color
                    swatches.append(f'<span style="color:#{r:02x}{g:02x}{b:02x}">■</span> {escape(material.name)}')
            self.bf_compare_status.setText(caption + "<br>" + "　".join(swatches))
        else:
            self.bf_compare_status.clear()
        self._bf_rendered = True

    def _reset_offset(self):
        if self.grid is None:
            return
        with QSignalBlocker(self.offset):
            if self.section_mode.currentData() == "xy":
                self.offset.setRange(0, self.grid.labels.shape[0] - 1)
                self.offset.setValue(self.grid.labels.shape[0] // 2)
            else:
                self.offset.setRange(-100, 100)
                self.offset.setValue(0)
        self._show_section()

    def _show_comparison(self):
        if self.grid is None:
            return
        span = self.grid.metadata.get("cut_interval_nm") if self.unit_cell.isChecked() else None
        s, z, labels = section(self.grid, self.project, span_nm=span, continuous=True)
        spacing = self._section_spacing(s, z)
        self.section_image.set_image(label_colors(labels[::-1], self._palette), pixel_spacing=spacing)
        self._show_original(s, z[::-1], spacing)

    def _section_spacing(self, positions, heights):
        dx, dy, dz = self.grid.spacing_nm
        horizontal = abs(positions[1] - positions[0]) if len(positions) > 1 else min(dx, dy)
        vertical = abs(heights[1] - heights[0]) if len(heights) > 1 else dz
        return horizontal, vertical

    def _show_section(self):
        if self.grid is None or self.tabs.currentIndex() != 1:
            return
        mode, step = self.section_mode.currentData(), self.offset.value()
        if mode == "xy":
            labels = self.grid.labels[step, ::-1, :]
            spacing = self.grid.spacing_nm[:2]
            z = self.grid.origin_nm[2] + (step + 0.5) * self.grid.spacing_nm[2]
            self.offset_text.setText(f"高度 {z:.4g} nm")
            note = "俯视当前高度的材料分布。"
        else:
            offset = step * min(self.project.period_nm) / 200
            span = self.grid.metadata.get("cut_interval_nm") if mode == "measured" else None
            s, z, section_labels = section(self.grid, self.project, mode, offset_nm=offset, span_nm=span, continuous=True)
            labels = section_labels[::-1]
            spacing = self._section_spacing(s, z)
            self.offset_text.setText("原位置" if not offset else f"偏移 {offset:+.4g} nm")
            if mode == "measured" and not offset:
                note = "当前切面与 TEM 位置相同。可在「原图对照」并排查看。"
            else:
                note = "该切面由 TEM 轮廓和 GDS 图案推断。"
        self.slice_note.setText(note)
        self.slice_image.set_image(label_colors(labels, self._palette), pixel_spacing=spacing,
                                   fit=mode != self._slice_mode)
        self._slice_mode = mode

    def _show_original(self, s, z, spacing):
        project = self.project
        anchor_x, anchor_row = project.tem_anchor_px
        sx, sz = project.pixel_nm
        sign = -1 if project.flip_x else 1
        rows = np.floor(anchor_row - z / sz + 0.5).astype(np.intp)
        cols = np.floor(anchor_x + sign * s / sx + 0.5).astype(np.intp)
        height, width = self.source_mask.shape
        valid = ((rows >= 0) & (rows < height))[:, None] & ((cols >= 0) & (cols < width))[None, :]
        indexes = np.ix_(rows.clip(0, height - 1), cols.clip(0, width - 1))
        source = self.source_image if self.source_image is not None else label_colors(self.source_mask, self._palette)
        original = source[indexes].copy()
        original[~valid] = (30, 46, 57)
        self.original_title.setText("TEM 原图（已配准）" if self.source_image is not None else "TEM 标注（已配准）")
        self.original_image.set_image(original, pixel_spacing=spacing)
        self._comparison_direct = valid & (self.source_mask[indexes] != UNKNOWN)
        self._show_completion()

    def _show_completion(self):
        direct = self._comparison_direct
        if direct is None:
            return
        has_completion = not direct.all()
        self.coverage.setEnabled(has_completion)
        show_completion = has_completion and self.coverage.isChecked()
        if show_completion:
            tint = np.zeros((*direct.shape, 4), dtype=np.uint8)
            tint[~direct] = (241, 183, 88, 180)
            self.section_image.set_overlay(tint)
        else:
            self.section_image.set_overlay(None)
        if show_completion:
            status = '<span style="color:#a96415">■</span> 黄色区域由相邻周期或 GDS 模型补全。'
        elif has_completion:
            status = "当前视图含补全区域，勾选「标出补全区」可定位。"
        else:
            status = "当前显示范围有完整的 TEM 标注。"
        self.provenance_text.setText(status)

    def _show_details(self):
        if self.grid is None:
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("重建质量详情")
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.resize(470, 290)
        layout = QVBoxLayout(dialog)
        form = QFormLayout()
        form.addRow("单胞尺寸", QLabel(" × ".join(
            f"{n * d:.4g}" for n, d in zip(self.grid.labels.shape[::-1], self.grid.spacing_nm, strict=True)
        ) + " nm"))
        form.addRow("体素边长", QLabel(" × ".join(f"{d:.4g}" for d in self.grid.spacing_nm) + " nm"))
        metadata = self.grid.metadata
        if self.project.structure_type == "segmented_bf":
            segment = metadata.get("bf_segment_dimensions")
            if segment:
                form.addRow("沿线分段", QLabel(f"宽 {segment['width_nm']:.4g} nm · 节距 {segment['period_nm']:.4g} nm"))
            bands = metadata.get("bf_tem_band_thickness_nm", {})
            if bands:
                thicknesses = QLabel("、".join(
                    f"{material.name} {bands[str(material.id)]:.4g} nm"
                    for material in self.project.materials if str(material.id) in bands
                ))
                thicknesses.setWordWrap(True)
                form.addRow("TEM 连续层厚度", thicknesses)
            step = metadata.get("surface_spacing_target_nm")
            if step is not None:
                form.addRow("连续表面目标采样", QLabel(" × ".join(f"{d:.4g}" for d in step) + " nm"))
        for name, key in (("TEM 直接覆盖", "direct"), ("相邻周期复用", "repeat"), ("模型补全", "inferred")):
            value = metadata.get(f"tem_cut_{key}_fraction")
            if value is not None:
                form.addRow(name, QLabel(f"{value:.1%}"))
        layout.addLayout(form)
        notes = metadata.get("notes")
        if notes:
            message = QLabel("\n".join(map(str, notes)))
            message.setWordWrap(True)
            layout.addWidget(message)
        raw_button = QPushButton("查看原始记录")
        raw_button.setCheckable(True)
        records = QPlainTextEdit()
        records.setReadOnly(True)
        records.setPlainText(json.dumps(metadata, ensure_ascii=False, indent=2, default=self._json_value))
        records.hide()
        raw_button.toggled.connect(records.setVisible)
        layout.addWidget(raw_button, alignment=Qt.AlignmentFlag.AlignLeft)
        layout.addWidget(records, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.button(QDialogButtonBox.StandardButton.Close).setText("关闭")
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        dialog.open()

    def _preview_mesh(self):
        if self._mesh is not None:
            return self._mesh
        if self.grid.score_sampler is not None:
            # Render a smaller mesh sampled from the same continuous field as the export.
            extent = np.array(self.grid.labels.shape[::-1]) * self.grid.spacing_nm
            display_step = tuple(np.maximum(self.grid.surface_spacing_nm, extent / (64, 48, 128)))
            sampled = replace(self.grid, surface_spacing_nm=display_step)
            self._mesh = interface_mesh(sampled)
            self.mesh_note.setText("拖动旋转。预览和导出共用连续材料界面，导出使用更细的采样。")
            return self._mesh
        counts_zyx = self.grid.labels.shape
        sample_counts = [min(n, limit) for n, limit in zip(counts_zyx, (100, 45, 45), strict=True)]
        if sample_counts == list(counts_zyx):
            display_grid = self.grid
        else:
            centers = [np.floor((np.arange(m) + 0.5) * n / m).astype(int)
                       for n, m in zip(counts_zyx, sample_counts, strict=True)]
            spacing = tuple(
                step * n / m for step, n, m in zip(
                    self.grid.spacing_nm, counts_zyx[::-1], sample_counts[::-1], strict=True
                )
            )
            display_grid = replace(self.grid, labels=self.grid.labels[np.ix_(*centers)], spacing_nm=spacing)
        self.mesh_note.setText("拖动旋转模型。" if display_grid is self.grid else
                               "拖动旋转模型。预览使用较粗网格，导出保留完整分辨率。")
        points, triangles, mat_a, mat_b = interface_mesh(display_grid)
        self._mesh = points, triangles, mat_a, mat_b
        return self._mesh

    def _show_mesh(self):
        if self.grid is None or self.tabs.currentIndex() != 2:
            return
        try:
            points, triangles, mat_a, mat_b = self._preview_mesh()
        except (ValueError, RuntimeError) as error:
            self.mesh_note.setText(f"三角面生成失败。{error}")
            return
        view = self.figure.axes[0] if self.figure.axes else None
        elev, azim = (view.elev, view.azim) if view is not None else (24, -53)
        self.figure.clear()
        axes = self.figure.add_subplot(projection="3d", facecolor=_VIEW_BACKGROUND)
        selected = self.material_filter.currentData()
        if selected is None:
            known_a = np.isin(mat_a, list(self._palette))
            known_b = np.isin(mat_b, list(self._palette))
            if not self.show_air.isChecked():
                known_a &= mat_a != 0
                known_b &= mat_b != 0
            include = known_a | known_b
            materials = np.where(known_a, mat_a, mat_b)[include]
        else:
            include = (mat_a == selected) | (mat_b == selected)
            materials = np.full(np.count_nonzero(include), selected)
        displayed = set(np.unique(materials).tolist())
        self.legend.setText("　".join(
            f'<span style="color:#{r:02x}{g:02x}{b:02x}">■</span> {escape(material.name)}'
            for material in self.project.materials if material.id in displayed
            for r, g, b in [material.color]
        ))
        if np.any(include):
            face_colors = label_colors(materials, self._palette) / 255
            axes.add_collection3d(Poly3DCollection(
                points[triangles[include]], facecolors=face_colors, linewidth=0, shade=True, antialiaseds=False
            ))
        lengths = np.asarray(self.grid.labels.shape[::-1]) * np.asarray(self.grid.spacing_nm)
        low = np.asarray(self.grid.origin_nm)
        high = low + lengths
        axes.set(xlim=(low[0], high[0]), ylim=(low[1], high[1]), zlim=(low[2], high[2]),
                 xlabel="X (nm)", ylabel="Y (nm)", zlabel="Z (nm)", box_aspect=lengths)
        for axis in (axes.xaxis, axes.yaxis, axes.zaxis):
            axis.set_major_locator(MaxNLocator(nbins=4))
            axis.label.set_color(_TEXT_ON_DARK)
            axis.set_tick_params(colors=_TEXT_ON_DARK, labelsize=8)
            axis.pane.set_facecolor("#293a47")
            axis.pane.set_edgecolor("#506575")
        axes.view_init(elev=elev, azim=azim)
        self.figure_canvas.draw_idle()
