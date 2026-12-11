"""Qt application for TEM labeling, GDS registration, preview and export."""

import math
from dataclasses import replace
from pathlib import Path
from shutil import copy2
import sys
from tempfile import TemporaryDirectory
from threading import Event

import numpy as np
from PySide6.QtCore import QObject, QThread, Qt, QUrl, Signal, Slot
from PySide6.QtGui import QAction, QCloseEvent, QDesktopServices, QFont, QFontDatabase, QKeySequence
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QFileDialog, QFrame, QHBoxLayout,
    QHeaderView, QLabel, QLineEdit, QMainWindow, QMessageBox, QPushButton, QProgressBar,
    QSpinBox, QStackedWidget, QTableWidget, QVBoxLayout, QWidget,
)

from .demo import BF_MATERIALS, make_demo
from .export import export
from .gui_edit import TemEditor, controls_button, field_row, get_values, label
from .gui_layout import RegistrationEditor
from .gui_results import ResultsView
from .project import Material, Project, UNKNOWN, load_mask, load_project, read_json, save_mask, save_project
from .segmentation import load_image
from .workflow import build, sweep


class Job(QObject):
    finished = Signal(object)
    failed = Signal(str)
    progress = Signal(str)

    def __init__(self, operation):
        super().__init__()
        self.operation = operation
        self.cancel = Event()

    @Slot()
    def run(self):
        try:
            result = self.operation(self.progress.emit, self.cancel)
        except Exception as error:
            self.failed.emit(str(error) or type(error).__name__)
        else:
            self.finished.emit(result)


