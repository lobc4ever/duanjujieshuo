import assert from "node:assert/strict";
import {execFile} from "node:child_process";
import {copyFile, mkdir, mkdtemp, readFile, writeFile} from "node:fs/promises";
import {createServer} from "node:net";
import {tmpdir} from "node:os";
import {join, resolve} from "node:path";
import {promisify} from "node:util";
import {chromium} from "playwright";

const execute = promisify(execFile);
const work = await mkdtemp(join(tmpdir(), "dj-wb-"));
const home = join(work, "db");
const socket = createServer();
await new Promise(resolve => socket.listen(0, "127.0.0.1", resolve));
const port = socket.address().port;
await new Promise(resolve => socket.close(resolve));
const env = {...process.env, DUANJU_HOME: home, DUANJU_PORT: String(port)};
const cmd = process.env.DUANJU_CLI || "duanju";
const ffmpeg = process.env.DUANJU_FFMPEG || "ffmpeg";
const ffprobe = process.env.DUANJU_FFPROBE || "ffprobe";
const screenDir = process.env.DUANJU_SCREENSHOTS && resolve(process.env.DUANJU_SCREENSHOTS);
if (screenDir) await mkdir(screenDir, {recursive: true});

async function cli(...args) {
  const {stdout} = await execute(cmd, [...args, "--json"], {env, timeout: 240_000, windowsHide: true});
  return JSON.parse(stdout);
}

async function data(name, value) {
  const path = join(work, name);
  await writeFile(path, JSON.stringify(value), "utf8");
  return path;
}

async function video(name, pattern, duration) {
  const path = join(work, name + ".mp4");
  await execute(ffmpeg, ["-v", "error", "-f", "lavfi", "-i", pattern + "=size=240x144:rate=12",
    "-f", "lavfi", "-i", "sine=frequency=340:sample_rate=48000", "-t", String(duration),
    "-c:v", "libx264", "-threads:v", "2", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
    "-c:a", "aac", "-movflags", "+faststart", path], {windowsHide: true});
  return path;
}

async function tone(name, frequency) {
  const path = join(work, name + ".wav");
  await execute(ffmpeg, ["-v", "error", "-f", "lavfi", "-i",
    "sine=frequency=" + frequency + ":sample_rate=48000", "-t", "4", path], {windowsHide: true});
  return path;
}

const [ep1, ep2, tail, voice, track1, track2] = await Promise.all([
  video("episode-01", "testsrc2", 68), video("episode-02", "smptebars", 68), video("outro", "testsrc2", 2),
  tone("voice", 540), tone("music-a", 240), tone("music-b", 320),
]);

