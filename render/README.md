# 人工分镜媒体编译器

在仓库根运行。需要 Python 3.11+、同一发行构建的 FFmpeg/ffprobe（已验证 9.0.2 full build）、libx264、AAC、libass 和可显示中文的本机字体。默认从 PATH 找工具，环境变量 `FFMPEG`、`FFPROBE` 可分别指定可执行文件。全部编码使用 CPU。

## 从样例到成片

```powershell
python -m render.fixtures.generate demo --speech
python -m render inspect demo/storyboard.json --revision 7
python -m render export demo/storyboard.json --revision 7
python -m render preview demo/storyboard.json --revision 7
python -m render.fixtures.verify demo
```

`--speech` 使用 Windows 已安装的中文桌面语音。省略它可在其他系统生成定频测试音代替朗读。样例的背景、声调、声尾帧和网格均由脚本生成。演示分镜在 `fixtures/storyboard.json`，生成器写入逐句实测的结束时间。

导出返回 JSON，含 `revision`、`mp4`、`srt`、`draft_json`、`measured_duration_ms`、`video_end_ms`、`audio_end_ms` 等。错误返回退出码 2，诊断 JSON 写 stderr。产物在 `demo/exports/7/export-<hash>/`，预览在同级 `preview-<hash>/`。把返回的草稿替换下例中的路径即可回读；移动项目时保留其相对素材目录。

```powershell
python -m render inspect demo/exports/7/export-<hash>/draft.json --project-root demo --revision 7
```

## 服务端调用

```python
from render import render_snapshot

result = render_snapshot(
    snapshot, project_root=project_directory,
    output_root=project_directory / "exports",
    revision=requested_revision, preview=False,
)
```

工作进程传入已读出的指定版本字典、项目根、产物根及期望版本，调用返回后登记三件套。CLI 与 Python 入口使用同一编译器。服务端可将 CLI 作为独立任务进程调用。版本不符、素材改变、无效切点、配音超长或时长越界均会停止发布。每次用独立临时目录编码，通过探测和指纹复核后在同一文件系统内改名发布。相同快照、编译器与 FFmpeg 版本复用已核验的产物。草稿里的 `release` 记录输出指纹、实际音乐增益及质检结果，编辑后另存新版本再导出。

### v1 输入

所有毫秒字段均为整数，区间左闭右开。素材是本地文件。每个被引用的素材都要在 `assets` 表列出。

| 字段 | 约定 |
| --- | --- |
| `schema_version`、`revision` | 协议版本 1、正整数分镜版本 |
| `assets` | 素材 ID 到 `{"path":"assets/ep1.mp4","sha256":"..."}` 的映射。路径相对于 `project_root`。首份人工分镜可省略 SHA-256，发布稿保存所用素材的摘要 |
| `canvas_asset_id` | 按第一集旋转和 SAR 校正后的显示比例定画布，与分镜播放顺序无关。其他素材等比缩放、居中补黑边 |
| `segments[]` | 顺序即拼接顺序。每段含唯一 `segment_id`、`mode`（`original` 或 `narration`）、`asset_id`、`source_in_ms`、`source_out_ms`。源入出点相对于原片起点。默认取完整视频区间 |
| 解说音轨 | `voice_asset_id` 指一段从段首开始的独立人声，可含静音。提供 `voice_gain_db`（默认 0）、`source_gain_db`（默认 −30）。源片无音轨时补静音。配音长于画面会报段 ID 和超长毫秒数 |
| `cues[]` | 解说段必填，每句含段内 `start_ms`、`end_ms`、`text`。按时间排序且互不重叠。原声段和尾帧均不产生解说字幕 |
| `boxes[]` | 可选，每个时间区间含段内 `start_ms`、`end_ms` 和 `rect: [x,y,width,height]`。坐标为**校正旋转后的可见源画面**中的 0–1 比例，尚未加输出黑边。分析端先从代理去掉黑边并换算到该坐标。双行可用两个同时有效的框，移动时另给区间 |
| `bgm` | `null` 表示无配乐。其余情况含 `asset_id`，可传曲内 `offset_ms`、可循环区间 `loop_start_ms` / `loop_end_ms`、拼接时轴 `start_ms`、`gain_db`、`fade_in_ms`、`fade_out_ms`、`crossfade_ms`、`duck_ratio`、`duck_threshold`、`auto_level`。已校准的外部增益用 `auto_level: false` |
| `outro` | 可省略或为 `null`。视频尾帧含 `asset_id`，可选源入出点，默认整段。音轨策略 `audio: "keep"`（默认）或 `"mute"`。静音素材自动补轨 |
| `render` | 可选 `fps`（10–60 整数，默认 25）、`max_edge`（默认 1920）、`preview_edge`（默认 640）、`font`（字体家族，默认 Microsoft YaHei）、`box_expansion`（按字框高度，默认 0.15） |

解说段的框外扩、裁边后局部模糊，再把句子烧录到当前框组中心，无框时使用安全区。原声段直接取源画面及源音。配乐默认从首个解说段开始，短曲循环处交叉淡化。解说段以人声作侧链，原声段以原音作侧链。默认用同时有声的 400 毫秒响度窗口（每 100 毫秒取样）校准已避让的音乐，人声约高 3 dB，再叠加用户增益。尾帧前淡出音乐，尾帧只保留指定音轨。

各切点按累计时刻量化到输出帧，音轨统一到双声道 48 kHz。拼接后的画面和完整混音分别应用一次 `setpts` 和保调 `atempo`。SRT 将相同句界独立乘 10/11。发布前探测 H.264/AAC、容器实长、尺寸、帧率、流起止及字幕末点。导出的正文与尾帧之和须在 132–528 秒，成片实测须在 120–480 秒，流尾与目标时间允许一帧误差。预览也可编译不足两分钟的草稿。

## 复验内容

`render.fixtures.verify` 从正常入口渲染，解码后逐句检测烧录起止，和 UTF-8 SRT 比对。它比较开场与源画面、框内像素、移位后的旧框及台标，检查旋转且非方形像素的静音集、首尾声调及最后一帧，并比较预览/正式版的 AAC 数据和 SRT。另生成无尾帧的 120 秒版、无声尾帧的 480 秒版，验证各超出拼接边界 1 毫秒时拒绝发布、重开草稿复用、错误版本和陈旧指纹被拒绝。复验结果为标准输出 JSON，各版本三件套保存在样例项目的 `exports/`。
