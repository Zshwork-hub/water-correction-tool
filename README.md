# Hydro D8 · QGIS 水文网络检查

在 QGIS 中检查 D8 流向栅格，定位闭环、首次离开掩膜的位置，以及能在域内到达指定断面的上游区域。**只读输入，不自动改写流向。**

[安装与参数](qgis_plugin/README.md) · [合成示例](scripts/create_demo.py) · [开发与测试](docs/项目总说明.md) · [Windows 桌面版](https://github.com/Zshwork-hub/water-correction-tool/tree/desktop)

![7 × 3 合成示例。九个起点汇入左侧双格环，三个起点经掩膜外的格子再进入有效域，其余八格在域内到达出口。](docs/assets/d8-example.svg)

上图只有 **2 格**互相指向，但有 **9 个起点**最终进入这个环。另一侧的 3 条路径虽然也能到达出口，却必须先离开掩膜。两个工具分别回答这两类问题。

| 在处理工具箱搜索 | 适合解决的问题 | 主要输出 |
|---|---|---|
| **检查流向网络（D8）** | 哪些格子成环？有多少上游格子受到影响？ | 闭环面、逐格箭头、待核查点、分组统计 |
| **检查计算域汇流（Mask 与 D8）** | 哪些路径离域又返回？哪些起点能在域内到达目标？ | 关键位置、上游分区、可达统计、可选参考面差异 |

## 安装

当前插件版本为 **0.2.1**，已在 Windows 的 QGIS 3.44.14 验证。使用 QGIS 自带的 Python、GDAL 和 NumPy，不需要安装桌面版依赖。暂不支持 QGIS 4。

1. [下载 main 源码](https://github.com/Zshwork-hub/water-correction-tool/archive/refs/heads/main.zip)并解压，或克隆本仓库。在仓库根目录运行以下命令，打包只用 Python 标准库。
2. 在 QGIS 打开 **插件 → 管理并安装插件 → 从 ZIP 安装**，选择生成的 `dist/hydro_d8-0.2.1.zip`，不要选 GitHub 的源码压缩包。
3. 在“已安装”中启用 **水文网络检查 Hydro D8** 和 **Processing**，在“处理工具箱”搜索 `D8`。插件不单独添加顶栏按钮。

```bash
python scripts/package_qgis.py
```

## 用示例跑一次

```bash
python scripts/create_demo.py
```

这会在 `dist/demo/` 生成两张虚构的 ASC 栅格。示例坐标系选 **EPSG:3857**，终点编码选 **256 为出域出口**，输出用临时图层即可。

1. **查闭环**：选择 `flow.asc`，其余输入留空。应找到 1 个双格环，影响 9 个起点。打开闭环属性表，选中该记录并缩放，即可查看箭头。
2. **查掩膜**：选择相同流向和 `mask.asc`，有效值选“仅值为 1”，保持域外追踪。20 个有效格中，9 格进入闭环、3 格先离域后重入、8 格在域内到达编码终点。
3. **查断面**：在上一步填入示例目标 `6.5,1.5 [EPSG:3857]`。应有 8 格严格域内可达，包含目标本身。重入路径不计入这 8 格。

## 使用真实数据

- 流向采用 ESRI D8 编码。仅选与输入数据匹配的终点约定，NoData 优先。支持单波段、北向朝上、无旋转的 ASC 和 GeoTIFF。
- 研究范围只限制网络检查的起点。计算域掩膜则决定有效格，允许整格对齐的裁剪窗口。缺失坐标系时请显式指定，不要照搬示例。
- 持久化图层分别输出到新的 GeoPackage，运行说明写入新的 JSON。静态连通性不能直接转换为径流量或水量损失。

详见[输入约定、结果字段和计算上限](qgis_plugin/README.md)。

## 旧版去哪了？

需要画笔、橡皮擦、版本快照或导出订正后的 ASC，请使用 [Windows 桌面版源码](https://github.com/Zshwork-hub/water-correction-tool/tree/desktop) 或 [V2.2.0 EXE 发布页](https://github.com/Zshwork-hub/water-correction-tool/releases/tag/v2.2.0)。插件与桌面程序独立维护，版本号分别计算。
