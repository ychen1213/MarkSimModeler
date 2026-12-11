# 复杂双周期 GDS 验证

输入为 248 × 176 nm 的双周期版图和一个已标注的合成 TEM 截面。重建与真值均在 2 nm 网格比较。每个真值体在重建体素写出并计算 SHA-256 后才采样。参考结构来自独立解析工艺模型，包含 CD 偏差、侧壁过渡及两层跟随表面起伏并保持固定 Z 向厚度的薄膜。

体积和截面的 IoU 均为硅、氧化硅、氮化硅三种材料的算术平均。留出截面排除了与输入 TEM 共用的体素列。

| 算例 | 输入 TEM 像素吻合率 | 体积平均 IoU | 两个留出正交截面 IoU | 硅连通分量（真值 / 重建） |
| --- | ---: | ---: | --- | ---: |
| [环孔](ring_hole/xy-topology.png) | 98.81% | 0.945 | [0.853](ring_hole/comparison/held_out_01.png) / [0.928](ring_hole/comparison/held_out_02.png) | 1 / 1 |
| [跨周期桥接](seam_bridge/xy-topology.png) | 99.38% | 0.952 | [0.826](seam_bridge/comparison/held_out_01.png) / [0.945](seam_bridge/comparison/held_out_02.png) | 1 / 1 |
| [交错岛](staggered_islands/xy-topology.png) | 98.77% | 0.818 | [0.948](staggered_islands/comparison/held_out_01.png) / [0.609](staggered_islands/comparison/held_out_02.png) | 3 / 3 |
| [非曼哈顿多边形](oblique_polygons/xy-topology.png) | 99.28% | 0.973 | [0.982](oblique_polygons/comparison/held_out_01.png) / [0.980](oblique_polygons/comparison/held_out_02.png) | 2 / 2 |
| [切面错过全部图形边缘](no_edge_cut/xy-topology.png) | 100.00% | 0.564 | [0.486](no_edge_cut/comparison/held_out_01.png) / [0.557](no_edge_cut/comparison/held_out_02.png) | 3 / 0 |

## 可观察的差异

- 环孔在 z = 15 nm 保留一个硅环以及两个彼此分离的非硅区域。检测点覆盖环孔中心、环壁和外部。
- 跨周期桥接在周期拼接后形成一个硅连通分量。沿 X / Y 接缝的相邻硅体素数为真值 54 / 31，重建 55 / 31。
- 交错岛重建了第三个岛的位置。它的硅顶面采样中心为 33 nm，真值为 17 nm。穿过该岛的留出切面平均 IoU 为 0.609。
- 负对照中，TEM 记录的是平整膜堆。算法诊断未找到实测边缘，并延续该膜堆。参考结构在 z = 15 nm 有三个岛，重建在该高度没有硅岛。

各算例自带 [GDS、TEM、材料掩膜、解析真值与工程](../../../examples/complex_2d)。运行 [批量复现脚本](../../../examples/complex_2d/run.py) 可重新生成体素和三角面。完整指标及诊断保存在 [summary.json](summary.json)。
