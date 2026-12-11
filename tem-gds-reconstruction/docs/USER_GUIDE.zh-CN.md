# TEM 与 GDS 三维单胞重建使用手册

本手册以带分段的 BF mark 为例。程序用截面 TEM 的材料分区与标尺校准横向 CD、侧壁和膜层轮廓，用 GDS 确定水平布局、连通和两个面内周期。输出一个 XY 周期单胞，包括材料体素和连续三角面。建好的基准工程也可以用来扫描刻蚀、膜厚、分段宽度和分段节距。

## 1. 安装与首次运行

1. 下载并解压包含 `launch.cmd`、`pyproject.toml`、`uv.lock`、`src` 和 `examples` 的整个程序目录，保留内部路径。源码和依赖使用 Python 3.12。
2. 在 Windows 的 PowerShell 中运行 `uv --version`。缺少 `uv` 时，可以用 `winget install --id astral-sh.uv -e` 安装，随后重新打开 PowerShell。
3. 双击 `launch.cmd`。也可以在程序目录中执行以下命令。首次运行会安装依赖，通常需要联网。

```powershell
uv sync --locked --python 3.12
uv run --locked --python 3.12 tem-gds gui
```

窗口右上角点 **打开 BF 演示**。程序会加载硅横桥案例并直接生成 3D。打开 **BF 分段对照**，左图是普通条纹处，右图是硅横桥内，两图都横跨条纹。也可以从 **打开工程…** 选择 SOD 切槽的 `project.json`，然后点 **查看结果**。

![硅横桥示例的普通截面与桥内截面](images/bf-phase-comparison.png)

| 随包示例 | 打开方式与用法 |
| --- | --- |
| [Si 横桥](../examples/bf-segmented/bridge/) | `project.json` 可直接打开。目录里同时有 `nominal.gds`、`tem_xz.png`、`materials.png` 和 `headless.json`，适合从文件导入开始练习。主周期 2262.74 nm，分段节距 350 nm，名义桥宽 105 nm。 |
| [SOD 切槽](../examples/bf-segmented/slot/) | 也附带 `project.json`、GDS、灰度 TEM 和掩膜。主周期 2262.74 nm，分段节距 500 nm，名义槽宽 50 nm。 |
| [通用结构](../examples/synthetic/) | **工程 → 打开通用演示** 加载 `full.json`。另外有截面较短的 `partial.json`、跨多个周期的 `multi.json`、斜切的 `oblique.json` 和连续条纹的 `continuous.json`。 |
| [Coventor 虚拟截面](../examples/coventor/frozen/project.json) | 直接打开冻结的工艺截面工程即可重建，也可查看 [Coventor 输入与复算说明](../examples/coventor/README.md)。 |
| [其他几何验证](../examples/complex_2d/run.py) | 可复算环孔、交错岛、非直角边界等双周期结构。 |

两套 BF 的 GDS 和灰度 TEM 是配套合成例，单胞相对 GDS 全局坐标转了 45°，长条纹在单胞局部 Y 方向。遇到自己的图有旋转时，可先用这两套工程练习识别局部坐标。

## 2. 从自己的 BF mark 开始

### 2.1 准备和导入文件

- **TEM** 尽量保留原始像素、像素标尺、清楚的薄膜界面、实际刻蚀深度和一点衬底。优先用横跨普通条纹、在同一深度看得到 Si 台和 SOD 沟的截面。若切面略斜，记下实际切割方向和穿过的位置。裁图可去掉文字和标尺框，同时保留校准数据和可辨认的标记边缘。
- **GDS** 准备目标 cell 的条纹和分段所在图层，确认该层的 polygon 表示保留硅区还是刻蚀开口。若图中有多个方向或多组重复结构，请先确认 TEM 对应哪一组。
- **材料和参考点** 准备样品材料表、已知膜堆顺序及一个能对应到 GDS 切线的位置。材料成分根据样品信息确认。灰度强度主要用于找到界面。

