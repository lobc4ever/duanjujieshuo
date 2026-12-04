"use strict";

const $ = id => document.getElementById(id);
const pid = new URLSearchParams(location.search).get("project");
const projectPath = pid && "/projects/" + encodeURIComponent(pid);
const numbers = ["gain_db", "offset_ms", "start_ms", "crossfade_ms", "fade_in_ms",
                 "fade_out_ms", "duck_ratio", "duck_threshold"];
const auditionPlayer = $("audition").querySelector("audio");
const messages = {
  SESSION_REQUIRED: "请从 CLI 提供的工作台链接进入。",
  WORKBENCH_LINK_EXPIRED: "链接已过期，请从 CLI 重新打开工作台。",
  PROJECT_NOT_FOUND: "项目不存在，请检查工作台链接。",
  MUSIC_CATEGORY_EMPTY: "这个分类还没有曲目。请导入曲目、改选分类或选无配乐。",
  MUSIC_CATEGORY_REQUIRED: "请选择一个分类，或填写主线情绪（热血、轻松、伤感或振奋）。",
  MUSIC_NO_ALTERNATIVE: "这个分类只有当前曲目。请导入另一首或改选分类。",
  REVISION_CONFLICT: "分镜已更新。请刷新项目后重新操作。",
  EMPTY_DRAFT: "请添加分镜后再生成试听。",
  NARRATION_INPUT_REQUIRED: "解说段缺少配音或字幕，请补齐后再试听。",
  UNSUPPORTED_MUSIC_FORMAT: "请选择 WAV、MP3、FLAC、AAC、M4A、OGG 或 Opus 文件。",
  INVALID_MUSIC_AUDIO: "无法读取此音频，请检查格式和文件是否完整。",
  MUSIC_HAS_NO_USABLE_AUDIO: "音轨没有可用的有声区间。",
  MUSIC_DURATION_OUT_OF_RANGE: "曲目时长须在 0.4 秒到 30 分钟之间。",
  MUSIC_FILE_TOO_LARGE: "单个音频文件不能超过 128 MiB。",
  MUSIC_UPLOAD_TIMEOUT: "音频导入超时，请重新导入。",
  MUSIC_FILE_MISSING: "曲目文件已丢失。",
  MUSIC_OFFSET_OUT_OF_RANGE: "曲内起点须在曲目的可用区间内。",
  MUSIC_START_OUT_OF_RANGE: "铺乐时间不能超过正文结束时间。"
};

let draft, categories = [], busy = false, importing = false;
let previewRun = 0;

function failure(data) {
  return Error(messages[data.code] || data.message || "操作失败，请重试。");
}

async function request(path, options = {}) {
  const response = await fetch(path, options);
  if (response.status === 204) return null;
  const data = await response.json();
  if (!response.ok) throw failure(data);
  return data;
}

function json(method, data) {
  return {method, headers: {"Content-Type": "application/json"}, body: JSON.stringify(data)};
}

function report(id, text, error = false) {
  $(id).textContent = text;
  $(id).dataset.error = error;
}

function element(tag, text, cssClass) {
  const node = document.createElement(tag);
  if (text) node.textContent = text;
  if (cssClass) node.className = cssClass;
  return node;
}

function button(text, action, cssClass) {
  const node = element("button", text, cssClass);
  node.type = "button";
  node.onclick = action;
  return node;
}

function controls() {
  $("project-controls").disabled = !draft || busy;
  $("next").disabled = !draft?.music_selection?.track_id && !$("category").value && !$("mood").value;
  $("save").disabled = !draft?.music_selection?.track_id;
  $("preview").disabled = busy || !draft?.segments.length;
  $("refresh").disabled = busy || !projectPath;
  for (const control of document.querySelectorAll(".choose")) control.disabled = !draft || busy;
  for (const control of document.querySelectorAll(".import")) control.disabled = importing;
}

