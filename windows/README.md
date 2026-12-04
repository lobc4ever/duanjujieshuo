# 短剧解说 Windows v1.0.0

将安装包完整解压到本机的短路径，如 `C:\Duanju-v1`。支持 64 位 Windows 10/11，使用机器已有的简体中文桌面语音和微软雅黑。程序自带 CPython 3.12.10、业务 wheel、CLI、工作进程和编译后的工作台。

1. 从解压目录打开终端，执行 `.\setup.cmd`。首次安装从 PyPI、Gyan 和 Hugging Face 获取锁定的 CPU 依赖、媒体工具和中文识别模型。为下载和安装预留至少 3 GiB，另为项目素材、代理和导出留出空间。
2. 执行 `.\duanju.exe doctor`。它会加载 ASR/OCR 模型、实际合成一句中文，并检查媒体工具、字体、磁盘、工作台及任务入口。成功返回 0，失败时 JSON 给出具体检查项。缺少中文语音时在 Windows 语言设置中安装简体中文语音。
3. 新建 UTF-8 的 `input.json`，按集序填写本地文件。以下示例按人工分镜建稿，自动建稿可在下一步命令加 `--auto`。

```json
{"request_id":"first-cut-01","source":{"files":["D:/剧集/01.mp4","D:/剧集/02.mp4"]}}
```

```powershell
.\duanju.exe draft --input input.json --wait --json
.\duanju.exe open 项目ID --json
.\duanju.exe status 项目ID --json
.\duanju.exe export 项目ID --rev 版本号 --wait --json
.\duanju.exe stop
```

在同机浏览器打开建稿或 open 命令返回的 `workbench_url`。自动流程通过 `vision next/frames/submit` 让当前智能体读帧，命令行帮助列出参数。工作台与 CLI 使用同一版分镜。MP4、SRT、草稿的返回路径相对项目目录 `%LOCALAPPDATA%\Duanju\projects\项目ID`。停止后再次查询即可重启。移动安装包前先停止服务，项目数据保存在独立目录。长路径项目可在启动前设置短的 `DUANJU_HOME`。

在离线机器上，将清单中的 wheel、FFmpeg 原始 ZIP（文件名 `ffmpeg-release.zip`）及指定快照的四个 ASR 文件放入同一缓存目录，执行 `.\setup.cmd --cache D:\DuanjuCache`。安装按 SHA-256 校验，完成后运行本地项目无需联网。缓存校验失败可替换对应文件再运行。查看锁定版本和摘要请打开 `resources.json` 和 `requirements.lock`。普通网盘分享和开放平台分享由 MULTICA-84 跟踪。

## 从源码构建

用 Windows 的 Python 3.12，在缓存目录放入 `resources.json` 列出的 Python embeddable ZIP 和 pip wheel，运行 `python windows/build.py 缓存目录 duanju-windows-x64.zip`。脚本将源码构建为 wheel，打包预编译工作台，并验证两个引导组件的 SHA-256。
