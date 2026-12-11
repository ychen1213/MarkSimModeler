# TEM 与 GDS 三维单胞重建

Windows 工具。用实测 TEM 确定截面尺寸和膜堆，用 GDS 给出两个面内周期、标记分布和连通关系。一次输出一个 XY 单胞。程序可以在同一份基准工程上批量扫描几何参数，并导出供 Lumerical FDTD 使用的结构。

首次使用可从 [中文使用手册](docs/USER_GUIDE.zh-CN.md) 开始，按图完成 BF 灰度分区、周期检测、TEM 配准、导出及参数扫描。也可直接打开 [Si 横桥示例](examples/bf-segmented/bridge/project.json) 或 [SOD 切槽示例](examples/bf-segmented/slot/project.json)。

## 打开桌面工具

本机已安装 `uv` 时双击 [launch.cmd](launch.cmd)，或在本目录运行下列命令。

```powershell
uv run --python 3.12 tem-gds gui examples/synthetic/full.json
```

处理带沿线分段的 BF mark 时，从右上角「新建 BF 工程」开始，可用「打开 BF 演示」查看硅横桥案例。另附 SOD 切槽案例、从灰度 TEM 开始的步骤及分段尺寸扫描配置。 [BF 专用工作流](examples/bf-segmented/README.md)

右上角的「打开演示」会直接生成并显示配套样例的重建结果。其他样例包括 `partial.json`（缺一侧边界）、`multi.json`（多个周期）、`oblique.json`（跨单胞斜切）和 `continuous.json`（用于对比沿线分段）。样例中的 GDS 与截面故意采用不同的 CD。

### 从自己的 TEM 开始

1. **导入文件。** 在同一页选择 TEM 截面和 GDS 版图。已有截面材料掩膜时，可以从「已有材料掩膜」载入。
2. **处理截面。** 彩色标注图可点「识别彩色区域」，灰度图可展开「修正分区」，在各材料中画几笔。点比例尺的两个端点并填写标尺长度，再选一处在版图上也能找到的位置，例如标记边缘与顶面的交点。
3. **配准版图。** 先点「检测周期」，确认从版图重复几何算出的周期和角度，再点「建议 TEM 切线」。可以确认候选、输入方向提示、调整图中对应点。检测不到平移重复，或已知设计的精确值时，可用「圈出一个周期」和「精确填写周期」。精确坐标、旋转圈选和体素步长在「高级设置」。
4. **查看结果。** 点「生成 3D」，查看原图对照、正交截面和 3D 预览。「导出结构」默认包含体素、三角网格和 Lumerical 脚本。「参数扫描」单独打开，直接填写起点、终点和点数。需要复算时，通过「工程 → 保存工程」保留分区和配准。

TEM 的水平翻转以及分开输入 X/Z 标尺在截面的高级选项中。保存后的工程仍引用原 GDS。同材质的多层膜可使用不同 ID，再映射到相同的 Lumerical 材料。

## 重建规则

斜切线经过的每个周期单元都映射回同一 XY 单胞。完全重合的相位优先使用配准锚点所在的周期，相邻周期的有效像素可补齐缺失数据。诊断包含直接覆盖、重复补齐、推断比例及重复测量的标签差异。对缺少实测边界的部分，程序按平面中的 GDS 边界和边缘法向借用附近的已测剖面，再将指定切线上观察到的材料界面平滑传递到近邻。

材料轮廓用连续材料场表示，保留已标注像素中心的材料。在真实灰度图上，只有两侧具有清晰、稳定对比的已确认边界才会使用灰度微调，候选位移上限为源图 0.3 像素。离开 TEM 切线的剖面继续受 GDS 平移、法向和连通关系约束。只有一张截面时，程序会保留周期或切线匹配中的等价候选，局部形貌仍按已测剖面推断。

VTP 从连续材料场提取各材料之间的共用三角界面。采样步长与体素输出分开，可通过工程字段 `surface_spacing_nm` 或 `build --surface-step DX DY DZ` 设为指定值。程序也合并满足边界和面积检查的共面三角组。`volume.npz` 保存按体素步长采样的材料标签，适用于需要规则网格的程序。用 `build --surface voxel` 可生成原来的体素贴面版本作对照。

## 不打开界面的调用方式

```powershell
uv run tem-gds demo examples/synthetic
uv run tem-gds prepare examples/synthetic/headless.json --out verify-output/headless/project.json
uv run tem-gds build verify-output/headless/project.json --out verify-output/headless/structure --format npz --format vtp
uv run tem-gds build examples/synthetic/full.json --out verify-output/full
uv run tem-gds sweep examples/synthetic/full.json examples/synthetic/scan.json --out verify-output/scan
```

也可直接在 Python 中调用。`reconstruct` 可接收工程文件路径或 `Project`，`prepare_project` 可接收掩膜数组、掩膜文件，或 TEM 图像与材料颜色表/灰度种子。调用 `detect_period` 和 `suggest_cut` 可先查看候选；当输入不足以确定唯一配准时，`RegistrationNeedsConfirmation.suggestion` 提供候选及原因。只有显式允许时才采用有歧义的最佳候选。 [原始文件自动配准的输入示例](examples/synthetic/headless.json)

```python
from tem_gds import detect_period, reconstruct, run_sweep

period = detect_period("examples/synthetic/segmented.gds")
result = reconstruct("examples/synthetic/full.json")
s, z, labels = result.section(direction="orthogonal")
points, triangles, material_a, material_b = result.mesh
result.export("verify-output/python-model", formats=("npz", "vtp", "lsf"))
run_sweep(result.project, {"values": {"cd_x_nm": [-12, 0, 12]}, "formats": ["npz"]},
          "verify-output/python-scan")
```

