# 水系订正工具 · Windows 桌面版

在地图上对照 SHP 河流线，逐格修订河道和 D8 流向，保存项目、恢复历史或导出 ASC。

**[下载桌面版 V2.2.0](https://github.com/Zshwork-hub/water-correction-tool/releases/tag/v2.2.0)** · [QGIS 插件与诊断工具](https://github.com/Zshwork-hub/water-correction-tool/tree/main)

本分支 `desktop` 保留桌面端及发布后的维护改动。需要与正式版 EXE 对应的源码时，请使用 [v2.2.0 标签](https://github.com/Zshwork-hub/water-correction-tool/tree/v2.2.0)。

## 主要功能

- 加载河道 ASC、流向 ASC 和水系 SHP。
- 河道模式：画笔、橡皮擦、矢量批量修正。
- 流向模式：左键改方向、右键选中像元后应用方向。
- 流向辅助：锁定局部河道、设出口、预览并应用河道流向、预览并应用周边汇流。
- 汇流范围面 SHP：独立加载、边界显示、颜色/线宽设置、面内河道锁定、范围内周边汇流预览和最大距离限制。
- 撤销/重做、版本快照、自动保存、崩溃恢复。
- 中键拖动、滚轮缩放、适配窗口、居中 SHP。
- 配色预设、网格、比例尺、流向箭头、原始对比。
- 画笔/橡皮擦快捷键设置。

## 开发运行

```powershell
python water_correction_tool.py
```

首次运行时请选择工作目录。数据文件不随代码仓库发布，请用户自行加载河道 ASC、流向 ASC 和 SHP 文件。

## 代码结构

- `water_correction_tool.py`：根目录启动入口。
- `water_tool/`：桌面应用业务代码包。
- `tests/`：轻量自动回归测试。
- `docs/`：桌面版说明、历代发布资料、算法研究与设计记录。
- `data/`：本地数据，不随仓库分发。

## 依赖安装

```powershell
pip install -r requirements.txt
```

说明：Tkinter 随 Python 安装提供，不写入 `requirements.txt`。

## 打包

```powershell
python -m PyInstaller water_correction_tool_v2_2.spec --noconfirm
```

当前已验证的发布文件：

```text
dist\水系订正工具_V2.2.0.exe
```

V2.2 桌面版验证资料：

- [工作流测试清单](docs/desktop/v2.2/V2.2工作流测试清单.md)
- [发布说明](docs/desktop/v2.2/V2.2发布说明.md)

## 项目保存与导出

保存项目用于继续编辑，会生成：

- `xxx.waterproj`
- `xxx.waterproj.npz`

其中 `.waterproj` 保存项目配置，`.waterproj.npz` 保存当前编辑后的河道和流向栅格数组。移动项目时请两个文件一起移动。

导出 ASC 才是最终成果输出：

- 当前为“订正河道”模式时，导出当前河道栅格。
- 当前为“订正流向”模式时，导出当前流向栅格。

## 数据文件说明

本仓库不包含实际业务数据。以下文件默认不会提交到 Git：

- `*.asc`
- `*.shp`、`*.shx`、`*.dbf`、`*.prj`
- `build/`
- `dist/`
- `user_data/`
- `.waterproj`、`.waterproj.npz`

## 文档

- [桌面版项目总说明](docs/项目总说明.md)
- [桌面版 V2.0](docs/desktop/v2.0/) · [V2.1](docs/desktop/v2.1/) · [V2.2](docs/desktop/v2.2/)
- [DEM 辅助研究](docs/research/V2.3_DEM辅助方案.md) · [历史设计与实施计划](docs/superpowers/)

批量修改流向后建议复查下游路径。需要检查闭环和汇流范围时，可以搭配主分支的 [Hydro D8 插件](https://github.com/Zshwork-hub/water-correction-tool) 使用。