function drawLibrary() {
  $("columns").replaceChildren();
  for (const {category, tracks} of categories) {
    const column = element("section", "", "column");
    column.setAttribute("aria-label", category);
    const title = element("h3", category);
    title.append(element("span", tracks.length + " 首", "count"));
    const upload = element("input");
    upload.type = "file";
    upload.multiple = upload.hidden = true;
    upload.accept = ".wav,.mp3,.flac,.aac,.m4a,.ogg,.opus";
    upload.onchange = () => importFiles(category, Array.from(upload.files));
    column.append(title, upload, button("导入音频或拖入此处", () => upload.click(), "import"));
    column.ondragover = event => {
      event.preventDefault();
      column.classList.add("dragging");
    };
    column.ondragleave = event => {
      if (!column.contains(event.relatedTarget)) column.classList.remove("dragging");
    };
    column.ondrop = event => {
      event.preventDefault();
      column.classList.remove("dragging");
      importFiles(category, Array.from(event.dataTransfer.files));
    };
    if (!tracks.length) column.append(element("p", "暂无曲目", "empty"));
    for (const track of tracks) {
      const row = element("div", "", "track");
      const time = ms => (ms / 1000).toFixed(1);
      const info = time(track.duration_ms) + " 秒 · " + track.loudness_lufs.toFixed(1) + " LUFS";
      const meta = element("small", info, "measure");
      meta.title = "可用区间 " + time(track.usable_start_ms) + " – " + time(track.usable_end_ms) + " 秒";
      const actions = element("div", "", "track-actions");
      actions.append(button("试听", () => {
        $("player").pause();
        $("audition").hidden = false;
        $("audition-name").textContent = track.name;
        auditionPlayer.src = track.preview_url;
        auditionPlayer.play().catch(() => {});
      }), button("选用", () => choose("manual", {track_id: track.id, category}), "choose"));
      row.append(element("strong", track.name), meta, actions);
      column.append(row);
    }
    $("columns").append(column);
  }
  controls();
}

async function loadLibrary() {
  categories = (await request("/music/library")).categories;
  const category = $("category");
  if (category.options.length === 1) {
    for (const column of categories) category.add(new Option(column.category, column.category));
  }
  drawLibrary();
}

async function importFiles(category, files) {
  if (!files.length || importing) return;
  importing = true;
  controls();
  let added = 0, duplicates = 0;
  const errors = [];
  try {
    for (const [index, file] of files.entries()) {
      report("library-status", "正在导入 " + (index + 1) + " / " + files.length + " · " + file.name);
      try {
        const data = await request("/music/library/" + encodeURIComponent(category) + "/tracks", {
          method: "POST", headers: {"X-Music-Filename": encodeURIComponent(file.name)}, body: file
        });
        if (data.duplicate) duplicates++;
        else added++;
      } catch (error) {
        errors.push(file.name + " · " + error.message);
      }
    }
    await loadLibrary();
    report("library-status", "已加入「" + category + "」" + added + " 首，跳过重复 " + duplicates + " 首。"
           + errors.join("；"), errors.length > 0);
  } catch (error) {
    report("library-status", error.message, true);
  } finally {
    importing = false;
    controls();
  }
}

function showDraft(value) {
  draft = value;
  const choice = draft.music_selection;
  $("revision").textContent = "分镜版本 " + draft.revision;
  $("selection").textContent = choice?.mode === "none" ? "当前版本 · 无配乐"
    : choice?.track_id ? "当前版本 · " + choice.category + " / " + choice.name : "当前版本尚未选曲";
  for (const id of numbers) $(id).value = draft.bgm?.[id] ?? $(id).defaultValue;
  $("auto_level").checked = draft.bgm?.auto_level ?? true;
  controls();
}

function mixSettings(keepOffset) {
  const values = {auto_level: $("auto_level").checked};
  for (const id of numbers) {
    if (id === "offset_ms" && !keepOffset) continue;
    const field = $(id);
    if (!field.reportValidity()) throw Error("请检查调音参数。");
    if (field.value !== "") values[id] = field.valueAsNumber;
  }
  return values;
}