`build --format npz` 可仅导出体素。`build --variant params.json` 可指定一个工况，其 JSON 直接包含下表中的字段。`sweep` 接收 `values` 和 `formats`。每项参数可提供显式列表，或使用 `{"start": 200, "stop": 240, "count": 3}` 等间距取值。重复值会合并，参数列表按笛卡尔积生成工况。

| 参数 | 含义 |
| --- | --- |
| `period_x_nm`、`period_y_nm` | 新单胞周期。同步缩放对应方向的基准平面坐标。 |
| `cd_x_nm`、`cd_y_nm` | 周期缩放之后的总 CD 偏置。正值沿 GDS 多边形的外法向扩大。用于沟槽版图时，正值扩大的是沟槽。 |
| `depth_nm` | 刻蚀深度。以工程指定的标记顶面为参考，调整标记深度带。 |
| `left_angle_deg`、`right_angle_deg` | 左右侧壁的斜率增量 `tan(输入角度)`。正值使多边形向下外扩，固定沟口。 |
| `film.<ID>.nm` | 指定材料 ID 在参考柱的目标垂直膜厚。该膜在每个 XY 柱中应为单一连续区段。 |
| `bf_segment_period_nm`、`bf_segment_width_nm` | BF 参照截面有效且单胞沿线只有一个全宽分段时，分别指定分段节距和绝对宽度。只填一个时保留另一个的基准值。 |
| `bf_rib_width_bias_nm` | BF 硅条纹横向宽度改变量。正值扩大硅区，适用于两种 GDS 图形含义。 |

例如 `{"values":{"cd_x_nm":[-24,0,24],"depth_nm":[200,220,240]},"formats":["npz","lsf"]}` 会生成 9 个工况。`manifest.csv` 保存输入和重切得到的参考尺寸。某组参数失败时，清单保留具体原因，并继续处理其他工况。相同基准、参数及格式的已完成工况可复用。

## 输出文件

| 文件 | 用途 |
| --- | --- |
| `volume.npz` | `labels[z,y,x]` 为 `uint16`，体素原点 `origin_nm` 位于低坐标角点，`spacing_nm` 采用 XYZ 顺序。 |
| `interfaces.vtp` | 可用 ParaView 读取。连续界面的每个三角形记录 `material_a` 和 `material_b`，面法向从前者指向后者。65535 表示单胞外部。 |
| `import_lumerical.lsf` 和同目录材料文件 | 整个文件夹作为一个导入包。连续模式使用索引化的双精度顶点和三角面重建 Lumerical 实体。分材料 STL 也随包导出，供其他 CAD 工具使用。 |
| `metadata.json` | 坐标变换、切线、材料表、实际周期和重建诊断。 |

在 Lumerical FDTD 的 Layout 模式打开导出的脚本并运行。脚本使用同目录的几何文件并创建独立对象组。连续导入会检查各材料的封闭性，需要精确复现体素时，可在连续模式脚本中显式设置 `tem_use_smooth=0` 选择合并长方体。取消脚本末尾 `save` 的注释可保存几何 `.fsp`。脚本控制台会列出无法匹配的材料，并使用 `n=1` 占位。运行光学仿真前在 FDTD 中赋予这些对象实际材料并设置光源和边界。

## 图像来源与复测

- BF 分段验证使用独立解析几何，涵盖两种分段拓扑、普通位置及分段中心的 TEM 输入、灰度稀疏笔划及两套几何 FSP。 [分段 BF 验证报告](docs/validation/bf-segmented/README.md)
- Coventor SEMulator3D 9.3 生成了一套配准盲测。发布包附有名义版图、工艺截面、标尺及冻结中心单胞标签。可直接重建，也可复算整胞和留出截面的评分。 [Coventor 算例说明](examples/coventor/README.md)
- 连续重建验证对比了弯曲侧壁的体素贴面和连续网格、冻结 Coventor 工况的新版评分和 HOYA 灰度截面。可用 `uv run python examples/continuous_validation.py verify-output/continuous-validation` 复算解析几何试验。 [连续重建验证报告](docs/validation/continuous/README.md)
- 复杂双周期验证包含环孔、跨 XY 边界的横桥、交错岛、非直角多边形和切线避开图形的对照组。 [复杂双周期验证报告](docs/validation/complex-2d/README.md)
- Wu 等发表的 Si/SiO₂ 多层 TEM 随 [实图例](examples/real/wu-photonics-fig5.jpg)提供，原图按比例缩放至宽 550 像素。自动化测试裁取其中一个面板检查灰度分区。 [论文原图，Photonics 9(9), 665，图 5](https://doi.org/10.3390/photonics9090665) · [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)
- HOYA 公开文献提供实际的多层反射膜标记 TEM 和双轴标尺。历史验证把反射膜整体作为一层，并用理想圆形 GDS 演示配准。 [HOYA，JP2024114710A，第 25 页图 6](https://patentimages.storage.googleapis.com/90/af/f7/9cf83804a43281/JP2024114710A.pdf#page=25)
- [Jiang 等，Micromachines 16(8), 876，图 2–3](https://doi.org/10.3390/mi16080876) 提供分段标记和膜堆工艺的背景。合成演示模型由本项目独立生成。

```powershell
uv run python -m unittest discover -s tests -v
```