class ExportDialog(QDialog):
    PARAMETERS = (
        ("X 线宽改变量 (nm)", "cd_x_nm"), ("Y 线宽改变量 (nm)", "cd_y_nm"),
        ("X 周期 (nm)", "period_x_nm"), ("Y 周期 (nm)", "period_y_nm"),
        ("刻蚀深度 (nm)", "depth_nm"), ("左侧壁角变化 (°)", "left_angle_deg"),
        ("右侧壁角变化 (°)", "right_angle_deg"),
    )

    def __init__(self, project_folder, materials, *, scanning=False, project=None, bf_diagnostics=None, parent=None):
        super().__init__(parent)
        self.scanning = scanning
        self.setWindowTitle("参数扫描" if scanning else "导出结构")
        self.setMinimumWidth(590)
        self.output = QLineEdit(str(project_folder))
        parameters = self.PARAMETERS
        if project is not None and project.structure_type == "segmented_bf":
            along = project.bf_stripe_axis
            across = "x" if along == "y" else "y"
            bf_diagnostics = bf_diagnostics or {}
            usable = bf_diagnostics.get("segmented_bf", {}).get("status") == "ready"
            independent = usable and "bf_segment_dimensions" in bf_diagnostics
            parameters = (("硅条纹宽度改变量 (nm)", "bf_rib_width_bias_nm") if usable
                          else ("横跨条纹的版图 CD (nm)", f"cd_{across}_nm"),
                          ("分段宽度 (nm)", "bf_segment_width_nm") if independent
                          else ("沿条纹的版图 CD (nm)", f"cd_{along}_nm"),
                          ("主条纹节距 (nm)", f"period_{across}_nm"),
                          ("分段节距 (nm)", "bf_segment_period_nm" if independent else f"period_{along}_nm"),
                          *self.PARAMETERS[4:])
        self.available_parameters = parameters + tuple(
            (f"{material.name} 膜厚 (nm)", f"film.{material.id}.nm")
            for material in materials if material.id
        )
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(12)
        layout.addWidget(label("保存位置"))
        layout.addWidget(field_row([self.output, controls_button("浏览…", self._pick_output)]))

        formats = QWidget()
        format_layout = QHBoxLayout(formats)
        format_layout.setContentsMargins(0, 0, 0, 0)
        self.format_flags = {}
        for key, caption in (("npz", "体素 (.npz)"), ("vtp", "三角网格 (.vtp)"), ("lsf", "Lumerical (.lsf)")):
            checkbox = QCheckBox(caption)
            checkbox.setChecked(True)
            self.format_flags[key] = checkbox
            format_layout.addWidget(checkbox)
        format_toggle = QPushButton("选择文件格式")
        format_toggle.setCheckable(True)
        format_toggle.toggled.connect(formats.setVisible)
        formats.hide()
        layout.addWidget(format_toggle, alignment=Qt.AlignmentFlag.AlignLeft)
        layout.addWidget(formats)

        if scanning:
            layout.addWidget(label("每行设置一个参数。只填起点可生成单值，填起点、终点和点数可等距扫描。"))
            if project is not None and project.structure_type == "segmented_bf" and independent:
                layout.addWidget(label("分段宽度和分段节距可单独设定。只改一个时，另一个保留基准尺寸。"))
            self.table = QTableWidget(0, 5)
            self.table.setHorizontalHeaderLabels(["参数", "起点", "终点", "点数", ""])
            header = self.table.horizontalHeader()
            header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
            for column in range(1, 5):
                header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
            self.table.verticalHeader().hide()
            self.table.verticalHeader().setDefaultSectionSize(43)
            self.table.setMinimumHeight(150)
            layout.addWidget(self.table, 1)
            layout.addWidget(controls_button("添加参数", self._add_parameter), alignment=Qt.AlignmentFlag.AlignLeft)
            self._add_parameter()
        self.error = label("")
        self.error.setProperty("role", "error")
        self.error.hide()
        layout.addWidget(self.error)
        actions = QHBoxLayout()
        actions.addStretch()
        actions.addWidget(controls_button("取消", self.reject))
        primary = controls_button("生成扫描工况" if scanning else "导出", self._submit)
        primary.setProperty("role", "primary")
        primary.setDefault(True)
        actions.addWidget(primary)
        layout.addLayout(actions)

    def _pick_output(self):
        suggested = Path(self.output.text())
        folder = QFileDialog.getExistingDirectory(self, "选择输出目录", str(suggested if suggested.is_dir() else suggested.parent))
        if folder:
            self.output.setText(folder)

    def _add_parameter(self):
        row = self.table.rowCount()
        self.table.insertRow(row)
        selector = QComboBox()
        for title, key in self.available_parameters:
            selector.addItem(title, key)
        selector.setCurrentIndex(min(row, selector.count() - 1))
        self.table.setCellWidget(row, 0, selector)
        start, stop = QLineEdit(), QLineEdit()
        start.setPlaceholderText("例如 −20" if row == 0 else "起点")
        stop.setPlaceholderText("可留空")
        start.setToolTip("也可用逗号列出不等距的值，例如 -20, 0, 10")
        for field in (start, stop):
            field.setMaximumWidth(92)
        count = QSpinBox()
        count.setRange(2, 9999)
        count.setValue(3)
        remove = QPushButton("移除")
        remove.clicked.connect(lambda: self._remove_parameter(remove))
        for column, widget in enumerate((start, stop, count, remove), 1):
            self.table.setCellWidget(row, column, widget)

    def _remove_parameter(self, button):
        for row in range(self.table.rowCount()):
            if self.table.cellWidget(row, 4) is button:
                self.table.removeRow(row)
                if not self.table.rowCount():
                    self._add_parameter()
                break

    def _scan(self):
        parameters = {}
        for row in range(self.table.rowCount()):
            selector, start, stop, count = (self.table.cellWidget(row, column) for column in range(4))
            key = selector.currentData()
            first = start.text().strip().replace("，", ",").replace("−", "-")
            last = stop.text().strip().replace("−", "-")
            if not first and not last:
                continue
            if key in parameters:
                raise ValueError(f"扫描参数 {selector.currentText()} 重复。")
            try:
                if last:
                    bounds = [float(first), float(last)]
                    parameters[key] = {"start": bounds[0], "stop": bounds[1], "count": count.value()}
                else:
                    bounds = [float(entry) for entry in first.split(",")]
                    parameters[key] = bounds
                if not all(math.isfinite(value) for value in bounds):
                    raise ValueError
            except ValueError as error:
                raise ValueError(f"请检查第 {row + 1} 行的起点和终点。") from error
        if not parameters:
            raise ValueError("请输入至少一个扫描参数的数值。")
        return {"values": parameters, "formats": list(self.formats)}

    def _submit(self):
        try:
            self.formats = tuple(key for key, check in self.format_flags.items() if check.isChecked())
            if not self.formats:
                raise ValueError("请选择至少一种文件格式。")
            if not self.output.text().strip():
                raise ValueError("请选择保存位置。")
            self.directory = Path(self.output.text().strip()).expanduser().resolve()
            if self.directory.exists() and not self.directory.is_dir():
                raise ValueError("保存位置应为文件夹。")
            self.scan = self._scan() if self.scanning else None
        except (OSError, ValueError) as error:
            self.error.setText(str(error))
            self.error.show()
            return
        self.accept()


