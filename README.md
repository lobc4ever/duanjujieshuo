# 短剧解说 · 本地项目服务

在 Windows 的 Python 3.11+ 环境中运行。将同一发行构建的 FFmpeg 和 ffprobe 放入 PATH，或用 FFMPEG 与 FFPROBE 指定路径（DUANJU_FFPROBE 优先）。导出使用 libx264、AAC、libass 和本机中文字体，已验证 FFmpeg 9.0.2 full build。以下命令在仓库根目录的 PowerShell 中执行。

~~~powershell
python -m venv .venv
.\.venv\Scripts\python -m pip install .
.\.venv\Scripts\duanju draft --input request.json --wait --json
~~~

request.json 使用 UTF-8。按文件列表的顺序导入，可以跳过预告。也可以将 source 改为 {"directory":"D:/短剧/原片"}，由服务按文件名中的数字集号排序。

~~~json
{
  "request_id": "试剪-001",
  "source": {"files": ["D:/短剧/第1集.mp4", "D:/短剧/第2集.mp4"]},
  "style": "悬疑"
}
~~~

draft 返回 project_id、job_id 和工作台地址。去掉 --wait 可立即取得回执。打开 workbench_url，选择一集即可拖动播放。地址中的一次性登录票据有效期为五分钟，重新提交同一份请求可取得新的地址。相同 request_id 和载荷复用项目与任务，变更载荷后重用请求号会收到 409。

CLI 自动启动或复用 127.0.0.1:17861 上的服务。数据默认保存在当前用户的 %LOCALAPPDATA%\Duanju 下。可用 DUANJU_HOME 和 DUANJU_PORT 指定独立实例。duanju serve 以前台模式运行，duanju stop 关闭该实例。服务维护一个独立 worker，原片按内容指纹复制到项目的 assets/。下文的 duanju 指已安装的命令，可以激活虚拟环境或使用上面的完整调用方式。

### 选集、编辑与回放

目录中集号重复、无法辨认或缺少第一集时，任务进入 needs_input。status 的 jobs[].error.candidates 给出片名路径、推定集号和字节数。把选定文件写入 ordered.json（格式与 source 字段相同），用 duanju select PROJECT --input ordered.json --wait --json 继续同一任务。已登记素材按稳定 ID 回看。修复文件或 ffprobe 后，可以用 duanju retry JOB --wait --json 重试。

~~~powershell
duanju status PROJECT --json
duanju edit PROJECT --base-rev 0 --patch add.json --json
duanju edit PROJECT --base-rev 1 --patch words.json --json
duanju export PROJECT --rev 2 --wait --json
~~~

初始为版本 0 的空分镜。以下 add.json 从第一集取半开区间 [0, 1500) 毫秒，asset_id 取自 status 的 artifacts。文案、模式和叙事作用分别保存。

~~~json
{"operations":[{"op":"add","segment":{"segment_id":"s01","asset_id":"ep0001","source_in_ms":0,"source_out_ms":1500,"mode":"narration","role":"body","text":"她推开门。","event_ids":[]}}]}
~~~

words.json 可写成如下内容。

~~~json
{"operations":[{"op":"replace_text","segment_id":"s01","text":"门后传来脚步声。"}]}
~~~

### HTTP 和分镜协议 v1

| 调用 | 行为 |
| --- | --- |
| POST /projects | 接收 request_id、source、style、可选 bgm_category 和 outro_path，返回 202 |
| GET /projects/{id} | 在一次读事务中返回 revision、draft、jobs、artifacts 和 event_watermark |
| GET /projects/{id}/events?after=N | SSE 的 id 和 JSON seq 是同一递增水位。重连从 after 与 Last-Event-ID 较大者之后补读。seq 跨项目分配，允许跳号 |
| GET 或 HEAD /projects/{id}/artifacts/{aid} | 按已登记 ID 读取文件，支持字节 Range。快照含播放 URL、SHA-256 和原片探测结果 |
| PATCH /projects/{id}/draft | 提交 base_rev 和 operations。整批成功才产生新版本。409 带 current_revision，客户端重新读取后再编辑 |
| GET /projects/{id}/revisions/{rev} | 读取不可变分镜，含 schema_version=1、revision、parent_revision、assets、segments 和 config |
| POST /projects/{id}/exports | 接收 revision、可选 music_revision 和 render_params，返回 202 与固定版本的 job_id |
| GET /jobs/{jid} | 查询尝试次数、租约、输入哈希、错误及结果。失败或需要输入时可 POST /jobs/{jid}/retry |
| POST /projects/{id}/selection | 原片尚未登记且导入等待输入时，用新的本地选集继续原任务 |