点击 **新建 BF 工程**。在 **导入文件** 页用 **选择 TEM 图像…** 和 **选择 GDS 版图…** 导入。图像支持 PNG、TIFF、JPEG、BMP，版图用 `.gds`、`.gdsii` 或 `.str`。已有材料分区时，可另外用 **已有材料掩膜…** 导入同尺寸的二维整数 ID 图，建议使用 16 位 PNG。ID `0` 为已知空气，`65535` 为未知或未标注。把每个固体 ID 写到材料表中。保存 ID 掩膜时保留像素数值，彩色叠加图可用作标注参考。

### 2.2 在「处理截面」中分区

| 输入 | 操作 |
| --- | --- |
| 原始灰度 TEM | 展开 **修正分区**，选择 **涂抹灰度种子**。在材料表选中对应行，沿该材料内部涂短线。每个不连通区都应有种子，例如硅台两侧的 SOD 沟。各材料标记完成后点 **按种子分区**。 |
| 已经上色的截面 | 先点 **识别彩色区域**。可在 **修正分区** 中选 **取样颜色**，从图中取样，再从 **高级选项** 点 **按取样颜色分区**。检查近色材料和抗锯齿边界。 |
| 已有整数掩膜 | 核对材料表中的 ID、颜色和名称。掩膜与 TEM 需要逐像素对应，裁剪或翻转应同时应用于两者。 |

操作建议

- 滚轮放大，中键拖动平移。BF 新工程的笔刷直径默认为 1 px。标氧化层等薄膜时，把视图放大后沿膜内部画几笔。粗厚材料可适当加宽笔刷。种子偏到相邻层时，先用 **擦除灰度种子** 删除错误笔划，再重新分区。
- 分区后用 **涂抹材料** 修补错标，用 **擦除标注** 将区域标成未知。从 **高级选项** 调整叠加透明度，可同时核对灰度界面和着色位置。至少检查顶层表面、最薄的膜、硅台两侧、沟底和衬底。
- BF 预设含空气、Si、SOD、SiO₂、Si₃N₄、PR。可按工艺通过 **添加材料** 修改材料表，保留可识别的硅和 SOD 名称。若同种物质的两层需要分别扫描，分配不同 ID，并为两层填写同一个 Lumerical 材料名。
- 样品中确实可见的上方空白可标空气。图像裁在材料内部时，边缘仍按该材料标注。文字、比例尺或图外区域可先裁去或保留未知。

### 2.3 校准比例尺与对应点

1. 在 **标定尺寸** 点 **点击比例尺两端**，在图上点实际标尺线的两端并输入标称长度，单位 nm。例如 100 nm 标尺占 50 px，比例是 2 nm/px。
2. 截面预处理若对两个方向使用了不同缩放量，在 **高级选项** 分别填写 **水平 / 竖直 (nm/px)**，再点 **确认手动标定**。有单轴标尺时也可分别校准两轴。
3. 在 **选择对应点** 点 **在图像中选一点**。可选硅台顶面与侧壁的交点，后续在 GDS 上沿 TEM 切线选择对应位置。对应点的行定义重建的 `z = 0`，上方为正。点在标记顶面便于核对刻蚀深度。
4. 若两图左右顺序相反，从 **高级选项** 试用 **翻转 TEM 水平映射**，并在配准时复核切线方向与左右界面。保存工程前看一遍原图对照。

### 2.4 在「配准版图」中确定单胞

