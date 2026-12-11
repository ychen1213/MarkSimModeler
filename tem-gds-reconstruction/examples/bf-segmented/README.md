# 带分段的 BF 标记

## 从自己的 TEM 和 GDS 开始

1. 在桌面点「新建 BF 工程」，然后导入 TEM 和 GDS。材料表已预置 Si、SOD、氧化硅、氮化硅、PR 和空气。灰度图可在「修正分区」里沿每层膜内部画种子，默认笔刷为 1 像素。检查分区后标定比例尺，把对应点选在标记顶面，使该点为零高度。材料种类及光学数据按样品资料确认。
2. 在「配准版图」选择长条纹延伸的轴，以及选中 GDS 图层中的图形表示保留的硅还是刻蚀的沟槽。检测后会分别显示横跨条纹的主节距和沿条纹的分段节距。若同一层有多组条纹，用「圈定检测范围…」大致框住其中一组的数个重复结构，程序在框内查找准确周期。
3. 优先使用在同一标记深度能看见硅条和 SOD 沟的截面。程序会建议横跨条纹的切线。候选沿线位置等价时，可按试样实际切片位置调整。
4. 在结果页打开「BF 分段对照」。左图显示普通条纹位置，右图显示横桥或切槽内的对应截面。标题注明哪类位置经过 TEM，哪类位置由版图推断。质量详情可检查从 TEM 掩膜估计的连续膜层厚度。

在 BF 专用模型中，用 TEM 约束普通条纹的横向硅轮廓。版图决定沿线桥槽的名义位置，硅与 SOD 在标记深度内按该分段变化，上覆膜堆延续 TEM 的标注轮廓。只看到整宽横桥或整宽切槽时，结果会标记主条纹的 CD 证据不足。在局部横桥或非直角、多种普通轮廓的版图上，使用通用模式可以继续建模，结果会标明使用的模型。

## 示例和扫描

两个目录都有 `nominal.gds`、`tem_xz.png`、`materials.png` 和可直接打开的 `project.json`。两份 TEM 都是独立解析算例生成的灰度截面。参数参考工作区已有的 BF 分段仿真研究。单胞相对 GDS 世界坐标旋转 45°，长条纹沿单胞局部 Y。

| 工程 | 主周期 | 分段节距 | GDS 分段宽度 |
| --- | ---: | ---: | ---: |
| [硅横桥](bridge/project.json) | 2262.74 nm | 350 nm | 105 nm |
| [SOD 切槽](slot/project.json) | 2262.74 nm | 500 nm | 50 nm |

两者均附有可在 Lumerical 中打开的双精度索引面导入结果。 [横桥 FSP](bridge/bf_smooth.fsp) · [切槽 FSP](slot/bf_smooth.fsp) · [验证方法与指标](../../docs/validation/bf-segmented/README.md)

单个全宽分段时，可独立扫描分段节距和分段宽度。只改变节距时，分段的绝对宽度保持不变。只改变分段宽度时，节距保持不变。下面的扫描生成 4 组体素，可在 `formats` 中加 `"lsf"` 生成对应的 Lumerical 结构。

```powershell
uv run tem-gds gui examples/bf-segmented/bridge/project.json
uv run tem-gds prepare examples/bf-segmented/bridge/headless.json --out verify-output/bf-headless/project.json
uv run tem-gds build verify-output/bf-headless/project.json --out verify-output/bf-headless/structure --format npz --format vtp
uv run tem-gds sweep examples/bf-segmented/bridge/project.json examples/bf-segmented/scan.json --out verify-output/bf-scan
```

Python 也可读取两个分段相位的截面。

```python
from tem_gds import reconstruct

result = reconstruct("examples/bf-segmented/bridge/project.json",
                     variant={"bf_segment_period_nm": 420, "bf_segment_width_nm": 110})
ordinary, bridge = result.bf_sections()
labels_at_bridge = bridge["labels"]
```

原生 GDS、扫描单胞及名义分段值均以工程所用的物理单位为准。样例的 SOD 和 PR 几何已标注，实际光学仿真需要填入对应材料库或测量数据。

整张 GDS 包含多个局部重复区时，`detect_period(gds_path, roi_nm=(xmin, ymin, xmax, ymax))` 可指定检测范围。CLI 原始输入配置支持 `registration.roi_nm`，四个坐标都是 GDS 世界坐标下的 nm。配准通过后，工程保存检测出的单胞及方向。