class MainWindow(QMainWindow):
    STEPS = ("导入文件", "处理截面", "配准版图", "查看结果")

    def __init__(self, path=None):
        super().__init__()
        self._temporary = TemporaryDirectory(prefix="tem-gds-")
        self.project_path = None
        self.image_path = None
        self._dirty = False
        self._thread = None
        self._job = None
        self._job_kind = None
        self._job_project = None
        self._job_output = None
        self._preview_stale = False
        self._last_output = None
        self._output_message = ""
        self._surface_settings = {}
        self.resize(1200, 810)
        self.setMinimumSize(900, 650)
        self._create_views()
        self._create_actions()
        self._update_title()
        if path is not None:
            self._open_project(Path(path))

    def _create_views(self):
        frame = QWidget()
        outer = QVBoxLayout(frame)
        outer.setContentsMargins(20, 13, 20, 13)
        outer.setSpacing(12)
        header = QHBoxLayout()
        heading = QLabel("TEM 三维重建")
        heading.setProperty("role", "appTitle")
        header.addWidget(heading)
        header.addStretch()
        header.addWidget(controls_button("新建 BF 工程", self._new_bf_project))
        header.addWidget(controls_button("打开工程…", self._choose_project))
        header.addWidget(controls_button("打开 BF 演示", self._open_bf_demo))
        outer.addLayout(header)

        nav = QWidget()
        steps = QHBoxLayout(nav)
        steps.setContentsMargins(0, 0, 0, 0)
        steps.setSpacing(8)
        self.step_buttons = []
        for index, title in enumerate(self.STEPS):
            button = controls_button(f"{index + 1}  {title}", lambda step=index: self._navigate(step))
            button.setCheckable(True)
            button.setAutoExclusive(True)
            button.setProperty("role", "step")
            self.step_buttons.append(button)
            steps.addWidget(button, 1)
        outer.addWidget(nav)

        self.tabs = QStackedWidget()
        self.tem = TemEditor()
        self.registration = RegistrationEditor()
        self.results = ResultsView()
        self.tabs.addWidget(self._welcome_view())
        self.tabs.addWidget(self.tem)
        self.tabs.addWidget(self.registration)
        self.tabs.addWidget(self.results)
        outer.addWidget(self.tabs, 1)

        footer = QFrame()
        footer.setProperty("role", "footer")
        actions = QHBoxLayout(footer)
        actions.setContentsMargins(12, 8, 12, 8)
        self.back = controls_button("上一步", lambda: self._navigate(self.tabs.currentIndex() - 1))
        self.guide = label("")
        self.guide.setProperty("role", "muted")
        self.output_link = controls_button("打开结果文件夹", self._open_output)
        self.scan_button = controls_button("参数扫描…", self._start_sweep)
        self.forward = controls_button("下一步", self._forward)
        self.forward.setProperty("role", "primary")
        for widget in (self.back, self.guide, self.output_link, self.scan_button, self.forward):
            actions.addWidget(widget, 1 if widget is self.guide else 0)
        outer.addWidget(footer)
        self.setCentralWidget(frame)
        self.tabs.currentChanged.connect(self._tab_changed)
        self.tem.changed.connect(self._tem_changed)
        self.tem.status.connect(self.statusBar().showMessage)
        self.tem.problem.connect(self._problem)
        self.tem.open_image.connect(self._open_image)
        self.tem.open_mask.connect(self._open_mask)
        self.registration.changed.connect(self._changed)
        self.registration.problem.connect(self._problem)
        self.registration.open_gds.connect(self._open_gds)
        self._refresh_navigation()

    def _welcome_view(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(2, 4, 2, 8)
        layout.setSpacing(14)
        layout.addStretch(1)
        title = QLabel("选择两份输入文件")
        title.setProperty("role", "pageTitle")
        layout.addWidget(title)
        cards = QHBoxLayout()
        cards.setSpacing(12)
        tem, self.tem_file = self._input_card(
            "TEM 截面", "截面照片或已经上色的截面图。", "选择 TEM 图像…", self._open_image,
            alternate=("已有材料掩膜…", self._open_mask),
        )
        gds, self.gds_file = self._input_card(
            "GDS 版图", "从上方看到的标记分布，包含你要重建的一个周期。", "选择 GDS 版图…", self._open_gds,
        )
        cards.addWidget(tem, 1)
        cards.addWidget(gds, 1)
        layout.addLayout(cards)
        layout.addStretch(2)
        return page

    def _input_card(self, title, description, action, callback, alternate=None):
        card = QFrame()
        card.setProperty("role", "card")
        layout = QVBoxLayout(card)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(10)
        heading = QLabel(title)
        heading.setProperty("role", "cardTitle")
        layout.addWidget(heading)
        layout.addWidget(label(description))
        status = label("未选择文件")
        status.setProperty("role", "fileState")
        layout.addWidget(status)
        layout.addStretch()
        buttons = QHBoxLayout()
        buttons.addWidget(controls_button(action, callback))
        if alternate:
            buttons.addWidget(controls_button(*alternate))
        buttons.addStretch()
        layout.addLayout(buttons)
        return card, status

    def _create_actions(self):
        menu = self.menuBar().addMenu("工程")
        self._actions = []
        actions = (
            ("新建", self._new_project, QKeySequence.StandardKey.New),
            ("新建 BF 工程", self._new_bf_project, None),
            ("打开工程…", self._choose_project, QKeySequence.StandardKey.Open),
            ("保存工程", self._save, QKeySequence.StandardKey.Save),
            ("另存为…", self._save_as, QKeySequence.StandardKey.SaveAs),
            ("打开 BF 演示", self._open_bf_demo, None),
            ("打开通用演示", self._open_demo, None),
        )
        for name, callback, shortcut in actions:
            action = QAction(name, self)
            action.triggered.connect(callback)
            if shortcut is not None:
                action.setShortcut(shortcut)
            menu.addAction(action)
            self._actions.append(action)
        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.setFixedWidth(120)
        self.statusBar().addPermanentWidget(self.progress)
        self.progress.hide()
        self.cancel = QPushButton("取消扫描")
        self.cancel.clicked.connect(self._cancel_sweep)
        self.statusBar().addPermanentWidget(self.cancel)
        self.cancel.hide()
        self.statusBar().showMessage("选择自己的文件，或打开演示查看完整结果。")

    def _tab_changed(self, index):
        self._refresh_navigation()

    def _blocker(self, target):
        if target >= 1 and (self.tem.labels is None or self.registration.path is None):
            return "先选择 TEM 截面和 GDS 版图。", 0
        if target >= 2:
            if not self.tem.segmentation_ready:
                return "先在截面上分出材料区域。", 1
            if not self.tem.scale_ready:
                return "先在 TEM 上标定比例。", 1
            if not self.tem.anchor_ready:
                return "在 TEM 上点一个容易在版图中找到的参考点。", 1
        if target >= 3:
            if not self.registration.period_ready:
                return "先在 GDS 上圈出一个周期。", 2
            if not self.registration.cut_ready:
                return "先在 GDS 上标出 TEM 切线。", 2
        return "", target

    def _navigate(self, index):
        if self._thread is not None or not 0 <= index < len(self.STEPS):
            self._refresh_navigation()
            return
        message, target = self._blocker(index)
        if message:
            self.tabs.setCurrentIndex(target)
            self.statusBar().showMessage(message)
            self._refresh_navigation()
        elif index == 3 and (self.results.grid is None or self._preview_stale):
            self.tabs.setCurrentIndex(2)
            self._start_preview()
        else:
            self.tabs.setCurrentIndex(index)

    def _refresh_navigation(self):
        if not hasattr(self, "step_buttons") or not hasattr(self, "guide"):
            return
        step = self.tabs.currentIndex()
        self.step_buttons[step].setChecked(True)
        image_name = self.image_path.name if self.image_path else "已载入材料掩膜" if self.tem.labels is not None else "未选择文件"
        self.tem_file.setText(image_name)
        self.tem_file.setToolTip(str(self.image_path or ""))
        self.gds_file.setText(self.registration.path.name if self.registration.path else "未选择文件")
        self.gds_file.setToolTip(str(self.registration.path or ""))
        self.back.setVisible(step != 0)
        self.scan_button.setVisible(step == 3)
        self.output_link.setVisible(step == 3 and self._last_output is not None)
        self.forward.setText(("继续处理截面", "继续配准", "生成 3D", "导出结构…")[step])
        self.forward.setEnabled(self._thread is None and (step != 0 or not self._blocker(1)[0]))
        self.guide.setText(self._blocker(min(step + 1, 3))[0])
        if step == 3 and not self.guide.text():
            self.guide.setText("输入有修改，请先更新结果。" if self._preview_stale else self._output_message)

    def _forward(self):
        step = self.tabs.currentIndex()
        if step == 3:
            self._start_export()
        else:
            self._navigate(step + 1)

    def _update_title(self):
        name = self.project_path.name if self.project_path is not None else "未命名工程"
        star = " *" if self._dirty else ""
        self.setWindowTitle(f"{name}{star}  ·  TEM × GDS 三维重建")

    def _changed(self):
        self._dirty = True
        self._update_title()
        self._preview_stale = self.results.grid is not None
        self._last_output = None
        self._output_message = ""
        self._refresh_navigation()

    def _tem_changed(self):
        self.registration.set_tem_span(
            None if self.tem.labels is None else self.tem.labels.shape[1], self.tem.anchor_px[0].value(),
            self.tem.pixel_nm[0].value(), self.tem.flip_x.isChecked(),
        )
        ready = self.tem.segmentation_ready and self.tem.scale_ready and self.tem.anchor_ready
        try:
            materials = self.tem.materials() if ready else None
        except ValueError:
            materials = None
        self.registration.set_tem_profile(self.tem.labels if ready else None, get_values(self.tem.pixel_nm),
                                          get_values(self.tem.anchor_px), self.tem.flip_x.isChecked(), materials=materials)
        self._changed()

    def _problem(self, text):
        QMessageBox.warning(self, "TEM × GDS", text)

    def _can_discard(self):
        if not self._dirty:
            return True
        choice = QMessageBox.question(self, "未保存的修改", "放弃当前尚未保存的修改？",
                                      QMessageBox.StandardButton.Discard | QMessageBox.StandardButton.Cancel,
                                      QMessageBox.StandardButton.Cancel)
        return choice == QMessageBox.StandardButton.Discard

    def _new_bf_project(self):
        self._new_project(bf=True)

    def _new_project(self, *, bf=False):
        if not self._can_discard():
            return
        self.project_path = self.image_path = None
        self._dirty = False
        self._preview_stale = False
        self._last_output = None
        self._output_message = ""
        self._surface_settings = {}
        self._create_views()
        if bf:
            self.tem.set_materials(BF_MATERIALS)
            self.tem.brush_size.setValue(1)
            choices = self.registration.structure_type
            choices.setCurrentIndex(choices.findData("segmented_bf"))
            self._dirty = False
        self._update_title()
        instruction = "已预置 BF 常用材料。打开实际 TEM 和 GDS 开始。" if bf else "打开 TEM 及 GDS，设置分区与配准。"
        self.statusBar().showMessage(instruction)

    def _choose_project(self):
        if not self._can_discard():
            return
        file, _ = QFileDialog.getOpenFileName(self, "打开工程", "", "工程文件 (*.json)")
        if file:
            self._open_project(Path(file))

    def _open_project(self, path):
        try:
            project = load_project(path)
            image = load_image(project.image_path) if project.image_path else None
            mask = load_mask(project.mask_path)
            if image is not None and image.shape[:2] != mask.shape:
                raise ValueError("工程的 TEM 图像和掩膜像素尺寸不一致。")
            self.registration.set_project(project)
            self.tem.set_project(project, image, mask)
            self._tem_changed()
        except Exception as error:
            self._problem(str(error))
            return
        self.project_path = Path(path).resolve()
        self.image_path = project.image_path
        self._surface_settings = {"surface_mode": project.surface_mode, "surface_spacing_nm": project.surface_spacing_nm}
        self.results.clear_result()
        self._preview_stale = False
        self._last_output = None
        self._output_message = ""
        self._dirty = False
        self._update_title()
        self.tabs.setCurrentIndex(0)
        self._refresh_navigation()
        self.statusBar().showMessage(f"已载入 {self.project_path.name}。可点「查看结果」直接重建。")

    def _open_demo(self):
        if not self._can_discard():
            return
        try:
            path = Path(__file__).resolve().parents[2] / "examples" / "synthetic" / "full.json"
            if not path.is_file():
                folder = Path(self._temporary.name) / "demo"
                path = make_demo(folder)
        except Exception as error:
            self._problem(str(error))
            return
        self._preview_demo(path)

    def _open_bf_demo(self):
        if not self._can_discard():
            return
        path = Path(__file__).resolve().parents[2] / "examples" / "bf-segmented" / "bridge" / "project.json"
        if not path.is_file():
            self._problem("当前安装没有附带 BF 演示工程。可通过工程菜单打开通用演示。")
            return
        self._preview_demo(path)

    def _preview_demo(self, path):
        self._open_project(path)
        if self.project_path == Path(path).resolve():
            self.project_path = None
            self._update_title()
            self._navigate(3)

    def _open_image(self):
        file, _ = QFileDialog.getOpenFileName(self, "选择 TEM 图像", "",
                                              "图像 (*.png *.tif *.tiff *.jpg *.jpeg *.bmp);;所有文件 (*.*)")
        if not file:
            return
        path = Path(file).resolve()
        try:
            image = load_image(path)
        except Exception as error:
            self._problem(str(error))
            return
        mask = self.tem.labels
        compatible = mask is not None and mask.shape == image.shape[:2]
        keep_mask = compatible and (self.image_path is None or self.image_path == path)
        if mask is not None and self.tem.segmentation_ready and not keep_mask:
            decision = QMessageBox.question(self, "更换 TEM", "载入这张新图后，需要重新确认材料分区。继续吗？")
            if decision != QMessageBox.StandardButton.Yes:
                return
        unchanged = self.image_path == path and keep_mask
        self.image_path = path
        self.tem.set_data(image, mask if keep_mask else None, reset_registration=not unchanged)
        self._tem_changed()
        self.statusBar().showMessage(f"已载入 {path.name}，{image.shape[1]} × {image.shape[0]} px。")

    def _open_mask(self):
        file, _ = QFileDialog.getOpenFileName(self, "选择整数 ID 掩膜", "", "掩膜 (*.png *.tif *.tiff)")
        if not file:
            return
        try:
            mask = load_mask(Path(file))
            materials = self.tem.materials()
            present = {material.id for material in materials}
            identifiers = set(map(int, np.unique(mask))) - present - {UNKNOWN}
            self.tem.set_data(self.tem.image, mask, reset_registration=False)
            if identifiers:
                additional = [Material(i, f"材料 {i}", self.tem.PALETTE[i % len(self.tem.PALETTE)])
                              for i in sorted(identifiers)]
                self.tem.set_materials(materials + tuple(additional))
        except Exception as error:
            self._problem(str(error))
            return
        self._tem_changed()
        self.statusBar().showMessage(f"已载入 {Path(file).name}。")

    def _open_gds(self):
        file, _ = QFileDialog.getOpenFileName(self, "选择 GDS", "", "GDSII (*.gds *.gdsii *.str);;所有文件 (*.*)")
        if not file:
            return
        try:
            self.registration.set_layout(Path(file).resolve())
        except Exception as error:
            self._problem(str(error))
            return
        self._refresh_navigation()
        self.statusBar().showMessage(f"已载入 {Path(file).name}，请选择单胞范围及 TEM 切线。")

    def _current_project(self, mask_path):
        if self.tem.labels is None:
            raise ValueError("请载入 TEM 图像或整数 ID 掩膜。")
        project = Project(
            image_path=self.image_path, mask_path=mask_path, materials=self.tem.materials(),
            pixel_nm=get_values(self.tem.pixel_nm), tem_anchor_px=get_values(self.tem.anchor_px),
            flip_x=self.tem.flip_x.isChecked(), **self.registration.values(), **self._surface_settings,
        )
        save_mask(self.tem.labels, mask_path)
        return project

    def _save(self):
        if self.project_path is None:
            self._save_as()
        else:
            self._save_to(self.project_path)

    def _save_as(self):
        suggestion = str(self.project_path or Path.cwd() / "reconstruction.json")
        file, _ = QFileDialog.getSaveFileName(self, "保存工程", suggestion, "工程文件 (*.json)")
        if file:
            selected = Path(file)
            if not selected.suffix:
                selected = selected.with_suffix(".json")
            self._save_to(selected)

    def _save_to(self, target):
        message, step = self._blocker(3)
        if message:
            self.tabs.setCurrentIndex(step)
            self.statusBar().showMessage(message)
            return
        path = Path(target).resolve()
        mask_path = path.with_name(path.stem + ".mask.png")
        if mask_path.exists() and path != self.project_path:
            reply = QMessageBox.question(self, "覆盖 ID 掩膜", f"将覆盖已有掩膜 {mask_path.name}。继续保存？")
            if reply != QMessageBox.StandardButton.Yes:
                return
        try:
            project = self._current_project(mask_path)
            temp_root = Path(self._temporary.name).resolve()
            assets = path.with_name(path.stem + ".inputs")
            copied = {}
            for attribute in ("gds_path", "image_path"):
                source = getattr(project, attribute)
                if source is not None and source.is_relative_to(temp_root):
                    assets.mkdir(parents=True, exist_ok=True)
                    destination = assets / source.name
                    copy2(source, destination)
                    copied[attribute] = destination
            if copied:
                project = replace(project, **copied)
            save_project(project, path)
        except Exception as error:
            self._problem(str(error))
            return
        self.project_path = path
        self.registration.path = project.gds_path
        self.image_path = project.image_path
        self._dirty = False
        self._update_title()
        self._refresh_navigation()
        self.statusBar().showMessage(f"工程已保存到 {path}。")

    def _start_preview(self):
        self._start_job("preview")

    def _start_export(self):
        self._start_job("export")

    def _start_sweep(self):
        self._start_job("sweep")

    def _open_output(self):
        if self._last_output is not None:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self._last_output)))

    def _start_job(self, kind):
        if self._thread is not None:
            return
        message, target = self._blocker(3)
        if message:
            self.tabs.setCurrentIndex(target)
            self.statusBar().showMessage(message)
            return
        output = formats = scan = None
        try:
            temp_mask = Path(self._temporary.name) / "working.mask.png"
            project = self._current_project(temp_mask)
        except Exception as error:
            self._problem(str(error))
            return
        if kind != "preview":
            bf = self.results.grid.metadata.get("segmented_bf", {}) if self.results.grid is not None else {}
            if project.structure_type == "segmented_bf" and not self._preview_stale and bf.get("status") in {
                "insufficient_reference", "unsupported_layout",
            }:
                answer = QMessageBox.question(self, "检查 BF 截面覆盖", bf.get("message", "") + "\n仍要导出当前模型供检查吗？",
                                              QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                              QMessageBox.StandardButton.No)
                if answer != QMessageBox.StandardButton.Yes:
                    return
            name = "参数扫描结果" if kind == "sweep" else "三维结构"
            source = self.project_path or self.image_path or self.registration.path
            parent = Path.cwd() if source.is_relative_to(self._temporary.name) else source.parent
            bf_diagnostics = self.results.grid.metadata if self.results.grid is not None and not self._preview_stale else None
            dialog = ExportDialog(parent / f"{source.stem}-{name}", project.materials,
                                  scanning=kind == "sweep", project=project, bf_diagnostics=bf_diagnostics, parent=self)
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return
            output, formats, scan = dialog.directory, dialog.formats, dialog.scan
        cached = None if self._preview_stale else self.results.grid

        def operation(report, cancelled):
            if kind == "sweep":
                def progress(index, total, row):
                    state = {"ok": "完成", "warning": "需检查", "failed": "失败", "cancelled": "已取消"}.get(row["status"], row["status"])
                    report(f"{index}/{total}  {row['case']}  {state}  {row.get('error', '')}")

                return sweep(project, scan, output, progress=progress, cancel=cancelled.is_set)
            grid = cached if cached is not None else build(project)
            if kind == "export":
                report("重建完成，正在写入选定格式。")
                files = export(grid, project, output, formats=formats)
                diagnostic = read_json(output / files["metadata"]).get("lumerical_import_diagnostic")
                return files, grid, diagnostic
            return grid

        self._job_kind = kind
        self._job_project = project
        self._job_output = output
        self._thread = QThread(self)
        self._job = Job(operation)
        self._job.moveToThread(self._thread)
        self._thread.started.connect(self._job.run)
        self._job.progress.connect(self._report)
        self._job.finished.connect(self._job_done)
        self._job.failed.connect(self._job_failed)
        self._job.finished.connect(self._thread.quit)
        self._job.failed.connect(self._thread.quit)
        self._thread.finished.connect(self._job.deleteLater)
        self._thread.finished.connect(self._finish_thread)
        self.centralWidget().setEnabled(False)
        for action in self._actions:
            action.setEnabled(False)
        self.progress.show()
        self.cancel.setVisible(kind == "sweep")
        self.cancel.setEnabled(True)
        self.statusBar().showMessage("正在运行参数扫描…" if kind == "sweep" else "正在重建三维结构…")
        self._thread.start()

    def _report(self, text):
        self.statusBar().showMessage(text)

    def _job_done(self, value):
        if self._job_kind == "preview":
            if self.results.grid is not value:
                self.results.set_result(value, self._job_project, self.tem.image, self.tem.labels)
            self._preview_stale = False
            self.tabs.setCurrentIndex(3)
            self.statusBar().showMessage("3D 结构已生成。")
            return
        if self._job_kind == "export":
            files, grid, diagnostic = value
            if self.results.grid is not grid:
                self.results.set_result(grid, self._job_project, self.tem.image, self.tem.labels)
            self._preview_stale = False
            names = {"npz": "体素", "vtp": "三角网格", "lsf": "Lumerical 脚本"}
            text = "已导出" + "、".join(name for key, name in names.items() if key in files) + "。"
            if diagnostic:
                text += " Lumerical 连续实体未通过封闭检查，详情见 metadata.json。"
        else:
            complete = sum(row.get("status") == "ok" for row in value)
            text = f"扫描结束，{complete} / {len(value)} 组已导出。详情见清单。"
        self._last_output = self._job_output
        self._output_message = text
        self._report(text)
        self._refresh_navigation()

    def _job_failed(self, text):
        self._report(text)
        self._problem(text)

    def _cancel_sweep(self):
        if self._job is not None:
            self._job.cancel.set()
            self.cancel.setEnabled(False)
            self.statusBar().showMessage("正在结束扫描，当前组合完成后停止。")

    def _finish_thread(self):
        self._thread.deleteLater()
        self._thread = self._job = None
        self._job_kind = self._job_project = self._job_output = None
        self.progress.hide()
        self.cancel.hide()
        self.centralWidget().setEnabled(True)
        for action in self._actions:
            action.setEnabled(True)
        self._refresh_navigation()

    def closeEvent(self, event: QCloseEvent):
        if self._thread is not None:
            self.statusBar().showMessage("任务正在运行。请在任务结束后关闭窗口。")
            event.ignore()
            return
        if not self._can_discard():
            event.ignore()
            return
        self._temporary.cleanup()
        event.accept()