1. 选择目标 **版图单元**，需要时切换 **图层 / datatype**。结构保持 **分段 BF mark**。从 **条纹沿 X** 或 **条纹沿 Y** 选择硅条延伸方向，这里使用旋转后的单胞坐标。**GDS 图形表示**选择 **保留的硅** 或 **刻蚀的沟槽**。
2. 单一重复结构点 **检测周期…**。整张版图混合多组条纹时，点 **圈定检测范围…**，在目标局部点击两个对角，尽量包含两个方向的几次重复。绿色虚框用于搜索。第二次点击会自动启动检测。
3. 在候选弹窗核对主周期、分段节距、角度和几何吻合度，点击 **应用**。取消会保留已有的单胞和切线。**清除检测范围**恢复整层检测。旋转阵列的候选单胞四角仍须落在圈定范围内。
4. 已知版图精确周期或重复太少时，可用 **圈出一个周期**和 **精确填写周期…**，或从 **高级设置**输入全局原点、局部 X/Y 周期和逆时针转角，再点 **采用数字周期**。手工单胞应从一个相位结束于下一周期的相同相位，同时覆盖目标两方向的一个完整周期。

![大致圈定一组旋转条纹供周期检测](images/bf-detection-area.png)

### 2.5 把 TEM 落到正确的切线上

1. 点击 **建议 TEM 切线…**，优先试 **垂直条纹**。已知 FIB 取样角度时，可选 **使用指定角度**。候选起点使用单胞局部坐标，角度和正负方向代表 TEM 从左到右的对应关系。
2. 核对候选起点是否对应 TEM 中选择的参考点。普通条纹沿长边延伸时，相邻纵向位置可能有相同的横截面，候选弹窗会提示这些范围。有取样记录时用实际位置。也可以点 **标出 TEM 切线**，先点对应点，再点 TEM 图像向右在 GDS 上所对应的方向。之后可用 **移动起点** 或 **调整切线坐标…** 微调。
3. 点 **生成 3D**。如果只看到全宽桥或全宽槽，结果会提示普通硅条 CD 的证据不足。该图可检查已看到的膜堆。要约束横向 CD，请使用也经过普通条纹相位的切面。部分跨宽桥、多个不一致的普通轮廓或非直角分段等情况会提示使用通用轮廓传递。

## 3. 检查结果与保真度

| 位置 | 需要检查的内容 |
| --- | --- |
| **原图对照** | 原图与同位置重建上下方向、左右壁和顶底边界是否对应。**单胞范围**在单周期与整张 TEM 视宽之间切换。**标出补全区**用黄色提示来自重复周期或模型推断的区域。 |
| **浏览切面** | 用水平 XY 切面在标记高度查看桥槽是否连通，用正交切面查看沿条纹的节距与分段位置。可平移切面检查不同位置，以免只核对分段正中心。 |
| **BF 分段对照** | 查看普通条纹和桥槽内的代表性横切面。标题注明 TEM 是否经过同类位置。沿条纹节距和分段宽度显示在图下，默认采用 GDS 的名义分段尺寸。 |
| **3D 预览** | 拖动旋转，按材料筛选。预览对连续界面采样较粗，导出网格采用更细采样。 |
| **质量详情** | 核对单胞尺寸、实际体素边长、TEM 覆盖、重复复用和推断比例。BF 还可看到从 TEM 分区估计的连续膜厚与连续表面目标采样。打开 **查看原始记录** 可查看和复制诊断所需的具体数值。 |

**短截面或多周期截面。** 程序总是输出一个 XY 单胞。多周期 TEM 可借用相邻周期中处于同一相位的已有像素。质量记录会提供相邻周期形状的差异。TEM 短于一周期时，已测界面按原比例定位，其余由相邻有效剖面结合 GDS 补全。斜切线可跨多个单胞，轨迹映射回一个周期。若缺少某个特征的两侧边界，相关 CD 就主要受推断影响。

**连续面和体素。** 连续表面根据分区像素中心和材料界面生成。可信的灰度边缘可做亚像素调整，最大位移为源图 0.3 px。`体素步长 X / Y / Z` 控制体素输出。连续面有独立采样，BF 默认优先保留分段方向和薄膜的竖向分辨率。CLI 的 `--surface-step DX DY DZ` 可指定连续面目标步长，单位 nm。若要检查尺寸收敛，可对同一工程分两档导出，比较最薄膜和关键 CD，同时以源图校准与分区误差为依据。