async function choose(mode, track, keepOffset = false) {
  if (!draft || busy) return;
  busy = true;
  controls();
  let saved = false;
  try {
    const selection = {mode, base_rev: draft.revision};
    if (mode !== "none") {
      // The fieldset is disabled while saving, so validate the settings explicitly.
      $("project-controls").disabled = false;
      selection.settings = mixSettings(keepOffset);
      $("project-controls").disabled = true;
      Object.assign(selection, track || {category: $("category").value || null, mood: $("mood").value || null});
    }
    showDraft(await request(projectPath + "/music", json("PUT", selection)));
    report("mix-status", "已保存到版本 " + draft.revision + "。");
    saved = true;
  } catch (error) {
    report("mix-status", error.message, true);
  } finally {
    busy = false;
    controls();
  }
  if (saved && draft.segments.length) generatePreview();
}

function resetPlayer(text) {
  const player = $("player");
  player.pause();
  player.hidden = true;
  player.removeAttribute("src");
  player.load();
  $("preview-status").hidden = false;
  report("preview-status", text);
}

async function watch(job, run) {
  while (run === previewRun) {
    if (job.state === "succeeded") {
      $("player").src = job.result.preview_url;
      $("player").hidden = false;
      $("preview-status").hidden = true;
      return;
    }
    if (["needs_input", "failed"].includes(job.state)) throw failure(job.error || {});
    report("preview-status", (job.state === "running" ? "正在渲染" : "等待渲染") + " · 版本 " + job.revision);
    await new Promise(resolve => setTimeout(resolve, 700));
    if (run === previewRun) job = await request("/jobs/" + job.id);
  }
}

async function generatePreview() {
  const run = ++previewRun;
  const revision = draft.revision;
  resetPlayer("正在提交试听 · 版本 " + revision);
  try {
    const submitted = await request(projectPath + "/music/previews", json("POST", {revision}));
    await watch({...submitted, state: "queued", id: submitted.job_id}, run);
  } catch (error) {
    if (run === previewRun) report("preview-status", error.message, true);
  }
}

async function loadProject() {
  if (!projectPath) {
    $("selection").textContent = "从项目工作台进入后可给分镜配乐。";
    controls();
    return;
  }
  const data = await request(projectPath);
  showDraft(data.draft);
  report("mix-status", "");
  const run = ++previewRun;
  const latest = data.jobs.findLast(job => job.kind === "mix_preview" && job.revision === draft.revision);
  resetPlayer(draft.segments.length ? "可生成带尾帧和最终倍速的混音。" : "添加分镜后可生成成片试听。");
  if (latest) watch(latest, run).catch(error => {
    if (run === previewRun) report("preview-status", error.message, true);
  });
}

$("category").onchange = controls;
$("mood").oninput = controls;
$("refresh").onclick = () => loadProject().catch(error => report("mix-status", error.message, true));
$("auto").onclick = () => choose("auto");
$("next").onclick = () => choose("next");
$("none").onclick = () => choose("none");
$("save").onclick = () => {
  const {track_id, category} = draft.music_selection;
  choose("manual", {track_id, category}, true);
};
$("preview").onclick = generatePreview;
$("player").onplay = () => auditionPlayer.pause();
$("player").onerror = () => resetPlayer("无法播放，试着重新生成试听。");

async function start() {
  if (pid) $("back").href += "?project=" + encodeURIComponent(pid);
  if (window.parent !== window) $("back").hidden = true;
  const ticket = location.hash.slice(1);
  if (ticket) {
    history.replaceState(null, "", location.pathname + location.search);
    await request("/session", {method: "POST", headers: {Authorization: "Bearer " + ticket}});
  }
  await Promise.all([loadLibrary(), loadProject()]);
}
start().catch(error => {
  $("selection").textContent = error.message;
  controls();
});
