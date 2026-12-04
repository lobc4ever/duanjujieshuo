# 百度来源适配（协议 v1）

此模块只负责来源接入。独立入口为 `python -m providers.baidu`，Python 3.10+，生产代码仅用标准库。主 CLI/API/worker 可以直接调用 `providers.baidu.provider.SourceProvider`，不需要启动另一个服务。Windows 授权只存在 Windows Credential Manager 的 `duanju/baidu/v1/<account>` 条目中。

## 操作

在仓库根目录运行：

```powershell
python -m providers.baidu auth --account producer
python -m providers.baidu parse --input request.json
python -m providers.baidu list --account producer --app-id YOUR_APP_ID --input request.json
python -m providers.baidu fetch --account producer --app-id YOUR_APP_ID --input request.json --project-dir ./projects/p17 --ffprobe C:/tools/ffprobe.exe
```

`auth` 在本机隐藏提示中接收 OAuth access token 和有效小时数；不把 token 作为命令参数或 JSON 文件字段。0 小时表示到期时间未知，仍由远端校验。授权失效需要重新运行 `auth`；首版不保存 client secret，不自动刷新。`logout --account producer` 删除该账号条目。不要将 token、Cookie 或完整授权回调发到任务评论。

请求文件是 UTF-8 JSON：

```json
{
  "project_id": "p17",
  "text": "分享文案 https://pan.baidu.com/s/1EXAMPLE_LINK 提取码:abcd",
  "source_kind": "ordinary_share"
}
```

示例链接不可用于实测。`source_kind` 为 `ordinary_share` 或 `open_platform_share`，仅用于验收记录，不会授予权限。`extraction_code` 可显式覆盖文案中的码。多个分享返回 `SHARE_SELECTION_REQUIRED` 和去码候选链接，调用方选定一个后重试。支持 `pan.baidu.com`、`yun.baidu.com` 的 `/s/1…` 与 `/share/init?surl=…`，不跟随任意短网址。

`list` 返回文件 ID、名称、大小、集号与建议顺序。第 1、2、10 集按数字排序，支持中文集号。缺首集、重复集号、无法识别集号返回 `EPISODE_ORDER_REQUIRED` 和完整候选。人工确认后在同一请求里加 `"ordered_ids": ["101", "102"]`；该列表同时明确首集、重排和排除预告。不能重复 ID 或引用清单外的文件。每次 fetch 重新列集并校验下载元信息，避免信任过期候选。

## 服务集成契约

```python
from pathlib import Path
from providers.baidu import BaiduProvider, ProviderError
from providers.baidu.credentials import WindowsCredentialStore

provider = BaiduProvider(WindowsCredentialStore(), account="producer", app_id="YOUR_APP_ID")
try:
    ref = provider.resolve(text, extraction_code=None)
    candidates = provider.list(ref)
    manifest = provider.fetch(ref, candidates, project_id, Path(project_dir), ordered_ids=ordered_ids, progress=on_event)
except ProviderError as error:
    source_state = error.public(project_id)
```

每个实例属于一个来源操作，勿跨账号或线程复用。调用者负责将状态和事件写入现有项目数据库；本模块不创建新项目或修改分镜。`project_dir` 必须由服务根据已授权项目 ID 解析，不能直接信任网页传来的任意路径。已存在的来源文件若属于其他项目会拒绝覆写。

成功的 `source-manifest.json`：

```json
{
  "schema_version": 1,
  "project_id": "p17",
  "source_type": "local",
  "origin": "ordinary_share",
  "state": "ready",
  "files": [{
    "file_id": "101", "position": 1, "episode": 1,
    "name": "第1集.mp4", "path": "assets/identity.mp4", "size": 1234,
    "sha256": "sha256:...", "media": {"streams": [], "duration": "12.0"}
  }]
}
```

真实清单带实际流探测数据。`position` 是最终人工确认后的顺序；`episode` 保留文件名推断值，可能为空或与 position 不同。下载资产路径相对 project_dir，按内容身份命名以防远端文件名越界和同名覆盖。将 `files` 按 position 交给本地导入；后续标准化、代理生成由本地链路负责。

`progress` 收到字节事件 `{file_id, completed, total, unit:"bytes"}`，以及每集通过校验后的 `{state:"asset_ready", project_id, asset}`。每集完成即原子保存清单，可独立预览。`fetching` 清单只含已核验的文件，不能把未完成选集当成完整剧情素材。项目导入锁和单文件内核锁会拒绝同目录并发下载；进程退出自动释放锁，锁文件可保留。

临时文件只有在来源、稳定 ID、大小、云端 hash、修改时间匹配，且上次响应提供 Range 支持和强 ETag 或 Last-Modified 时才续传。Range 请求带 If-Range，并检查 206 的起止和总大小、响应校验标识。返回 200 会从头覆盖临时文件。网络故障限次退避，可重新执行原请求继续。完成后检查字节数、计算本地 SHA-256、用 ffprobe 确认视频流，再同盘改名和写核验回执；回执可避免重启后重复下载。续传元数据不保存 URL、提取码或 token。ffprobe 不可用或探测失败时保留临时文件但不发布。

