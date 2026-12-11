# 分段 BF 标记重建验证

这组算例使用独立解析几何生成灰度 TEM、材料掩膜和留出真值。主周期为 2262.74 nm，标记深度为 280 nm。SOD 切槽沿条纹的节距和名义宽度为 500/50 nm，Si 横桥为 350/105 nm。上方依次为 5.1 nm SiO₂、15.8 nm Si₃N₄ 和 170 nm 光刻胶。上述名义尺寸用于设计合成工况。

每种拓扑有两张独立输入，一张 TEM 穿过同时含 Si 和 SOD 的普通相位，另一张穿过全深切槽或横桥中心。GDS 把单胞放入 45° 旋转的三乘三引用阵列。解析真值为 Si 台引入随深度变化的左右壁，并让纵向桥槽尺寸偏离名义 GDS。这样可以测出 TEM 可约束的横向 CD 误差，同时保留当前输入无法直接约束的纵向宽度差异。

## 结果

| 普通相位 TEM 输入 | 通用 | 分段 BF |
| --- | ---: | ---: |
| SOD 切槽，留出 YZ 中的标记材料一致率 | 89.55% | 98.06% |
| SOD 切槽，留出 XY 中的标记材料一致率 | 95.03% | 98.84% |
| SOD 切槽，切槽宽度平均绝对误差 | 51.91 nm | 9.69 nm |
| Si 横桥，留出 YZ 中的标记材料一致率 | 77.77% | 95.43% |
| Si 横桥，留出 XY 中的标记材料一致率 | 88.36% | 97.61% |
| Si 横桥，留出桥内 XZ 中的标记材料一致率 | 52.49% | 100.00%（四舍五入） |
| Si 横桥，横桥宽度平均绝对误差 | 77.79 nm | 15.99 nm |

两种模型的普通相位留出横向 CD 平均绝对误差分别在 1.19 nm（切槽）和 1.21 nm（横桥）附近。三层膜的采样厚度为 5.0、16.0 和 170.0 nm。两种解析工艺中，留出的五个标记深度样点都正确恢复了桥槽中心材料。纵向尺寸仍由名义 GDS 提供，因此分段 BF 结果的残差主要来自设定的 GDS 与解析真值宽度差。

两张中心相位 TEM 都只在标记深度范围显示一种材料。分段 BF 对这两种输入返回 `insufficient_reference`，延续可见膜堆，并报告需要补充覆盖普通条纹的 TEM。其留出 YZ 一致率为 11.91% 和 34.57%，这些数值描述的是缺少横向参考时的输出。

对照图的三行分别为留出 XZ、YZ、XY 截面。 [Si 横桥](results/bridge-ordinary/comparison.png) · [SOD 切槽](results/slot-ordinary/comparison.png) · [仅横桥 TEM](results/bridge-segment/comparison.png) · [仅切槽 TEM](results/slot-segment/comparison.png)

完整数据在 [metrics.json](results/metrics.json) 和 [metrics.csv](results/metrics.csv)。准备阶段的真值和输入均记录 SHA-256，运行阶段逐一检查冻结值。另附 [分段节距与宽度独立扫描清单](scan/manifest.csv)。

## 灰度 TEM 稀疏笔划分区

在两张普通相位的 453 × 570 像素灰度图上，各用七条单像素宽的人工选定笔划标出六种材料。每张图标注了 1,302 个像素，约占画面的 0.50%。用程序的种子分区算法生成整张材料掩膜，再以该掩膜运行连续分段 BF 重建。冻结掩膜用于事后计算像素一致率。

| 算例 | 像素一致率 | BF 状态 | 留出 YZ 材料一致率 | 留出横向 CD 平均绝对误差 |
| --- | ---: | --- | ---: | ---: |
| SOD 切槽 | 99.552% | 可重建 | 97.71% | 4.91 nm |
| Si 横桥 | 99.567% | 可重建 | 95.09% | 4.74 nm |

两张分区图的薄膜厚度中位数均为 5、16 和 169 nm，冻结标签的对应值为 5、16 和 170 nm。笔划坐标、原始一致率和留出指标见 [灰度分区记录](results/grayscale_strokes.json)。

## Lumerical 几何复核

两个普通相位的连续模型均从双精度索引面导入 Lumerical FDTD 2025 R2，并保存和重新打开。所有原生顶点与导出的坐标在 \(10^{-8}\) nm 容差内一致。5 个固体的闭壳均通过索引网格检查。标准二进制 STL 的部分材料受单精度量化影响，Lumerical 脚本默认读取双精度索引几何。SOD 和光刻胶的折射率仍为几何占位的 \(n=1\)，本次未运行光学求解。

- [切槽 FSP](../../../examples/bf-segmented/slot/bf_smooth.fsp) · [验证记录](native/slot/native_verification.json)
- [横桥 FSP](../../../examples/bf-segmented/bridge/bf_smooth.fsp) · [验证记录](native/bridge/native_verification.json)

## 复现

在程序根目录执行以下命令。准备步骤在新目录生成数据，评分步骤校验冻结输入的 SHA-256。

```powershell
uv run --locked python examples/bf_segmented_validation.py prepare verify-output\bf-segmented-new
uv run --locked python examples/bf_segmented_validation.py run verify-output\bf-segmented-new --mesh
uv run --locked python examples/bf_segmented_validation.py strokes verify-output\bf-segmented-new
```

与报告对应的冻结输入也随包提供。[普通横桥](inputs/bridge-ordinary/project.json)、[普通切槽](inputs/slot-ordinary/project.json)、[横桥中心](inputs/bridge-segment/project.json)和[切槽中心](inputs/slot-segment/project.json)均可直接打开；同目录的 `generic.json` 使用相同输入运行通用重建。`truth/` 供评分使用。`--mesh` 为两个普通相位的分段 BF 算例另行生成三角面和 Lumerical 几何导入资产。本验证使用合成材料掩膜与灰度图评估重建几何，原始晶圆图的分区精度和光学响应需另行测量。
