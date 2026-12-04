# 短剧解说 · 本地项目服务

在 Windows 的 Python 3.11+ 环境中运行。将 ffprobe 放入 PATH，或用 DUANJU_FFPROBE 指定可执行文件。以下命令在仓库根目录的 PowerShell 中执行。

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

Python 包通过 entry point 注册具名处理器，启动工作进程时加载入口清单。例如渲染包可以声明以下配置。

~~~toml
[project.entry-points."duanju.jobs.v1"]
export = "your_render_adapter:render_job"
~~~

处理器签名为 render_job(ctx, payload) -> dict。ctx 提供 project_id、job_id、revision 和项目目录 root（Path）。payload 含 schema_version=1、提交时复制的 draft、revision、music_revision 和 render_params。使用 draft.assets 中的相对路径及指纹定位输入。以版本和任务号区分输出目录 exports/<revision>/<job_id>/。处理器负责真实渲染和成片质检，通过后返回 mp4、srt、draft_json 的项目相对路径，以及整数 measured_duration_ms。工作进程检查三件文件、计算指纹，在同一事务中登记文件、完成事件及任务结果。固定版本的导出可与编辑并行。

分析模块可通过 api.store.enqueue(db, project_id, kind, revision, payload) 在写事务中入队，按同名 entry point 接入处理器。分步产物使用 ctx.publish(artifact_id, path, sha256, meta, completed, total, unit) 登记，meta.kind 给出类型。稳定 ID 应按任务或版本区分，文件先写临时路径，核验并原子改名后再登记。长操作可调用 ctx.check() 检查租约。worker 每 5 秒续约，20 秒过期后重新认领，数据库写入验证所有者。启动时核验已完成产物，受损任务重入队。导入重试复用已验证的集，恢复时校验原指纹。

待装渲染器的导出保留 job_id 和草稿版本，状态为 needs_input，错误码为 HANDLER_REQUIRED。安装适配包后重启服务，再用 duanju retry JOB --wait --json 继续。CLI 等待成功退出 0，需要补充输入退出 3，并发冲突退出 4，其他失败退出 1。

### 复现本地验收

在只安装本项目的虚拟环境中，将 duanju、ffmpeg 和 ffprobe 加入 PATH，执行 python tests/local_workflow.py。脚本生成两集短测试视频，在独立项目目录和临时端口运行已安装命令。覆盖同时建项、来源和会话校验、回看解码、分镜版本冲突、事件补读、重启、过期租约、损坏修复和人工选集。末尾加载的测试处理器仅用于验证固定版本及三件产物的事务登记。成片音画和字幕质检由 MULTICA-86 的实际渲染器验收。