每个 segment_id 在本版本中唯一。数组顺序定义播放顺序。add 接收 segment 和可选 before（目标段 ID），move 接收 segment_id 和可选 before，省略 before 表示追加到末尾。delete、replace_text、set_mode、set_source 均按 segment_id 定位。set_source 必须同时给出 asset_id、source_in_ms、source_out_ms。时间区间必须落在已探测的媒体时长内。mode 可选 original 或 narration，role 可选 opening、body、cliffhanger。assets 引用包含项目内相对路径和 SHA-256。

CLI 校验服务身份后使用本机 Bearer 令牌。网页以一次性票据交换 HttpOnly、SameSite=Strict 会话 Cookie，原生播放器及 EventSource 可以复用。服务核对 Host 和 Origin。事件包含 stage 和 state，产物事件另含 job_id、revision、artifact_id、completed、total 和 unit。

### 工作进程与导出处理器 v1

安装本项目即包含 CPU 渲染器。工作进程通过包内声明的入口调用 render.render_snapshot。

~~~toml
[project.entry-points."duanju.jobs.v1"]
export = "worker.export:render_job"
~~~

处理器签名为 render_job(ctx, payload) -> dict。ctx 提供 project_id、job_id、revision 和项目目录 root（Path）。payload 含 schema_version=1、提交时复制的 draft、revision、music_revision 和 render_params。使用 draft.assets 中的相对路径及指纹定位输入。以版本和任务号区分输出目录 exports/<revision>/<job_id>/。处理器负责真实渲染和成片质检，通过后返回 mp4、srt、draft_json 的项目相对路径，以及整数 measured_duration_ms。工作进程检查三件文件、计算指纹，在同一事务中登记文件、完成事件及任务结果。固定版本的导出可与编辑并行。

分析模块可通过 api.store.enqueue(db, project_id, kind, revision, payload) 在写事务中入队，按同名 entry point 接入处理器。分步产物使用 ctx.publish(artifact_id, path, sha256, meta, completed, total, unit) 登记，meta.kind 给出类型。稳定 ID 应按任务或版本区分，文件先写临时路径，核验并原子改名后再登记。长操作可调用 ctx.check() 检查租约。worker 每 5 秒续约，20 秒过期后重新认领，数据库写入验证所有者。启动时核验已完成产物，受损任务重入队。导入重试复用已验证的集，恢复时校验原指纹。

人工配音可随建项请求导入。顶层字段 voice_files 形如 `{"voice-1":"D:/短剧/旁白.wav"}`，ID 以 voice- 开头，可使用 WAV、FLAC、MP3、AAC 或 M4A。可选的 outro_path 指定尾帧视频。导入会复制文件并计算指纹。解说段指定 voice_asset_id 和段内毫秒句界，例如 `"cues":[{"start_ms":1000,"end_ms":4000,"text":"她看到了第二行字。"}]`。可按渲染协议补充 boxes、voice_gain_db、source_gain_db。改词会使该段在新版本中的旧配音和旧句界失效，人工重新录入时可以在同一补丁中删除并按原 ID 添加该段。

用 `duanju export PROJECT --rev 1 --wait --json` 导出选定版本。可传 `--options options.json`，例如 `{"render_params":{"fps":25,"max_edge":320}}`。服务将固定版本的素材清单转成以素材 ID 为键的表，按第一集定画布。正文加尾帧的拼接长度须为 132–528 秒。成功回执给出 MP4、SRT 和草稿的项目相对路径及实测时长。解说段缺配音或句界时返回 NARRATION_INPUT_REQUIRED 和段 ID。时长越界等编译诊断见 jobs[].error.message。CLI 等待成功退出 0，需要补充输入退出 3，并发冲突退出 4，其他失败退出 1。

### 复现本地验收

在已安装本项目的虚拟环境中，将 duanju、ffmpeg 和 ffprobe 加入 PATH。执行 `python tests/local_workflow.py` 验证同时建项、回看、会话检查、编辑冲突、SSE 补读、重启、租约接管和损坏修复。