**测量与推断。** 单张横切 TEM 主要约束横向和 Z 向形貌。沿条纹分段的位置及名义宽度来自 GDS，真实桥角、纵向偏置及其随深度的变化需要另一方向的测量支持。随包合成验证特意设置了横向刻蚀偏差和版图纵向宽度偏差，方便在样例上看到两类误差分别如何进入结果。 [BF 验证报告](validation/bf-segmented/README.md)

## 4. 保存与导出

通过 **工程 → 保存工程** 保存 `project.json` 与配套 `.mask.png`。工程 JSON 引用 GDS、可选的 TEM 原图及掩膜。归档或交换工程时，把这些输入和 JSON 放入同一目录树，再保存或核对 `gds_path`、`image_path`、`mask_path` 是否为可移植的相对路径。复制工程后先换到新目录重新打开验证。

点 **导出结构…**，填写目标目录。**选择文件格式**可按需勾选。建议几何确认阶段同时保留 NPZ、VTP 和 Lumerical 包。批量计算时可按下游程序选取所需格式。

| 导出项目 | 内容与读取方式 |
| --- | --- |
| `volume.npz` | 规则网格。`labels[z,y,x]` 存储 `uint16` 材料 ID。`origin_nm` 是低端角点，`spacing_nm` 为 XYZ 顺序。索引 `i` 对应的体素中心坐标为 `origin + (i + 0.5) × spacing`。 |
| `interfaces.vtp` | ParaView 可打开的共享三角面。每个三角记录 `material_a`、`material_b`，法向从前者指向后者。`65535` 在三角面中表示单胞外侧。 |
| `import_lumerical.lsf` | Lumerical 导入脚本，与同目录的 `material_*.txt`、分材料 `*.stl` 一起使用。连续几何默认用双精度索引顶点和三角面。 |
| `metadata.json` | 坐标系、单位、材料表、重建尺寸和拓扑检查等诊断。查看 BF 的 `segmented_bf`、`bf_phase_comparison`、`bf_segment_dimensions`，可区分基准拓扑、代表切面范围和输出分段尺寸。 |

## 5. 在 Lumerical FDTD 中使用

可先打开随包 FSP 查看已导入的参考结构。 [Si 横桥 FSP](../examples/bf-segmented/bridge/bf_smooth.fsp) · [SOD 切槽 FSP](../examples/bf-segmented/slot/bf_smooth.fsp)

1. 将同一次导出的全部文件保留在一起。启动 FDTD，进入 **Layout**，用脚本编辑器打开 `import_lumerical.lsf` 并运行。脚本按 nm 到 m 的换算读入顶点，创建 `TEM_GDS_unit_cell` 结构组。重复导入时会创建带后缀的新组。
2. 检查结构组中硅、沟槽填充和薄膜对象，核对主周期、分段节距和 Z 范围。脚本找不到映射材料时会在控制台列出对象，并暂时赋予 `n = 1`。按样品的色散数据替换这些材料。示例中的 SOD 和 PR 需要这一步。
3. 按仿真目的设置计算域、横向周期或 Bloch 边界、Z 边界、光源、偏振、监视器和网格。几何表面采样与 FDTD 网格是独立设置，关键薄膜两侧仍须做电磁网格收敛检查。
4. 保存 `.fsp`，也可用脚本末尾的 `save` 语句保存。若脚本报告连续实体未通过闭合检查，先查看 `metadata.json`、分区及连续采样。用于检查体素版本时，可在脚本中设 `tem_use_smooth=0`，改读合并后的体素长方体。

## 6. 参数扫描