def apply_appearance(app):
    app.setApplicationName("TEM × GDS 三维重建")
    if "Microsoft YaHei UI" not in QFontDatabase.families():
        bundled_by_windows = Path("C:/Windows/Fonts/msyh.ttc")
        if bundled_by_windows.is_file():
            QFontDatabase.addApplicationFont(str(bundled_by_windows))
    app.setFont(QFont("Microsoft YaHei UI", 10))
    app.setStyle("Fusion")
    app.setStyleSheet("""
        QWidget { color: #172c35; }
        QMainWindow, QDialog, QScrollArea { background: #edf3f5; }
        QFrame[role="card"], QFrame[role="footer"] {
            background: #ffffff; border: 1px solid #d4e2e6; border-radius: 10px;
        }
        QLabel { background: transparent; }
        QLabel[role="appTitle"] { font-size: 23px; font-weight: 700; }
        QLabel[role="pageTitle"] { font-size: 22px; font-weight: 700; }
        QLabel[role="cardTitle"] { font-size: 17px; font-weight: 700; }
        QLabel[role="muted"] { color: #45616d; }
        QLabel[role="fileState"] { color: #315662; padding: 9px; background: #edf4f5; border-radius: 5px; }
        QLabel[role="error"] { color: #a02f21; }
        QPushButton {
            background: #ffffff; border: 1px solid #c5d7dc; border-radius: 6px;
            min-height: 27px; padding: 2px 10px;
        }
        QPushButton:hover { background: #e9f5f2; border-color: #9cbfb8; }
        QPushButton:disabled { background: #edf2f3; color: #71838b; border-color: #d8e3e6; }
        QPushButton[role="step"] { min-height: 31px; text-align: left; padding-left: 12px; }
        QPushButton[role="step"]:checked { background: #d7ebe7; border-color: #96bcb4; color: #12584f; font-weight: 700; }
        QPushButton[role="primary"] { background: #116c62; border-color: #116c62; color: #ffffff; font-weight: 700; padding: 4px 14px; }
        QPushButton[role="primary"]:hover { background: #0e5c54; }
        QPushButton[role="primary"]:disabled { background: #adcac6; color: #314d4b; border-color: #adcac6; }
        QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox {
            background: #ffffff; border: 1px solid #c5d7dc; border-radius: 5px; padding: 3px; min-height: 23px;
        }
        QLineEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus, QComboBox:focus { border-color: #18756a; }
        QComboBox::drop-down { width: 20px; }
        QTabBar::tab { padding: 7px 14px; }
        QGroupBox { margin-top: 10px; padding-top: 8px; font-weight: 700; }
        QGroupBox::title { subcontrol-origin: margin; left: 8px; }
        QToolTip { color: #172c35; background: #f6fbfb; border: 1px solid #c5d7dc; }
    """)


def run(path=None):
    app = QApplication.instance() or QApplication(sys.argv[:1])
    apply_appearance(app)
    window = MainWindow(path)
    window.show()
    return app.exec()
