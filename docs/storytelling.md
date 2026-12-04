# 自动分镜与中文配音（MULTICA-89）

从不可变的真实分析证据生成分镜，再用实测 PCM 样本数生成逐句字幕。
默认 Windows 本地 `System.Speech` 中文桌面音色，无远程文本或视觉请求。
预设写稿器只连接已有观察/对白，支持悬疑、爽感、平实（平实复盘）。
自定义风格由调用 CLI 的文本模型写入 JSON 计划；`writing` 提供证据和 JSON Schema。
**自由文案的引用、人物列表与叙事顺序校验不等于语义真实性保证，仍需逐段审片。**

## 一次完整调用

安装 `pip install .`，配置 FFmpeg / ffprobe；Windows 安装 zh-CN 桌面语音。
可通过 `FFMPEG`、`FFPROBE` 指定媒体程序，`DUANJU_HOME` 指定短路径持久目录。

`request.json`：

```json
{
  "request_id": "drama-01",
  "source": {"files": ["C:/media/第1集.mp4", "C:/media/第2集.mp4"]},
  "style": "悬疑",
  "auto_draft": true,
  "outro_path": "C:/media/尾帧.mp4",
  "tts": {"voice": "", "rate": 0}
}
```

```powershell
duanju draft --input request.json --wait --json
duanju vision next PROJECT --wait --json
# 调用方实际打开返回的帧，按镜头回传；需要更多帧时 vision frames。
duanju vision submit PROJECT --input observations.json --json
# 重复领取/回传直到 complete。最后一次提交自动排入 compose。
duanju status PROJECT --json
duanju diagnostics PROJECT --rev 1 --json
duanju edit PROJECT --base-rev 1 --patch edits.json --wait --json
# edit 先生成 r2；配音任务成功再生成 r3。以返回的 revision 为准。
duanju export PROJECT --rev 3 --wait --json
```

也可 `draft --auto`。旧调用默认只导入，保持原有人工分镜工作流。
`draft --wait` 等待导入；读帧阶段需要当前调用方继续推进。最后一批提交和重领
`complete` 都会幂等尝试排入编排任务，恢复会话不会重复发布。

已有项目：`duanju compose PROJECT --base-rev N --wait --json`。
已有自动分镜不传计划时保留人工调序、删段和改词，仅重新计算语音及诊断。
已有纯人工分镜用 `duanju voice PROJECT --rev N --wait --json` 配音。
`--tts settings.json` 可选择安装的中文音色、语速 -5..5。
不满足时长/语音条件的草稿仍保存，`--wait` 和 `diagnostics` 返回 exit 3；
HTTP 409 在 CLI 为 exit 4。导出使用固定版本，后续编辑不会改写旧版。

## 自定义风格与文案模型接口

```powershell
duanju writing PROJECT --json
duanju compose PROJECT --base-rev N --input plan.json --wait --json
```

模型消费 `writing` 返回的完整 `evidence`、`evidence_hash`、`schema`、`instructions`。
返回 `WrittenPlan`：`schema_version:1`、原样的 `evidence_hash`、`style`、
`cliffhanger_event_id` 与 `segments`。每段含稳定 `segment_id`、单个 `event_id`、
`evidence_ids`、`mode`、`role`、`text`、`characters`，可附最多两个 `shorter_texts`。
**不接受模型提供的时码**。服务从事件解析切点、依赖、回看地址和源字幕框。

首段必须是第一集零点开始的完整首事件原声，正文至少一段原片；最后事件须有
调用方观察中记录的未决问题。所有引用必须在本次证据内，前置事件完整且有序，
不允许重用开场或选取悬念之后的事件；待核对证据会阻止自动编排。
调用方必须确认悬念所在镜头本身没有包含答案。人物列表必须使用事件中的名称。
重新分析/修改证据后旧计划返回 `STALE_EVIDENCE`。计划替换已有草稿时保留同 ID
人工文案，拒绝无声删除人工段或换掉其事件。

## 时长、字幕、缓存与并发

- 先扣尾帧，对每个悬念沿 `prerequisite_event_ids` 反查全部必要铺垫，再补齐
  首集开场与正文原片，选择最接近 132–528 秒拼接范围的主线。时间上位于悬念
  之前、但没有被主线依赖的独立支线不会自动全部入选；主线过短时才按预算补回
  带完整依赖的有证据上下文。
  保留 44 ms 编码边界余量，最终仍以渲染器 ffprobe 120–480 秒实测为准。