在 **查看结果**确认基准后点 **参数扫描…**。每一行选一个参数。只填起点使用单值。填写起点、终点和点数生成等间距扫描。加多行会生成笛卡尔积，2 个节距与 2 个宽度就是 4 个工况。先选输出目录和格式，再点 **生成扫描工况**。`manifest.csv` 记录每个工况的输入、所用基准、状态、参考尺寸与错误或警告。

![BF 分段节距与宽度的参数扫描对话框](images/bf-scan.png)

| 参数 | 用法 |
| --- | --- |
| `bf_segment_period_nm` | 设定沿条纹方向的分段节距。单独使用时保持基准绝对分段宽度。 |
| `bf_segment_width_nm` | 设定桥或槽在沿条纹方向的绝对宽度。单独使用时保持基准分段节距。宽度须大于零且小于节距。独立扫描要求沿条纹的一个单胞内只有一条连续全宽横桥或槽，且普通横切面可校准。 |
| `bf_rib_width_bias_nm` | 调整横跨方向的硅条宽度。正数扩大 Si，负数缩小 Si。 |
| `period_x_nm`、`period_y_nm` | 调整局部 X/Y 周期，对相关方向的平面坐标按比例缩放。用 BF 专用节距时，沿条纹方向使用一套节距设置。 |
| `cd_x_nm`、`cd_y_nm` | 通用的版图 CD 总偏置。正值扩大 GDS 所表示的区域，所以 GDS 表示沟槽时正值会扩大沟槽。 |
| `depth_nm` | 设置刻蚀深度，以标记顶面为参考。有需要可在配准页 **高级设置**中勾选 **限定标记的 Z 区间**，输入底面与顶面。例如以顶面为零、深度 280 nm 时填 `-280` 和 `0`。 |
| `left_angle_deg`、`right_angle_deg` | 调整左右壁斜率的角度增量。正值在保持沟口的同时让 GDS 图形向下外扩。 |
| `film.<ID>.nm` | 设置所选材料在参考柱的垂直膜厚，例如 `film.3.nm`。每个 XY 柱中的同一被扫膜 ID 应是单一连续区段。膜厚参考位置可在配准 **高级设置**中指定。 |

## 7. 无界面调用

### 7.1 CLI

在程序目录运行。下面的 `prepare` 读入原始文件配置后写出可继续编辑的工程，`build` 重建单个工况，`sweep` 生成四组工况。所有相对路径以命令所在目录为准，`headless.json` 中的输入路径相对于配置文件本身。

```powershell
uv run tem-gds prepare examples/bf-segmented/bridge/headless.json --out verify-output/bf-headless/project.json
uv run tem-gds build verify-output/bf-headless/project.json --out verify-output/bf-headless/model --format npz --format vtp --format lsf
uv run tem-gds sweep examples/bf-segmented/bridge/project.json examples/bf-segmented/scan.json --out verify-output/bf-scan
```

- 以 [headless.json](../examples/bf-segmented/bridge/headless.json) 为模板，填写原始 TEM、材料表、`mask` 或 `seeds`、`pixel_nm`（水平、竖直）和 `tem_anchor_px`（列、行）。已知的 cell、layer、单胞和切线可填在 `registration`。`registration.roi_nm` 可填写 `[xmin, ymin, xmax, ymax]`，是在 GDS 全局坐标中检测周期的矩形范围，单位 nm。
- 实际样品建议以 `accept_ambiguous: false` 起步。自动配准不能唯一判断时，先用 GUI 确认，或将已知起点和方向填写进 `registration`。随包示例已明确授权配准选择歧义情况下的最佳候选。
- `build --variant params.json` 接收一个形如 `{"bf_segment_period_nm": 420, "bf_segment_width_nm": 110}` 的对象。`--format` 可重复。仅用 `--format npz` 时跳过网格生成。`--surface voxel` 导出沿体素面的三角网格，`--surface continuous` 使用连续表面。
- 扫描的 [scan.json](../examples/bf-segmented/scan.json) 可给各参数显式列表，也可用 `{"start": 90, "stop": 110, "count": 3}` 指定等距取值。按需求将 `"formats"` 设为 `["npz"]` 或 `["npz", "vtp", "lsf"]`。工况出错会记录到清单并继续处理其他工况。