let browser;
let page;
const browserErrors = [];
try {
  const created = await cli("draft", "--input", await data("create.json", {
    request_id: "workbench-check", source: {files: [ep1, ep2]}, voice_files: {"voice-test": voice},
    style: "工作台验收",
  }));
  const pid = created.project_id;
  const cleanUrl = created.workbench_url.split("#")[0];
  browser = await chromium.launch({executablePath: process.env.DUANJU_BROWSER || undefined, headless: true});
  page = await browser.newPage({viewport: {width: 1440, height: 900}});
  const nav = label => page.getByRole("navigation", {name: "制作流程"}).getByRole("button", {name: new RegExp(label)});
  const shot = async name => {
    if (screenDir) await page.screenshot({path: join(screenDir, name + ".png"), fullPage: true});
  };
  page.on("pageerror", error => browserErrors.push(error.message));
  await page.goto(created.workbench_url);
  await page.getByText("实时同步", {exact: true}).waitFor();
  await page.getByText("episode-02.mp4", {exact: true}).waitFor();
  await page.waitForFunction(() => document.querySelectorAll(".activity-list li").length >= 5);
  await page.getByRole("button", {name: /episode-01.mp4/}).click();
  await page.waitForFunction(() => document.querySelector("video")?.currentTime > .1);
  const mediaResponse = await page.request.get(new URL(await page.locator("video").getAttribute("src"), cleanUrl).href, {
    headers: {Range: "bytes=0-63"},
  });
  assert.equal(mediaResponse.status(), 206);
  await shot("01-source");
  console.log("CLI import, browser SSE progress and media Range verified");

  await nav("识别剧情").click();
  const analysis = cli("analyze", pid, "--options", await data("analysis.json", {
    enable_asr: false, enable_ocr: false, max_frames_per_batch: 12,
  }), "--wait");
  await analysis;
  await page.getByText("等待调用方智能体读帧", {exact: true}).waitFor();
  await page.getByRole("button", {name: "镜头", exact: true}).click();
  await page.locator(".evidence-item").first().click();
  await page.locator(".frame-links img").first().waitFor();
  const frameUrl = await page.locator(".frame-links a").first().getAttribute("href");
  assert.equal((await page.request.get(new URL(frameUrl, cleanUrl).href)).status(), 200);
  for (let count = 0; count < 30; count++) {
    const batch = await cli("vision", "next", pid);
    if (batch.state === "complete") break;
    assert.equal(batch.state, "ready");
    await cli("vision", "submit", pid, "--input", await data("observations.json", {
      project_id: pid, batch_id: batch.batch_id, input_hash: batch.input_hash,
      shots: batch.shots.map(item => ({shot_id: item.shot_id, status: "observed",
        frame_ids: item.frame_ids.slice(0, 1), observation: "固定机位的合成色块，用于回看测试。"})),
    }));
    assert(count < 29, "Too many vision batches");
  }
  await page.getByRole("button", {name: "精彩点", exact: true}).click();
  await page.locator(".evidence-item").first().click();
  await shot("02-evidence");

  const from = (id, asset, mode, text) => ({
    segment_id: id, asset_id: asset, source_in_ms: 0, source_out_ms: 66000, mode, text,
  });
  const segment1 = from("a", "ep0001", "original", "初稿开场");
  const segment2 = {...from("b", "ep0002", "narration", "同步字幕验收"), voice_asset_id: "voice-test",
    cues: [{start_ms: 400, end_ms: 2600, text: "同步字幕验收"}]};
  await cli("edit", pid, "--base-rev", "0", "--patch", await data("initial.json", {
    operations: [{op: "add", segment: segment1}, {op: "add", segment: segment2}],
  }));
  await nav("编排分镜").click();
  const textBox = page.getByRole("textbox", {name: "解说文案"});
  const save = page.getByRole("button", {name: "保存编辑", exact: true});
  await textBox.fill("浏览器冲突时的本地编辑");
  await cli("edit", pid, "--base-rev", "1", "--patch", await data("competing.json", {
    operations: [{op: "replace_text", segment_id: "a", text: "CLI 并发修改"}],
  }));
  const conflict = page.waitForResponse(response => response.request().method() === "PATCH" && response.status() === 409);
  await save.click();
  await conflict;
  await page.getByText(/发现第 2 版/).waitFor();
  assert.equal(await textBox.inputValue(), "浏览器冲突时的本地编辑");
  await shot("03-conflict");
  await page.reload();
  await page.getByText(/发现第 2 版/).waitFor();
  assert.equal(await textBox.inputValue(), "浏览器冲突时的本地编辑");
  await page.getByRole("button", {name: "放弃本地编辑并加载最新版本"}).click();
  await page.waitForFunction(() => document.querySelector('textarea[aria-label="解说文案"]')?.value === "CLI 并发修改");
  await textBox.fill("网页复核后的开场");
  await save.click();
  await page.getByText("已保存第 3 版", {exact: true}).waitFor();
  await assert.rejects(() => cli("edit", pid, "--base-rev", "2", "--patch", join(work, "competing.json")),
    error => error.code === 4 && error.stderr.includes("REVISION_CONFLICT"));
  await shot("04-draft");
  console.log("CLI/browser edits share revisions; both stale writes fail; browser preserves conflict on refresh");

  await nav("配音字幕").click();
  await page.getByLabel("分镜", {exact: true}).selectOption("b");
  await page.getByRole("button", {name: "添加框", exact: true}).click();
  await save.click();
  await page.getByText("已保存第 4 版", {exact: true}).waitFor();
  await page.getByLabel("分镜", {exact: true}).selectOption("a");
  await page.getByRole("button", {name: /与下一段连播/}).click();
  const clipPreview = page.getByText("分镜试听 · 1.10×", {exact: true});
  await clipPreview.or(page.getByText("任务需要处理", {exact: true})).waitFor({timeout: 180_000});
  assert(await clipPreview.isVisible(), await page.locator(".notice.warning").allTextContents());
  await page.waitForFunction(() => document.querySelector("video")?.readyState >= 1);
  console.log("Versioned mask and real adjacent preview verified");

  await nav("配乐尾帧").click();
  await page.getByLabel("导入尾帧视频").setInputFiles(tail);
  await page.locator('select option[value^="outro-"]').waitFor({state: "attached"});
  const tailId = await page.locator('select option[value^="outro-"]').getAttribute("value");
  await page.getByLabel("尾帧", {exact: true}).selectOption(tailId);
  await save.click();
  await page.getByText("已保存第 5 版", {exact: true}).waitFor();
  const music = page.frameLocator('iframe[title="四类曲库与混音试听"]');
  await music.getByRole("button", {name: "刷新项目"}).click();
  await music.locator("#revision").filter({hasText: /5/}).waitFor();
  await music.getByRole("region", {name: "爽文", exact: true}).locator("input[type=file]").setInputFiles([track1, track2]);
  await music.getByText("2 首", {exact: true}).waitFor();
  await music.getByRole("button", {name: "选用", exact: true}).first().click();
  await music.getByText("已保存到版本 6。", {exact: true}).waitFor();
  const first = (await cli("status", pid)).draft.music_selection.track_id;
  await music.getByRole("button", {name: "换一首", exact: true}).click();
  await music.getByText("已保存到版本 7。", {exact: true}).waitFor();
  const updated = (await cli("status", pid)).draft;
  assert.notEqual(updated.music_selection.track_id, first);
  assert.equal(updated.outro.asset_id, tailId);
  assert.equal(updated.segments[0].text, "网页复核后的开场");
  await music.getByLabel("含尾帧的成片混音").waitFor({timeout: 180_000});
  await shot("05-music");

  await page.goto("about:blank");
  await cli("edit", pid, "--base-rev", "7", "--patch", join(work, "competing.json"));
  await page.goto(cleanUrl + "&step=export");
  await page.getByText("实时同步", {exact: true}).waitFor();
  await page.locator(".revision-chip").filter({hasText: /8/}).waitFor();
  await page.waitForFunction(() => {
    const key = Object.keys(sessionStorage).find(key => key.startsWith("duanju:events:"));
    return key && JSON.parse(sessionStorage[key]).filter(item => item.stage === "draft" && item.state === "saved").length === 8;
  });
  const exported = await cli("export", pid, "--rev", "7", "--wait");
  assert.equal(exported.job.revision, 7);
  const root = join(home, "projects", pid);
  const reopened = JSON.parse(await readFile(join(root, exported.draft_json), "utf8"));
  assert.equal(reopened.segments[0].text, "网页复核后的开场");
  assert.equal(reopened.music_selection.track_id, updated.music_selection.track_id);
  assert.match(await readFile(join(root, exported.srt), "utf8"), /同步字幕验收/);
  const probe = JSON.parse((await execute(ffprobe, ["-v", "error", "-show_format", "-show_streams", "-of", "json",
    join(root, exported.mp4)], {windowsHide: true})).stdout);
  assert.deepEqual(probe.streams.map(stream => stream.codec_name), ["h264", "aac"]);
  assert(Math.abs(Number(probe.format.duration) - 134 / 1.1) < .05);
  for (const label of ["播放 MP4", "打开 SRT", "打开草稿 JSON"]) {
    const href = await page.getByRole("link", {name: new RegExp(label)}).getAttribute("href");
    assert.equal((await page.request.head(new URL(href, cleanUrl).href)).status(), 200);
  }
  await shot("06-export");
  console.log("Missed events replayed; CLI exported pinned revision 7 while 8 was current:", probe.format.duration, "seconds");

  const missing = join(work, "missing.mp4");
  const broken = await cli("draft", "--input", await data("broken.json", {
    request_id: "broken-then-recovered", source: {files: [missing]},
  }));
  await page.goto(broken.workbench_url);
  await page.getByText(/无法读取原片/).waitFor();
  await shot("07-retry");
  await copyFile(ep1, missing);
  await page.getByRole("button", {name: "重试任务", exact: true}).click();
  await page.getByText("missing.mp4", {exact: true}).first().waitFor();
  assert.deepEqual(browserErrors, []);
  console.log("Browser repaired a failed import via the real retry endpoint");

  const reopenedUrl = await cli("open", pid);
  assert.match(reopenedUrl.workbench_url, /#[a-f0-9]+$/);
  console.log("Acceptance passed. Media and runtime records:", work);
} catch (error) {
  if (page && screenDir) await page.screenshot({path: join(screenDir, "failed.png"), fullPage: true}).catch(() => {});
  console.error("Acceptance failure. Runtime records:", work, browserErrors);
  throw error;
} finally {
  await browser?.close();
  await cli("stop").catch(() => {});
}