- 先合成后判断语音是否放得下。自动文案可用调用方提供的短稿（或抽取式短稿）
  最多重写两次；人工文案永不自动改写。超长报告段 ID、`adjust_ms/seconds`。
- 配音后复算若仍过长，旧版自动草稿可先移除未被主线依赖的支线（含依赖它的
  可选段），原声、悬念、人工改词及其必要依赖保持不变；移除后不能跌破最短时长。
  调用方明确提交的分镜不会被自动删段。随后仅在同事件已知的 ASR/OCR 句末
  收缩自动段，最多两轮；已经包含完整
  铺垫仍不足两分钟则报告缺少时长，不补静帧、不重复素材。`diagnostics` 给出正文、
  尾帧、预算和每段可延长/可缩短秒数；具体剪点需回看原片。
- `segments[].cues` 是变速前、段内的句级时标。语音为 24 kHz / mono / PCM16。
  每句单独合成，累计样本数建立句界；渲染器统一乘 10/11。
- 缓存键包括文本、源指纹、证据引用、实际音色 ID、引擎/适配器版本、系统版本和语速。
  改一段仅生成该段音轨，句内未改的句子也可复用；其余段保留原音频 ID。
  后续时间偏移统一重算；只改词且画面切点不变时，后段偏移自然不变。
- 修改段序/源切点会诊断缺失铺垫、重复区间和越过证据边界；返回关联段 ID 可供连播。
  调切点从同一证据快照重新映射字幕框。
- compose / voice 都固定输入版本；提交时事务内再次检查当前版本及工作进程租约。
  较旧任务不能覆盖新草稿。音频文件内容寻址、原子发布，可重收编或修复损坏缓存。

## 工作台集成契约

| 路由 | 行为 |
| --- | --- |
| `GET /projects/{id}/writing` | 返回 JSON Schema 和当前证据包 |
| `POST /projects/{id}/compose` | `{base_rev, plan?, style?, tts?}` → 202 job_id |
| `POST /projects/{id}/voice` | `{revision, tts?}` → 202 job_id |
| `GET /projects/{id}/revisions/{rev}/diagnostics` | 全片预算、逐段偏移、具体诊断 |
| `PATCH /projects/{id}/draft` | 原有编辑契约；自动稿缺少语音时附 `job_id` |

`GET /projects/{id}` 的 `draft.diagnostics` 为最后存储版本的诊断；`story.last_event`
也显示无合适悬念/需自定义写稿等尚未入队的编排错误。SSE 沿用原有水位，新增
`compose` / `voice` 任务阶段。语音通过已登记 `voice_asset_id` 的 artifact URL 试听。
前端编辑后应等待返回的配音 job 完成并重载项目，以取得最终新版本。
曲库、混音及导出保留前置 MULTICA-88 接口。

## 验证

```powershell
python -m pytest tests/test_storytelling.py -q
python tests/local_workflow.py
python tests/story_cli_acceptance.py C:/short/story-review prepare
# 打开 frames.png，人工填写 observations.json（以 shot_id 为键）
python tests/story_cli_acceptance.py C:/short/story-review submit
python tests/story_cli_acceptance.py C:/short/story-review verify
python tests/story_budget_cli.py C:/short/budget-review
```

验收脚本会生成六场景**合成测试片**，不代表制作方真实剧情样片。最后场景是揭晓，
计划在之前的人影悬念处结束。验收真实 SAPI 配音、多个风格、改词复用、旧版导出、
超长人工文案、重启读取。`report.json`、导出三件套及帧留供独立复核。
真实剧情连贯性、姓名读音、音色审听及制作人验收由 MULTICA-91 使用制作方素材完成。

`story_budget_cli.py` 专门复验三集案例：e0/e1 各 60 秒，独立支线 e2 为 450 秒，
e3/e4 各 30 秒，悬念依赖链为 e4 → e3 → e1 → e0。它为真实导入的视频安装固定
证据夹具，再通过安装后的 CLI 自动编排、真实中文 TTS、诊断和 FFmpeg 导出。
应选 e0/e1/e3/e4，180 秒正文最终约 163.636 秒；若将 e2 改为必要依赖，则保留
全部 630 秒并返回具体段与超出时长、拒绝导出。该脚本不重复验收 ASR/视觉识别。

本机语音实现参考微软的 [SpeechSynthesizer WAV 输出接口](https://learn.microsoft.com/en-us/dotnet/api/system.speech.synthesis.speechsynthesizer.setoutputtowavefile?view=netframework-4.8.1)。