**百度当前文档明确云端 MD5 不代表文件真实 MD5**，因此只将其作为远端身份之一，不与本地原始 MD5 比较。本地 SHA-256 是产物指纹；有可信的预期 SHA-256 时，底层 `Downloader.fetch(expected_sha256=...)` 可额外核对。SHA-256 自计算本身不构成与制作方原件一致的外部证明。

## 回到同项目接入本地文件

`AUTH_REQUIRED`、`AUTH_EXPIRED`、`LOCAL_IMPORT_REQUIRED`、`SHARE_UNAVAILABLE`、`EXTRACTION_CODE_INVALID`、`DISK_FULL` 等均保留 project_id，返回 `needs_action`、具体错误和 `attach_local_files` 下一步。CLI 另写 `source-status.json`，包含现有已完成素材；不删除 assets 或草稿。stdout 只有一个最终 JSON，字节/单集事件输出 stderr。退出码 0 成功、2 需人工处理或输入错误、3 可重试。不要记录 HTTP 原始请求、响应、异常对象或凭据；模块只输出受控错误文案和数字错误码。

通过官方客户端取得原片后，将本地文件按确认顺序接回原项目：

```json
{"project_id":"p17","files":["D:/原片/第1集.mp4","D:/原片/第2集.mp4"]}
```

```powershell
python -m providers.baidu local --input local-request.json --project-dir ./projects/p17 --ffprobe C:/tools/ffprobe.exe
```

也可调用 `attach_local_files(project_id, project_dir, files, probe=...)`。本地文件保持只读，记录其绝对路径、指纹与流信息，原来已下载的资产继续保留。导出的可搬运草稿应由项目层复制/重定位这些引用。

如果用户已自行转存且账号有盘内读取权限，可以用 `list-drive` / `fetch-drive` 和 `{"project_id":"p17","directory":"/已转存/短剧","ordered_ids":["..."]}` 接续；该入口只读指定盘内目录，不自动转存分享、不操作用户其他目录，验收来源记为 `authorized_drive`。

## 权限和验收边界

实现依据 2026-12-03 读取的官方现行文档：

- [分享服务接入指南](https://pan.baidu.com/union/doc/基础网盘服务/文件分享服务新/接入指南/)：分享服务需要企业认证、购买和开通对应权限。
- [提取码验证](https://pan.baidu.com/union/doc/基础网盘服务/文件分享服务新/分享提取码验证/)、[文件列表](https://pan.baidu.com/union/doc/基础网盘服务/文件分享服务新/查询分享文件信息/)：multipart POST，使用 appid、OAuth token、short_url 及内存中的 spwd。
- [分享下载地址](https://pan.baidu.com/union/doc/基础网盘服务/文件分享服务新/获取分享下载地址/)：SHA-256 签名、单文件下载、use_traffic=0；大文件/目录可能要求转存。
- [盘内列表官方 SDK](https://github.com/baidu-netdisk/baidu-drive-sdk-go/blob/main/baidudriver/api/file_list.go)、[下载官方 SDK](https://github.com/baidu-netdisk/baidu-drive-sdk-go/blob/main/baidudriver/api/download_file.go)。

旧[帮助中心答复](https://help.baidu.com/question?class=0&id=1002156&prod_id=257)限定开放平台创建的分享；当前新服务文档已改为上述 apaas 接口。两者不能据此推定实际账号一定能下载普通分享。分别用真实账号和制作方样片验证，并记录实际分享来源、应用权限、错误码和操作结果。实现和离线测试通过不代表真实普通分享全自动下载已验收。

待准备：已授权的自有应用 app_id、分享权限、本机 OAuth 授权、真实开放平台分享和普通带码多集分享、同源本地文件及预期文件摘要。依次运行列集、人工选集、下载、错误提取码、失效分享、过期授权、中断续传、客户端本地接回。授权只在本机输入；真实链接和提取码使用未提交的本地请求文件。

```powershell
python -m unittest discover -s tests -p test_baidu_provider.py -v
python -m providers.baidu.verify --ffmpeg C:/tools/ffmpeg.exe --ffprobe C:/tools/ffprobe.exe --work-dir ./validation-work --report ./validation-report.json
```

第二个命令使用测试图案生成有声 MP4，添加合法 free box 扩展到约 64 MiB，在本机 HTTP 服务中验证续传、SHA-256、真实 ffprobe、逐集清单、本地接回和一次性 Windows 凭据写读删。服务在命令退出前关闭；吞吐是本地 HTTP 加磁盘、校验、探测的综合值，不能当作百度网络速度。测试产物不提交仓库。