以下命令生成两集人工样片，使用已安装的 CLI 建立第 1 版分镜，改词得到第 2 版，再导出第 1 版。也可将 demo 换成 MULTICA-86 验收附件的解压目录。脚本以同一项目中的三件登记产物复核指纹、解码尾帧、检测四句烧录字幕的实际起止，并将成片、SRT、可重开草稿、引用素材和测量记录写入 cli-review/review.zip。本用例使用两条旁白和有声尾帧，未选配乐。

~~~powershell
python -m render.fixtures.generate demo --speech
python tests/export_revision.py demo cli-review
~~~

### 剧情分析、调用方读帧与证据回看（analysis/）

工作进程通过 `duanju.jobs.v1` 注册 `analyze = "analysis.job:analyze_job"`。分析阶段在本地生成旋转与 SAR 校正后的无黑边代理、16 kHz 单声道音轨和有理数 `ProxyTimeMap`（支持变帧率、非零首帧 PTS 及旋转素材），完成镜头切分（首/中/尾帧与动作剧变补帧）、静音分块与重叠去重中文 ASR（`faster-whisper`）、PP-OCRv4 中文 OCR（`rapidocr-onnxruntime`）、台标排除与切镜终止的字幕框轨迹（归一化可见源坐标，支持双行与换位），以及跨模态事件与精彩点索引。**服务端不启动任何视觉推理模型**，`vision_inference_requests` 恒为 `0`，视觉理解由发起 CLI 的智能体在当前会话直接看本地帧图片并回传。

~~~powershell
duanju analyze PROJECT --wait --json
duanju vision next PROJECT --json
duanju vision frames PROJECT --shot ep01-s01 --start-ms 2000 --end-ms 3500 --count 2 --json
duanju vision submit PROJECT --input observations.json --json
duanju vision report PROJECT --batch ep01-b01 --code VISION_INPUT_UNAVAILABLE --json
duanju evidence PROJECT --json
~~~

| 接口 | 行为 |
| --- | --- |
| POST /projects/{id}/analyze | 为已导入素材入队 `analyze` 任务（`force: true` 产生新版本并作废旧批次指纹） |
| POST /projects/{id}/vision/next | 领取或断点重领下一未提交批次；返回 `pending` / `ready` / `complete` 及本地可读帧路径、源时间码与附近对白；导入完成后首次调用会自动触发分析 |
| POST /projects/{id}/vision/frames | 按镜头源时间范围加抽帧并挂接到该批次，后续提交可直接引用新 `frame_id` |
| POST /projects/{id}/vision/submit | 校验项目、素材与分析指纹（旧指纹 409 `STALE_INPUT_HASH` / `STALE_ASSET_FINGERPRINT`）、批次全镜头覆盖与帧归属（外批帧 422 `FOREIGN_FRAME_ID`，跨镜头 422 `FRAME_SHOT_MISMATCH`）；相同提交幂等返回原回执，已提交批次变更内容返回 409 `VISION_SUBMISSION_CONFLICT` |
| POST /projects/{id}/vision/report | 记录调用方无读图能力等原因并保留待处理批次，恢复后可用 `vision next` 接续 |
| GET /projects/{id}/analysis | 返回分析状态、批次进度、资源耗时指标与审计日志（含 `vision_inference_requests: 0`） |
| GET /projects/{id}/analysis/shots | 返回按集有序镜头、源时间码/PTS、帧列表与观察记录 |
| GET /projects/{id}/analysis/subtitles | 返回去抖、按行合并、已排除台标的字幕框轨迹；支持 `PATCH /projects/{id}/analysis/subtitles/{track_id}` 手动修框或清除误检 |
| GET /projects/{id}/analysis/evidence | 返回融合 ASR/OCR/调用方视觉的证据、冲突标记、带来源时间码与回看 URL 的事件及精彩点 |
| GET /projects/{id}/analysis/frames/{fid} | 按会话认证返回抽帧 JPEG，`/workbench` 支持叠框预览及点击精彩点跳转回看原片 |

运行 `pytest tests/test_analysis_vision.py -v` 可完整复现变帧率/旋转/非零起点映射、静音分块去重、双行字幕框与台标排除、真实中文姓名 ASR/OCR、外批帧/旧指纹拒收、断点重领、幂等与冲突校验。
