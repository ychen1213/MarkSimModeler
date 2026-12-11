# Coventor 盲测样本生成

本目录的脚本使用 SEMulator3D 9.3 ModelBuilder 生成独立工艺模型，并从其 VDATA 导出提取一张 X–Z 虚拟截面。截面每个像素的颜色标明对应的材料类别。切面外结构由 SEMulator3D 的工艺步骤生成。

## 直接打开随附示例

[frozen/project.json](frozen/project.json) 与同目录的名义 GDS、虚拟 TEM 和材料掩膜可直接用于桌面工具和命令行。`baseline_volume.npz` 保存历史冻结输出，`truth_volume.npz` 保存 Coventor VDATA 派生的中心单胞标签。复算这些冻结数据只需要本项目的 Python 环境。

```powershell
uv run --locked tem-gds gui examples/coventor/frozen/project.json
uv run --locked tem-gds build examples/coventor/frozen/project.json --out verify-output/coventor-example --format npz
uv run --locked python -m tem_gds.blind `
  --project examples/coventor/frozen/project.json `
  --reconstruction examples/coventor/frozen/baseline_volume.npz `
  --truth examples/coventor/frozen/truth_volume.npz `
  --output verify-output/coventor-example-score --registration supplied_estimate
```

[连续重建复核](../../docs/validation/continuous/README.md)给出同一套输入在连续材料场模式下的评分。

## 运行

在项目根目录执行以下 PowerShell 命令。`--stage` 需要新的 ASCII 路径，供旧版 SEMulator3D 文件 API 使用。脚本继承现有授权环境，并使用本机的 AH53 教学工程启动器及 VoxelXML 读取工具。

```powershell
.\.venv\Scripts\python.exe examples\coventor\run_native.py --stage D:\tem_coventor_new_case --output verify-output\coventor_new
.\.venv\Scripts\python.exe examples\coventor\package_blind.py verify-output\coventor_new
```

已有的 Coventor 工程仅作为本机启动器的来源。新工艺与模型原始结果保存在指定工作目录中。归档的 `.zam` 引用该工作目录，可用上面的命令在新目录重新生成。

## 数据和复核

- `blind_input/` 含 `nominal.gds`、`section.png` 和 `calibration.json`。重建人员只使用这三项，并在读取真值前冻结其工程参数和输出。
- `truth/ValidationSpecimen.vdata` 是 SEMulator3D 导出的原始三周期乘三周期模型，包含原生材料占比和界面平面方程。`native-build.log`、`native_run.json`、原生版图及工艺文件记录生成步骤。
- `truth/volume.npz` 是中心周期的离散材料标签，`labels` 为 ZYX，`spacing_nm` 与低角点 `origin_nm` 为 XYZ。每个体素取占比较大的材料。材料占比各一半时取原生第一材料。远离上表面的空气按图像留边记录到 `volume_metadata.json`。
- `truth/alignment.json` 记录真正的切线位置、图像横向起点和盲测输入的 SHA-256。按其中坐标与栅格规则回切中心周期，可逐像素复现输入图。

工艺采用独立的有偏版图、原生圆角光刻和斜壁刻蚀，随后沉积氮化硅衬膜、平坦化填充氧化物和氧化铪盖层。评价以虚拟工艺的几何为参照。实际工艺参数仍需晶圆测量校准。

## 冻结结果

基线根据盲测输入把 GDS 单胞设为 1600 × 800 nm。两个硅台面的中心确定了 X 向相位。版图给出的等价 Y 切线范围为 120–384 nm，冻结时取中点 252 nm。打开真值后得到 Y = 260 nm，相差 8 nm。原始输入哈希见 [alignment.json](frozen/alignment.json)。

| 比较 | 材料标签吻合率 | 固体各材料平均 IoU |
| --- | ---: | ---: |
| 输入色标图回切 | 100.0% | 100.0% |
| 估计切线与模型真值在同一坐标处比较 | 98.3% | 93.4% |
| 整个 XY 单胞 | 97.4% | 90.9% |
| 留出 Y–Z 截面，X = 800 nm | 94.2% | 83.3% |
| 留出 Y–Z 截面，X = 1200 nm | 97.1% | 89.3% |

整胞以真值的 8 nm 体素中心取样，共 1,220,000 点。IoU 按固体材料分别计算，再取算术平均。两条留出截面都排除了与输入截面相交的体素列。氮化硅衬膜的整胞 IoU 为 70.3%，两条留出截面分别为 48.3% 和 64.7%。相比硅和填充层，衬膜薄，且曲面与侧壁的离面转折更敏感。

冻结输出曾在 Lumerical FDTD 2025 R2 完成几何导入，四个材料对象的外边界与冻结体素一致。HfO₂ 盖层使用 `n=1` 占位，需要从实际材料数据指定光学参数。