### 7.2 Python

用程序的 Python 环境运行脚本，例如在程序目录执行 `uv run python your_script.py`。

```python
from tem_gds import reconstruct, run_sweep

project_path = "examples/bf-segmented/bridge/project.json"
result = reconstruct(project_path, variant={
    "bf_segment_period_nm": 420,
    "bf_segment_width_nm": 110,
})

s_nm, z_nm, orthogonal_labels = result.section(direction="orthogonal")
for phase in result.bf_sections():
    print(phase["kind"], phase["width_nm"], phase["seen_in_tem"])
    transverse_nm = phase["transverse_nm"]
    phase_z_nm = phase["z_nm"]
    cross_stripe_labels = phase["labels"]

points_nm, triangles, material_a, material_b = result.mesh
result.export("verify-output/python-bf", formats=("npz", "vtp", "lsf"))

rows = run_sweep(project_path, {
    "values": {"bf_segment_period_nm": [350, 450], "bf_segment_width_nm": [90, 105]},
    "formats": ["npz"],
}, "verify-output/python-bf-scan")
```

`detect_period` 可独立查看周期候选，`suggest_bf_cut` 可用已分区的 BF 截面计算切线候选。`prepare_project` 可接收文件或二维整数数组，并在配准需要确认时抛出 `RegistrationNeedsConfirmation`。异常的 `.suggestion` 提供原因与候选。可用 `result.grid.metadata` 读取重建和尺寸记录。

## 8. 常见问题

| 情况 | 检查顺序 |
| --- | --- |
| 文件窗口里找不到 GDS | 从 **导入文件 → 选择 GDS 版图…**，或配准页的 **打开 GDS…**进入。两者均为 GDS 文件入口。确认文件已从压缩包解开。 |
| 检测不到周期或返回了错误的臂 | 核对 cell / layer，缩小到目标局部，保证框里仍有足够重复。若只剩设计单胞，按已知原点、尺寸和角度手动确认。 |
| BF 切线没有候选 | 核对条纹轴和版图图形含义，确认 Si 与 SOD 分区在普通条纹区域的同一深度都可见。已知斜切角时填写方向。 |
| 左右侧壁错位或不同相位的台宽对不上 | 回到 TEM 重新核对水平标尺和参考点，确认切线方向、水平翻转和黄色起点。先让「原图对照」正确，再看推断区。 |
| 5 nm 左右的膜不连续或没有出现在体素中 | 检查源图该膜跨了多少像素，放大后补细种子及手工修正。比较连续面与体素，体素 Z 步长可设小于该膜厚并重算。 |
| 模型有明显台阶 | 确认查看的是连续 VTP 或 Lumerical 默认索引实体。NPZ 与体素贴面显示栅格边界。若连续面仍粗糙，检查 TEM 标注边界和源图有效像素，再试较小的连续表面步长。 |
| 分段宽度无独立扫描选项 | 先生成并查看 BF 结果。检查 BF 质量诊断是否就绪，以及沿条纹单胞内是否存在唯一连续全宽分段。 |
| FDTD 只有几何或有材料提示 | 在脚本控制台核对使用 `n = 1` 占位的材料，按材料表替换，再添加仿真区域、边界、光源和监视器。 |
| `project.json` 在另一台机器打不开 | 核对工程引用的三个输入路径以及材料掩膜。所有输入放入同一工程目录树并保留相对路径，再重新载入。 |

功能复核可在程序目录运行 `uv run python -m unittest discover -s tests -v`。合成 BF 几何验证可执行 `uv run python examples/bf_segmented_validation.py --help` 查看复算命令。
