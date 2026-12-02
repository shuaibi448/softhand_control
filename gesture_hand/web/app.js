/* 手势软体手映射控制台 —— 前端逻辑。
 * 数据流：GET /api/state?seq=N 轮询（100ms）+ /frame.jpg 视频帧（~30fps）+ POST /api/do 动作。
 * 表单的真源在浏览器；保存/预览时把原始字符串发给后端，由后端按原 Tk 版规则解析校验。 */
"use strict";

const $ = (id) => document.getElementById(id);
const state = { meta: null, config: null, curve: {}, controller: {}, preview: {},
                running: false, page: "work", baseChannel: null, debugChannel: null,
                debugMode: "offset", debugLive: false, snapSel: null, logSeq: 0, calStep: 0, calChannel: "index",
                presets: {}, presetRevision: null, presetDraft: null, presetOriginal: null,
                presetEditRevision: null, presetBusy: false, presetsError: "", presetConfirm: null,
                videoPath: null, videoUploading: false, sourceChanging: false, startingPreview: false,
                videoMessage: "先选择电脑上的人手录像。" };
let frameTimer = null, pollTimer = null, lastFrameUrl = null;
let draftDirty = false, pendingInvalidation = null, formReview = null;
let rootTeaching = null, captureBusy = false, formGeneration = 0;

/* 实时发送：拖动滑块时按固定节奏下发 debug_move，尾值必发；
 * 同一时刻最多 1 个在途请求，拖动期间最多再积压 1 个尾值补发，
 * 避免慢串口上排队执行过期目标。 */
const liveSend = { timer: null, lastAt: 0, lastError: "", busy: false, pending: null };
const LIVE_INTERVAL_MS = 120;

/* ---------- 基础工具 ---------- */

async function post(action, args = {}) {
  if (["debug_move", "debug_reset", "reset_all"].includes(action) && !args.motion_guard) {
    const {connection_id, motion_epoch} = state.controller;
    args = {...args, motion_guard: {connection_id, motion_epoch}};
  }
  if (["pause", "disconnect", "emergency_stop", "debug_reset", "reset_all"].includes(action)) {
    clearTimeout(liveSend.timer);
    liveSend.timer = null;
    liveSend.pending = null;
    state.debugLive = false;
    $("debugLive").checked = false;
  }
  try {
    const res = await fetch("/api/do", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action, ...args }),
    });
    return await res.json();
  } catch (err) {
    toast("请求失败：" + err, true);
    return { ok: false, error: String(err) };
  }
}

function toast(message, isError = false) {
  const box = document.createElement("div");
  box.className = "toast" + (isError ? " error" : "");
  box.textContent = message;
  $("toasts").appendChild(box);
  setTimeout(() => box.remove(), isError ? 6000 : 3000);
}

function onResult(result, okMessage) {
  if (!result.ok) { toast(result.error || "操作未完成", true); return false; }
  if (okMessage) toast(okMessage);
  pollNow();
  return true;
}

const fmt = { 深色: "dark", 浅色: "light" };
function applyTheme(name) {
  document.documentElement.dataset.theme = fmt[name] || "dark";
  for (const pill of document.querySelectorAll("#themePills .pill"))
    pill.classList.toggle("active", pill.dataset.theme === name);
}

/* ---------- 页面切换 ---------- */

function selectPage(name) {
  state.page = name;
  for (const item of document.querySelectorAll(".nav-item"))
    item.classList.toggle("active", item.dataset.page === name);
  for (const page of document.querySelectorAll(".page"))
    page.hidden = page.id !== "page-" + name;
  updateCalPip();
}

/* 映射页画中画：预览运行时全程可见，采集人手/调映射都能对照画面 */
function updateCalPip() {
  $("calPip").hidden = !(state.running && state.page === "mapping");
}

/* ---------- 元数据驱动的表单构建 ---------- */

const SETTING_FIELDS = [
  ["camera", "摄像头编号"], ["width", "采集宽度"], ["height", "采集高度"],
  ["speed", "舵机速度（1–60）"], ["max_delta_per_second", "跟随爬坡率（步/秒，≥ 速度×50）"],
  ["send_hz", "最大发送频率"], ["alpha", "平滑系数（0–1）"],
];
const POSE_CHOICES = { "不触发": null, "张开": "open", "弯曲": "closed", "食指伸展": "point", "剪刀手": "victory" };
let poseLabelToKey = null;

function buildStatic() {
  const meta = state.meta;
  // 画面来源
  $("source").replaceChildren(...meta.sources.map(s => new Option(s === "视频回放" ? "导入视频识别" : s, s)));
  // 通道映射表
  const tbody = document.querySelector("#mapTable tbody");
  for (const ch of meta.channels) {
    const tr = document.createElement("tr");
    tr.innerHTML = `<td>${ch.label} · ID${ch.servo_id}</td>` +
      `<td><input type="checkbox" data-f="enabled" data-ch="${ch.name}"></td>` +
      `<td><input class="input" data-f="open_delta" data-ch="${ch.name}"></td>` +
      `<td><input class="input" data-f="closed_delta" data-ch="${ch.name}"></td>` +
      `<td><input class="input" data-f="human_open" data-ch="${ch.name}" readonly></td>` +
      `<td><input class="input" data-f="human_closed" data-ch="${ch.name}" readonly></td>`;
    tbody.appendChild(tr);
  }
  // 设置项
  const grid = $("settingsGrid");
  for (const [key, label] of SETTING_FIELDS) {
    const field = document.createElement("div");
    field.className = "field";
    field.innerHTML = `<label>${label}</label><input class="input" data-setting="${key}">`;
    grid.appendChild(field);
  }
  // 工作台六通道读数行
  const chanBox = $("channels");
  for (const ch of meta.channels) {
    const row = document.createElement("div");
    row.className = "chan";
    row.dataset.channel = ch.name;
    row.innerHTML = `<div class="chan-top"><span>${ch.label} · ID${ch.servo_id}</span>` +
      `<span class="readout">--</span></div><div class="progress"><div style="width:0%"></div></div>`;
    chanBox.appendChild(row);
  }
  // 通道下拉（基准标定 / 曲线）
  const labels = meta.channels.map(c => c.label);
  $("calChannel").replaceChildren(...meta.channels.map(c => new Option(c.label, c.name)));
  $("calChannel").value = state.calChannel;
  $("curveChannel").replaceChildren(...labels.map(l => new Option(l)));
  // 手势矩阵
  const ggrid = $("gestureGrid");
  for (const [key, label] of Object.entries(meta.gestures)) {
    if (key === "None") continue;
    const field = document.createElement("div");
    field.innerHTML = `<label>${label}</label>` +
      `<select class="select" data-gesture="${key}">` +
      Object.keys(POSE_CHOICES).map(c => `<option>${c}</option>`).join("") + `</select>`;
    ggrid.appendChild(field);
  }
  poseLabelToKey = Object.fromEntries(Object.entries(POSE_CHOICES).map(([k, v]) => [k, v]));
  // 六路舵机卡
  const sgrid = $("servoGrid");
  for (const ch of meta.channels) {
    const card = document.createElement("div");
    card.className = "servo";
    card.dataset.channel = ch.name;
    card.innerHTML = `<h4>${ch.label} · ID${ch.servo_id}</h4>` +
      `<div class="kv"><span class="k">相对</span><span class="v" data-role="pos">--</span></div>` +
      `<div class="kv"><span class="k">基准</span><span class="v" data-role="base">--</span></div>` +
      `<button class="btn">选中调试</button>`;
    card.querySelector("button").addEventListener("click", () => {
      state.debugChannel = ch.name;
      refreshServoSelection();
    });
    sgrid.appendChild(card);
  }
  state.debugChannel = meta.channels[0].name;
  refreshServoSelection();
}

function refreshServoSelection() {
  for (const card of document.querySelectorAll(".servo"))
    card.classList.toggle("selected", card.dataset.channel === state.debugChannel);
}

/* ---------- 表单 <-> 状态 ---------- */

function fillForm(config) {
  formGeneration++;
  const savedRoot = config.channels.thumb_root.palm_directions;
  rootTeaching = savedRoot ? { ...savedRoot } : null;
  draftDirty = false;
  formReview = null;
  state.config = config;
  for (const input of document.querySelectorAll("[data-setting]"))
    input.value = config[input.dataset.setting];
  // 工作台「跟随快慢」快捷入口与映射页设置项同步
  $("quickSpeed").value = config.speed;
  $("quickSlew").value = config.max_delta_per_second;
  updateQuickHint();
  $("mode").value = config.mode === "follow" ? "手指连续跟随" : "稳定手势切换";
  $("hand").value = { Any: "任意单手", Left: "左手", Right: "右手" }[config.hand];
  for (const input of document.querySelectorAll("#mapTable [data-f]")) {
    const value = config.channels[input.dataset.ch][input.dataset.f];
    if (input.type === "checkbox") input.checked = !!value;
    else input.value = value === null || value === undefined ? "" : String(value);
  }
  const reverse = { open: "张开", closed: "弯曲", point: "食指伸展", victory: "剪刀手" };
  for (const select of document.querySelectorAll("[data-gesture]"))
    select.value = reverse[config.gesture_map[select.dataset.gesture]] || "不触发";
  $("confirmed").checked = false;
  renderCalibration();
}

function gatherForm() {
  const config = JSON.parse(JSON.stringify(state.config));
  for (const input of document.querySelectorAll("[data-setting]"))
    config[input.dataset.setting] = input.value;
  config.mode = $("mode").value === "手指连续跟随" ? "follow" : "gesture";
  config.hand = $("hand").value;
  config.endpoints_confirmed = $("confirmed").checked;
  for (const input of document.querySelectorAll("#mapTable [data-f]")) {
    const field = input.dataset.f;
    if (field === "enabled") config.channels[input.dataset.ch].enabled = input.checked;
    else config.channels[input.dataset.ch][field] = input.value;
  }
  const mapping = {};
  for (const select of document.querySelectorAll("[data-gesture]")) {
    const pose = POSE_CHOICES[select.value];
    if (pose) mapping[select.dataset.gesture] = pose;
  }
  config.gesture_map = mapping;
  if (rootTeaching) {
    config.channels.thumb_root.palm_directions = { ...rootTeaching };
    config.channels.thumb_root.human_open = null;
    config.channels.thumb_root.human_closed = null;
  }
  for (const name of Object.keys(config.channels))
    config.channels[name].curve_points = state.curve[name] || [];
  return config;
}

function markDirty() {
  if (!draftDirty) {
    pendingInvalidation = post("invalidate_endpoints").then(result => {
      if (!result.ok) toast(result.error, true);
      return result;
    });
  }
  draftDirty = true;
  formReview = null;
  $("confirmed").checked = false;
  renderCalibration();
}

function currentReview(controller) {
  return { connection_id: controller.connection_id, confirmation_revision: controller.confirmation_revision };
}

async function applyMapping() {
  if (pendingInvalidation) await pendingInvalidation;
  const config = gatherForm();
  if (config.endpoints_confirmed && !formReview) {
    toast("请重新勾选端点确认", true);
    return;
  }
  const result = await post("apply_config", {config, review: formReview});
  if (onResult(result)) fillForm(result.config);
}

function updateQuickHint() {
  const speed = Number($("quickSpeed").value), slew = Number($("quickSlew").value);
  const need = (speed > 0 ? speed : 1) * 50;
  const slow = slew > 0 && slew < need;
  $("quickHint").textContent = slow
    ? `⚠ 爬坡率 ${slew} 低于速度×50（${need}），跟随会被拖到约 ${Math.round(slew / 50)} 的手感；建议 ≥ ${need}（默认 20000 = 不设瓶颈）。应用后需重新启用跟随。`
    : `速度决定舵机转多快；爬坡率需不低于 速度×50（当前 ≥ ${need}）。默认 20000 = 软件不设瓶颈。应用后需重新启用跟随。`;
  $("quickHint").classList.toggle("warn", slow);
}

/* 快速标定的草稿沿用完整通道表；不另建一套配置，也不自动发送动作。 */
function calField(field) {
  return document.querySelector(`#mapTable [data-ch="${state.calChannel}"][data-f="${field}"]`);
}
const thumbPoses = {
  thumb_root: {
    title: "拇指根部 · 让开与靠向食指",
    a: "整根拇指从食指侧让开", b: "整根拇指靠向自然放松的食指",
    help: "食指自然放松，保持拇指中段和末节的形状，只从根部摆动。手腕、指根和拇指保持入镜。",
    motor: "单独调 ID 6。增加步数会让整根拇指靠向自然放松的食指，B 的实测步数应大于 A。"
  },
  thumb_mid: {
    title: "拇指中段 · 单独弯曲掌指关节",
    a: "中段自然舒展", b: "从掌指关节弯下中段",
    help: "保持拇指根部朝向和末节弯曲程度，只改变掌指关节（拇指中间这一节与掌骨之间）的弯曲。",
    motor: "单独调 ID 8，让中段从自然姿态到可重复的安全弯曲。按实物记录这两个位置的步数。"
  },
  thumb_tip: {
    title: "拇指指尖 · 单独弯曲末节",
    a: "末节自然舒展", b: "从指间关节弯下指尖",
    help: "保持拇指根部和中段的姿态，只弯最靠近指甲的关节。",
    motor: "单独调 ID 5，让末节从自然姿态到可重复的安全弯曲。按实物记录这两个位置的步数。"
  }
};
const fingerPoses = {
  title: "采集人手张开与弯曲", a: "自然张开", b: "弯曲手指",
  help: "让所选手指自然张开，再弯到舒适且可重复的位置。",
  motor: "在基准调试中小幅调整本通道，分别找到自然张开和安全弯曲的位置。"
};

function rootPreview() {
  const a = rootTeaching?.human_open, b = rootTeaching?.human_closed;
  if (!a || !b) return "分别保持 A、B 并采集，两端至少相差 " + state.meta.thumb_min_arc_deg + "°。";
  const dot = (u, v) => u.reduce((sum, x, i) => sum + x * v[i], 0);
  const arc = Math.round(Math.acos(Math.max(-1, Math.min(1, dot(a, b)))) * 180 / Math.PI);
  const d = state.preview.thumb_direction;
  const prefix = "A、B 相差 " + arc + "°。";
  if (!d) return prefix + "等待清晰的掌面和拇指根部画面。";
  const travel = b.map((x, i) => x - a[i]);
  const ratio = dot(d.map((x, i) => x - a[i]), travel) / dot(travel, travel);
  return prefix + "当前画面 A → B：" + Math.round(100 * Math.max(0, Math.min(1, ratio))) + "%（人手预览）";
}
function bendPreview(name) {
  const a = chanVal(name, "human_open"), b = chanVal(name, "human_closed");
  if (a === "" || b === "" || Math.abs(Number(b) - Number(a)) < .05)
    return "分别采集本节的舒展和弯曲姿态。";
  const current = state.preview.thumb_bends?.[name];
  if (current == null) return "等待清晰的拇指画面。";
  const ratio = (current - Number(a)) / (Number(b) - Number(a));
  return "当前画面 A → B：" + Math.round(100 * Math.max(0, Math.min(1, ratio))) + "%（人手预览）";
}
function calReady() {
  const open = chanVal(state.calChannel, "human_open"), closed = chanVal(state.calChannel, "human_closed");
  const a = chanVal(state.calChannel, "open_delta"), b = chanVal(state.calChannel, "closed_delta");
  const root = state.calChannel === "thumb_root";
  return { human: root ? !!(rootTeaching?.human_open && rootTeaching?.human_closed) :
    open !== "" && closed !== "" && Number.isFinite(Number(open)) &&
    Number.isFinite(Number(closed)) && Math.abs(Number(closed) - Number(open)) >= .05,
    robot: /^-?\d+$/.test(a) && /^-?\d+$/.test(b) && (root ? Number(b) > Number(a) : Number(a) !== Number(b)) };
}
function renderCalibration() {
  const ch = state.meta.channels.find(c => c.name === state.calChannel);
  for (const panel of document.querySelectorAll("[data-cal-step]"))
    panel.hidden = Number(panel.dataset.calStep) !== state.calStep;
  for (const button of document.querySelectorAll("[data-cal-goto]"))
    button.classList.toggle("active", Number(button.dataset.calGoto) === state.calStep);
  const pose = thumbPoses[ch.name] || fingerPoses;
  const root = ch.name === "thumb_root";
  $("calPoseTitle").textContent = pose.title;
  $("calPoseHelp").textContent = pose.help + " 每个姿态稳定约 1 秒再采集。";
  $("calMotorHelp").textContent = pose.motor + " 到位后返回本页，读取相对当前基准的步数。";
  $("calPoseA").textContent = $("calMotorA").textContent = "A · " + pose.a;
  $("calPoseB").textContent = $("calMotorB").textContent = "B · " + pose.b;
  let preview = "姿态 A 对应 0%，姿态 B 对应 100%。";
  if (root) preview = rootPreview();
  else if (thumbPoses[ch.name]) preview = bendPreview(ch.name);
  $("calPosePreview").textContent = preview;
  for (const [key, id] of [["human_open", "calHumanOpen"], ["human_closed", "calHumanClosed"]]) {
    const input = document.querySelector('#mapTable [data-ch="thumb_root"][data-f="' + key + '"]');
    input.placeholder = rootTeaching?.[key] ? "已采掌面方向" : "";
    const scalar = chanVal(ch.name, key);
    let reading = scalar || "未采集";
    if (root && scalar) reading = "已有旧版指标，请重新示教此姿态";
    if (root && rootTeaching?.[key]) reading = "已采集掌面方向";
    $(id).textContent = reading;
  }
  for (const [id, field] of [["calRobotOpen", "open_delta"], ["calRobotClosed", "closed_delta"]])
    if (document.activeElement !== $(id)) $(id).value = chanVal(ch.name, field);
  $("calEnabled").checked = calField("enabled").checked;
  const ready = calReady();
  $("calEnabled").disabled = !$("calEnabled").checked && !(ready.human && ready.robot);
  $("calSummary").textContent = `${ch.label} · ID${ch.servo_id}\n人手姿态：${ready.human ? "已采集 A、B" : "尚未完成，请回第 2 步"}\n` +
    `A · ${pose.a}：${chanVal(ch.name,"open_delta") || "未记录"} 步\nB · ${pose.b}：${chanVal(ch.name,"closed_delta") || "未记录"} 步\n` +
    (ready.robot ? "请现场核对这两个位置均安全，再启用本通道。" :
      root ? "请回第 3 步核对 ID 6，靠向食指的 B 步数须大于 A。" : "请回第 3 步记录两个不同的安全位置。");
  $("calProgress").textContent = `${ch.label} · 第 ${state.calStep + 1} / 4 步`;
  $("btnCalPrev").disabled = state.calStep === 0;
  $("btnCalNext").disabled = state.calStep === 3 || (state.calStep === 1 && !ready.human) || (state.calStep === 2 && !ready.robot);
  $("btnCalNext").textContent = state.calStep === 3 ? "在下方核对并保存" : "下一步";
}
function sourceHelp() {
  const video = $("source").value === "视频回放";
  $("sourceHelp").textContent = video
    ? "选择已有的人手录像，播放并检查识别效果；文件只保存在本机，录像不用于实机跟随。"
    : "实时识别人手。未做人手标定时，握拳不一定显示 100%。";
  $("videoEmpty").textContent = video ? (state.videoPath ? "视频已就绪\n\n点击“开始识别”从头播放\n也可以选择其他录像" : "先选择一段人手录像\n\n1. 点击“选择视频”\n2. 导入后点击“开始识别”") :
    "让手进入画面\n\n点击“开始预览”打开摄像头";
  $("btnStart").textContent = video ? "开始识别" : "开始预览";
  updateVideoControls();
}

function updateVideoControls() {
  const video = $("source").value === "视频回放";
  const busy = state.videoUploading || state.sourceChanging || state.startingPreview;
  $("btnChooseVideo").hidden = !video;
  $("videoFileInfo").hidden = !video;
  $("videoFileInfo").textContent = state.videoMessage;
  $("btnStart").disabled = busy || state.running;
  $("btnChooseVideo").disabled = busy || state.running;
  $("videoFile").disabled = busy || state.running;
  $("source").disabled = busy;
}

function uploadVideo(file) {
  // XHR 才有上传进度事件；进度写入 state.videoMessage，由轮询渲染到页面。
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("POST", `/api/video?name=${encodeURIComponent(file.name)}`);
    xhr.setRequestHeader("Content-Type", "application/octet-stream");
    xhr.upload.addEventListener("progress", (e) => {
      if (e.lengthComputable)
        state.videoMessage = `正在导入 ${file.name}… ${Math.round(e.loaded / e.total * 100)}%`;
    });
    xhr.addEventListener("load", () => {
      let payload = null;
      try { payload = JSON.parse(xhr.responseText); } catch { /* 非 JSON 响应按失败处理 */ }
      resolve({ status: xhr.status, payload });
    });
    xhr.addEventListener("error", () => reject(new Error("网络错误，请重试")));
    xhr.send(file);
  });
}

async function importVideoFile() {
  const file = $("videoFile").files[0];
  if (!file) return;
  state.videoPath = null;
  const limit = state.meta.video_upload_max_bytes;
  if (!file.size || file.size > limit) {
    state.videoMessage = `请选择非空且不超过 ${Math.round(limit / 1024 / 1024)} MB 的视频。`;
    toast(state.videoMessage, true); $("videoFile").value = ""; updateVideoControls(); return;
  }
  state.videoUploading = true;
  state.videoMessage = `正在导入 ${file.name}…`;
  updateVideoControls();
  try {
    const { status, payload } = await uploadVideo(file);
    if (status < 200 || status >= 300 || !payload || !payload.ok)
      throw new Error(payload?.error || "视频导入失败");
    state.videoPath = payload.path;
    state.videoMessage = `已导入：${file.name}（${(file.size / 1024 / 1024).toFixed(1)} MB），点击“开始识别”。`;
    toast("视频已导入，点击“开始识别”");
  } catch (error) {
    state.videoMessage = `导入失败：${error.message}。请重新选择视频。`;
    toast(state.videoMessage, true);
  } finally {
    state.videoUploading = false; $("videoFile").value = ""; sourceHelp();
  }
}
async function sampleRobotEndpoint(field) {
  const name = state.calChannel;
  const result = await post("sample_position", { channel: name });
  if (!result.ok) { toast(result.error, true); return; }
  document.querySelector(`#mapTable [data-ch="${name}"][data-f="${field}"]`).value = String(result.value);
  markDirty();
  toast("已读取当前位置，尚未保存；没有执行运动");
}

/* ---------- 曲线编辑器 ---------- */

function curveChannelName() {
  const label = $("curveChannel").value;
  return state.meta.channels.find(c => c.label === label).name;
}

function renderCurve() {
  const meta = state.meta;
  const name = curveChannelName();
  const points = state.curve[name] || [];
  const fields = document.querySelector(`#mapTable [data-ch="${name}"][data-f="open_delta"]`);
  const closedField = document.querySelector(`#mapTable [data-ch="${name}"][data-f="closed_delta"]`);
  const tbody = document.querySelector("#curveTable tbody");
  tbody.replaceChildren();
  const open = parseInt(fields.value, 10), closed = parseInt(closedField.value, 10);
  const limit = meta.channels.find(c => c.name === name).limit;
  let status;
  if (!fields.value || !closedField.value || isNaN(open) || isNaN(closed)) {
    status = "请先填写该通道的两个实测端点。";
  } else if (open === closed || Math.abs(open) > limit || Math.abs(closed) > limit) {
    status = "请先核对两个端点：端点需不同且在软件边界内。";
  } else {
    const nodes = [{ ratio: 0, delta: open }, ...points.map(p => ({ ...p })), { ratio: 1, delta: closed }];
    nodes.forEach((node, i) => {
      const tr = document.createElement("tr");
      tr.dataset.kind = i === 0 ? "open" : i === nodes.length - 1 ? "closed" : `point:${i - 1}`;
      tr.innerHTML = `<td>${Math.round(node.ratio * 1000) / 10}%</td><td>${node.delta}</td>` +
        `<td>${i === 0 ? "张开端点" : i === nodes.length - 1 ? "弯曲端点" : "实测中间点"}</td>`;
      tbody.appendChild(tr);
    });
    drawCurveSvg(nodes, open, closed);
    status = `${$("curveChannel").value}：` + (points.length
      ? `${points.length}个中间点，分段线性插值；步数沿端点方向单调。` : "两端点线性映射。");
  }
  $("curveStatus").textContent = status;
}

function drawCurveSvg(nodes, open, closed) {
  const svg = $("curveSvg");
  const W = 400, H = 170, x0 = 40, x1 = W - 12, y0 = 14, y1 = H - 26;
  const low = Math.min(open, closed), high = Math.max(open, closed);
  const span = Math.max(1, high - low);
  const xy = (r, d) => [x0 + r * (x1 - x0), y1 - (d - low) / span * (y1 - y0)];
  const parts = [`<line x1="${x0}" y1="${y0}" x2="${x0}" y2="${y1}" stroke="var(--border)"/>`,
                 `<line x1="${x0}" y1="${y1}" x2="${x1}" y2="${y1}" stroke="var(--border)"/>`,
                 `<line x1="${x0}" y1="${y1}" x2="${x1}" y2="${y1}" stroke="var(--border)"/>`,
                 `<text x="${x0 - 4}" y="${y0 + 4}" text-anchor="end">${high}</text>`,
                 `<text x="${x0 - 4}" y="${y1 + 4}" text-anchor="end">${low}</text>`];
  for (const r of [0, .5, 1])
    parts.push(`<text x="${xy(r, low)[0]}" y="${y1 + 14}" text-anchor="middle">${Math.round(r * 100)}%</text>`);
  const line = (a, b, dash) => {
    const p1 = xy(a.ratio, a.delta), p2 = xy(b.ratio, b.delta);
    parts.push(`<line x1="${p1[0]}" y1="${p1[1]}" x2="${p2[0]}" y2="${p2[1]}" stroke="var(--muted)" stroke-dasharray="${dash}"/>`);
  };
  line(nodes[0], nodes[nodes.length - 1], "4 3");
  parts.push(`<polyline fill="none" stroke="var(--accent)" stroke-width="2" points="` +
    nodes.map(n => xy(n.ratio, n.delta).join(",")).join(" ") + `"/>`);
  for (const n of nodes) {
    const [x, y] = xy(n.ratio, n.delta);
    parts.push(`<circle cx="${x}" cy="${y}" r="3.5" fill="var(--accent)"/>`);
  }
  svg.innerHTML = parts.join("");
}

/* ---------- 视频帧 ---------- */

function frameLoop() {
  if (!state.running) return;
  // 工作台大画面与映射页画中画共用同一次取帧：一次请求，两处显示
  const wantWork = state.page === "work" && !$("video").hidden;
  const wantPip = state.page === "mapping" && !$("calPip").hidden;
  if (!document.hidden && (wantWork || wantPip)) {
    fetch(`/frame.jpg?t=${Date.now()}`)
      .then(res => res.ok ? res.blob() : null)
      .then(blob => {
        if (!blob) return;
        const url = URL.createObjectURL(blob);
        if (wantWork) $("video").src = url;
        if (wantPip) $("calPipImg").src = url;
        if (lastFrameUrl) URL.revokeObjectURL(lastFrameUrl);
        lastFrameUrl = url;
      })
      .catch(() => { /* 相机尚未就绪：下一轮再取 */ });
  }
  frameTimer = setTimeout(frameLoop, document.hidden ? 500 : 33);
}

function setPreviewUI(running) {
  state.running = running;
  $("video").hidden = !running;
  $("videoEmpty").hidden = running;
  updateCalPip();
  clearTimeout(frameTimer);
  if (running) frameLoop();
  else sourceHelp();
  updateVideoControls();
}

/* ---------- 状态轮询渲染 ---------- */

let pollDelay = 100;
async function poll() {
  try {
    const res = await fetch(`/api/state?seq=${state.logSeq}`);
    if (!res.ok) throw new Error(res.status);
    renderState(await res.json());
    pollDelay = 100;
  } catch { pollDelay = 1000; /* 服务未就绪或已关闭：降频重试 */ }
  pollTimer = setTimeout(poll, document.hidden ? 1000 : pollDelay);
}

function pollNow() { clearTimeout(pollTimer); poll(); }

function renderState(data) {
  state.config = data.config;
  state.logSeq = data.seq;
  const c = data.controller;
  state.controller = c;
  state.curve = data.curve_points;
  syncPresets(data);
  // 连接与跟随按钮
  const connected = c.connected, armed = c.armed, faulted = c.faulted;
  $("btnConnect").disabled = connected;
  for (const button of document.querySelectorAll("[data-snap]")) button.disabled = !connected;
  $("btnArm").disabled = !(connected && !armed && !faulted) || !!c.sequence?.running;
  $("btnRecord").textContent = c.recording ? "停止录制" : "录制 CSV";
  const calibratable = connected && !faulted;
  for (const id of ["btnResetAll", "btnRebase", "btnDebugBaseRestore"])
    $(id).disabled = !calibratable;
  // 徽标
  const badge = $("badge");
  const [badgeText, fault] = faulted ? ["故障锁定 · 请检查", true]
    : c.sequence?.running ? ["实机动作运行中", false]
    : armed ? ["实机跟随", false]
    : connected ? ["已连接 · 跟随暂停", false] : ["仅预览 · 未连接总线", false];
  badge.textContent = badgeText;
  badge.classList.toggle("fault", fault);
  // 预览信息
  const p = data.preview;
  state.preview = p;
  $("fps").textContent = `${(p.fps || 0).toFixed(1)} FPS`;
  $("gesture").textContent = p.gesture_label || "等待画面";
  $("score").textContent = p.score_text || "稳定识别后才触发手势动作";
  $("signal").textContent = p.signal_text || "识别与机械手连接独立；仅预览时不访问串口。";
  setPreviewUI(p.running);
  // 通道读数
  for (const ch of state.meta.channels) {
    const row = document.querySelector(`.chan[data-channel="${ch.name}"]`);
    if (!row) continue;
    const value = c.values[ch.name] || 0;
    row.querySelector(".progress > div").style.width = `${Math.round(value * 100)}%`;
    const target = c.targets[ch.name];
    const cfg = state.config.channels[ch.name];
    const directions = cfg.palm_directions;
    const calibrated = directions ? !!(directions.human_open && directions.human_closed) :
      cfg.human_open !== null && cfg.human_closed !== null && Math.abs(cfg.human_closed - cfg.human_open) >= .05;
    if (directions && state.config.mode === "follow" && (!calibrated || !p.thumb_direction || c.values[ch.name] == null)) {
      row.querySelector(".progress > div").style.width = "0%";
      row.querySelector(".readout").textContent = calibrated ? "等待根部方向" : "待采齐根部 A、B";
      continue;
    }
    row.querySelector(".readout").textContent =
      target === null || target === undefined
        ? `${calibrated ? "标定" : "原始"} ${Math.round(value * 100)}% / ${cfg.closed_delta === null ? "待设置端点" : cfg.enabled ? "等待目标" : "未启用"}`
        : `${calibrated ? "标定" : "原始"} ${Math.round(value * 100)}%  /  ${target >= 0 ? "+" : ""}${target}步`;
  }
  // 基准标定状态（跟随当前所选通道）
  renderCalibration();
  // 基准调试页
  $("debugConnection").textContent = faulted ? "故障锁定；处理后再调试"
    : connected ? `当前调试：${debugLabel()}（${armed ? "跟随中" : "跟随暂停"}）`
    : "未连接总线；调试动作需先连接";
  $("btnDebugArm").disabled = !connected || faulted || armed || !!(c.sequence && c.sequence.running);
  $("btnDebugPause").disabled = !connected;
  $("debugFollowHint").textContent = !connected ? "未连接总线；连接后可启用跟随"
    : faulted ? "故障锁定；重新连接后可启用跟随"
    : armed ? "跟随中；调试动作/改基准会自动暂停"
    : "跟随需要工作台预览里有稳定的手";
  for (const card of document.querySelectorAll(".servo")) {
    const name = card.dataset.channel;
    card.querySelector('[data-role="pos"]').textContent = c.feedback[name] === undefined ? "--" : String(c.feedback[name]) + " 步";
    const b = c.bases[name];
    card.querySelector('[data-role="base"]').textContent = b === undefined || b === null ? "--" : String(b);
  }
  // 快照列表
  renderSnapshotList("snapAuto", c.base_history.auto, "auto");
  renderSnapshotList("snapManual", c.base_history.manual, "manual");
  // 日志（逐行 div，配合 CSS 新行淡入；与 project17 的 logbox 同一模式）
  if (data.logs && data.logs.length) {
    const box = $("logbox");
    // 用户上翻查看历史时不强制拉底；只有本来就停在底部附近才跟随新行滚动。
    const nearBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 40;
    for (const line of data.logs) {
      const div = document.createElement("div");
      div.textContent = line;
      box.appendChild(div);
    }
    while (box.childElementCount > 1500) box.removeChild(box.firstChild);
    if (nearBottom) box.scrollTop = box.scrollHeight;
  }
  // 页脚事件
  for (const event of data.events || []) { $("footer").textContent = event; }
  // 端口
  if (data.ports && data.ports.length && !$("port").value) $("port").value = data.ports[0];
  updatePresetControls();
}

function debugLabel() {
  const ch = state.meta.channels.find(x => x.name === state.debugChannel);
  return ch ? ch.label : "--";
}

function renderSnapshotList(id, items, kind) {
  const list = $(id);
  if (state.snapSel?.kind === kind && !(items || []).some(item => item.id === state.snapSel.snapshot_id)) {
    state.snapSel = null;
  }
  list.replaceChildren();
  if (!items || !items.length) {
    const li = document.createElement("li");
    li.className = "empty-item";
    li.textContent = "（暂无快照；连接后保存）";
    list.appendChild(li);
    return;
  }
  items.forEach(item => {
    const li = document.createElement("li");
    li.textContent = `${item.time} · ${item.source}`;
    if (state.snapSel?.kind === kind && state.snapSel.snapshot_id === item.id) li.classList.add("selected");
    li.addEventListener("click", () => {
      state.snapSel = { kind, snapshot_id: item.id };
      renderSnapshotList(id, items, kind);
      pollNow();
    });
    list.appendChild(li);
  });
}

/* ---------- 动作绑定 ---------- */

function bindActions() {
  // 导航 / 主题
  for (const item of document.querySelectorAll(".nav-item"))
    item.addEventListener("click", () => selectPage(item.dataset.page));
  for (const name of state.meta.themes) {
    const pill = document.createElement("button");
    pill.className = "pill";
    pill.dataset.theme = name;
    pill.textContent = name;
    pill.addEventListener("click", async () => {
      applyTheme(name);
      await post("set_theme", { theme: name });
    });
    $("themePills").appendChild(pill);
  }
  // 预览
  $("source").addEventListener("change", async () => {
    state.sourceChanging = true; updateVideoControls();
    try {
      if (state.running && !onResult(await post("stop_preview"))) return;
      onResult(await post("set_source", { source: $("source").value }));
    } finally { state.sourceChanging = false; sourceHelp(); }
  });
  $("btnChooseVideo").addEventListener("click", () => $("videoFile").click());
  $("videoFile").addEventListener("change", importVideoFile);
  $("btnStart").addEventListener("click", async () => {
    if ($("source").value === "视频回放" && !state.videoPath) {
      $("videoFile").click(); return;
    }
    state.startingPreview = true; updateVideoControls();
    try {
      onResult(await post("start_preview", {
        camera: val("camera"), width: val("width"), height: val("height"), hand: $("hand").value,
        video_path: $("source").value === "视频回放" ? state.videoPath : null,
      }));
    } finally { state.startingPreview = false; updateVideoControls(); }
  });
  $("btnStop").addEventListener("click", () => post("stop_preview").then(r => onResult(r)));
  $("btnRecord").addEventListener("click", () => post("record").then(r => onResult(r)));
  // 连接与跟随
  $("btnRefreshPorts").addEventListener("click", () => post("refresh_ports").then(r => onResult(r)));
  // 总线类型/串口号改动即记住，下次启动直接预填（不发起连接，成功时不弹提示）
  const saveBus = () => post("set_bus", { bus_kind: $("busKind").value, port: $("port").value.trim() })
    .then(r => { if (!r.ok) onResult(r); });
  $("busKind").addEventListener("change", saveBus);
  $("port").addEventListener("change", saveBus);
  $("btnConnect").addEventListener("click", () => {
    post("connect", { port: $("port").value.trim() }).then(r => onResult(r));
  });
  $("btnRead").addEventListener("click", () => post("read_positions").then(r => onResult(r)));
  $("btnDisconnect").addEventListener("click", () => post("disconnect").then(r => onResult(r)));
  $("btnPause").addEventListener("click", () => post("pause").then(r => onResult(r)));
  $("btnResetAll").addEventListener("click", async () => {
    if (!confirm(`全局复位会以速度 ${val("speed")} 驱动六路舵机回到当前基准。已核对基准和运动空间，继续复位？`)) return;
    onResult(await post("reset_all", { speed: val("speed") }));
  });
  $("btnEstop").addEventListener("click", () => post("emergency_stop").then(r => onResult(r)));
  $("btnArm").addEventListener("click", armFollow);
  // 基准标定
  $("calChannel").addEventListener("change", () => { state.calChannel = $("calChannel").value; renderCalibration(); });
  for (const button of document.querySelectorAll("[data-cal-goto]"))
    button.addEventListener("click", () => { state.calStep = Number(button.dataset.calGoto); renderCalibration(); });
  $("btnCalPrev").addEventListener("click", () => { state.calStep--; renderCalibration(); });
  $("btnCalNext").addEventListener("click", () => { state.calStep++; renderCalibration(); });
  $("btnCalWork").addEventListener("click", () => selectPage("work"));
  $("btnWizardOpen").addEventListener("click", () => capture("human_open", state.calChannel));
  $("btnWizardClosed").addEventListener("click", () => capture("human_closed", state.calChannel));
  $("btnCalDebug").addEventListener("click", () => { state.debugChannel = state.calChannel; refreshServoSelection(); selectPage("base"); });
  $("btnBackCalibration").addEventListener("click", () => { state.calChannel = state.debugChannel; $("calChannel").value = state.calChannel; state.calStep = 2; renderCalibration(); selectPage("mapping"); });
  $("btnRobotOpen").addEventListener("click", () => sampleRobotEndpoint("open_delta"));
  $("btnRobotClosed").addEventListener("click", () => sampleRobotEndpoint("closed_delta"));
  for (const [id, field] of [["calRobotOpen", "open_delta"], ["calRobotClosed", "closed_delta"]])
    $(id).addEventListener("input", () => { calField(field).value = $(id).value; markDirty(); });
  $("calEnabled").addEventListener("change", () => { calField("enabled").checked = $("calEnabled").checked; markDirty(); });
  $("btnDebugBaseRestore").addEventListener("click", () => post("restore_base", { channel: state.debugChannel }).then(r => onResult(r)));
  $("btnRebase").addEventListener("click", async () => {
    if (!confirm("把软体手当前的实际姿态记为新的零点基准？\n\n" +
        "· 不会驱动任何舵机，只重设基准\n" +
        "· 请先让手停在锚点姿态（建议松力矩后手动摆好）\n" +
        "· 旧端点确认会立即失效，映射端点需按新基准重新核对\n" +
        "现在重设？"))
      return;
    onResult(await post("rebase"));
  });
  // 映射表
  document.querySelector("#mapTable").addEventListener("input", (e) => {
    if (e.target.dataset.f) markDirty();
  });
  document.querySelector("#mapTable").addEventListener("change", (e) => {
    if (e.target.dataset.f) { markDirty(); renderCurve(); }
  });
  $("btnCapOpen").addEventListener("click", () => capture("human_open"));
  $("btnCapClosed").addEventListener("click", () => capture("human_closed"));
  // 曲线
  $("curveChannel").addEventListener("change", renderCurve);
  $("btnCurveAdd").addEventListener("click", async () => {
    const name = curveChannelName();
    const result = await post("curve_add", {
      channel: name, ratio: $("curveRatio").value, delta: $("curveDelta").value,
      open_delta: chanVal(name, "open_delta"), closed_delta: chanVal(name, "closed_delta"),
    });
    if (!result.ok) { toast(result.error, true); return; }
    state.curve = result.curve_points;
    markDirty();
    renderCurve();
    $("footer").textContent = "中间点已更新，尚未保存；核对当前锚点和工作点后再确认并应用。";
  });
  $("btnCurveRemove").addEventListener("click", async () => {
    const selected = document.querySelector("#curveTable tr.selected");
    if (!selected || !selected.dataset.kind.startsWith("point:")) {
      toast("请选择一个中间点；0%与100%端点请在上表修改", true); return;
    }
    const result = await post("curve_remove", { channel: curveChannelName(), index: Number(selected.dataset.kind.split(":")[1]) });
    if (!result.ok) { toast(result.error, true); return; }
    state.curve = result.curve_points;
    markDirty();
    renderCurve();
  });
  $("btnCurveReset").addEventListener("click", async () => {
    const result = await post("curve_reset", { channel: curveChannelName() });
    if (!result.ok) { toast(result.error, true); return; }
    state.curve = result.curve_points;
    markDirty();
    renderCurve();
  });
  document.querySelector("#curveTable").addEventListener("click", (e) => {
    const tr = e.target.closest("tr");
    if (!tr) return;
    for (const row of document.querySelectorAll("#curveTable tr")) row.classList.remove("selected");
    tr.classList.add("selected");
    if (tr.dataset.kind.startsWith("point:")) {
      const point = state.curve[curveChannelName()][Number(tr.dataset.kind.split(":")[1])];
      $("curveRatio").value = String(Math.round(point.ratio * 1000) / 10);
      $("curveDelta").value = String(point.delta);
    }
  });
  // 设置与确认
  document.querySelector("#settingsGrid").addEventListener("input", markDirty);
  $("mode").addEventListener("change", markDirty);
  $("hand").addEventListener("change", markDirty);
  $("confirmed").addEventListener("change", async () => {
    if (!$("confirmed").checked) { markDirty(); return; }
    if (pendingInvalidation) await pendingInvalidation;
    const res = await fetch("/api/state?seq=" + state.logSeq);
    const {controller} = await res.json();
    if (!controller.connected || controller.faulted) {
      $("confirmed").checked = false;
      toast("请先连接软体手并核对基准", true);
      return;
    }
    if ($("confirmed").checked) formReview = currentReview(controller);
  });
  $("btnApply").addEventListener("click", applyMapping);
  // 工作台快捷入口：只改速度与爬坡率两个值，基于已保存配置下发，不夹带映射页未应用的编辑
  $("quickSpeed").addEventListener("input", updateQuickHint);
  $("quickSlew").addEventListener("input", updateQuickHint);
  $("btnQuickApply").addEventListener("click", async () => {
    if (draftDirty) { toast("映射页有未保存修改，请先应用或重新加载", true); return; }
    const speed = Number($("quickSpeed").value), slew = Number($("quickSlew").value);
    if (!Number.isInteger(speed) || speed < 1 || speed > 60) { toast("舵机速度须为 1–60 的整数", true); return; }
    if (!(slew >= 1 && slew <= 20000)) { toast("爬坡率须在 1–20000 之间", true); return; }
    // Backend.gather() expects the form's vocabulary: hand arrives as its Chinese label.
    const handLabel = { Any: "任意单手", Left: "左手", Right: "右手" }[state.config.hand];
    const config = { ...state.config, hand: handLabel, speed, max_delta_per_second: slew, endpoints_confirmed: false };
    const result = await post("apply_config", { config });
    onResult(result);
    if (result.ok) {
      fillForm(result.config);
      toast(`跟随参数已保存：速度 ${speed}，爬坡率 ${slew}`);
    }
  });
  $("btnReload").addEventListener("click", async () => {
    const result = await post("reload_config");
    if (result.ok) { fillForm(result.config); renderCurve(); toast("已重新加载配置"); }
    else toast(result.error, true);
  });
  $("btnManual").addEventListener("click", () => post("open_manual"));
  // 基准调试
  for (const btn of document.querySelectorAll("#debugMode .seg-btn")) {
    btn.addEventListener("click", () => {
      state.debugMode = btn.dataset.mode;
      for (const b of document.querySelectorAll("#debugMode .seg-btn")) b.classList.toggle("active", b === btn);
      $("debugStatus").textContent = baseDebugStatus();
    });
  }
  $("debugLive").addEventListener("change", () => {
    state.debugLive = $("debugLive").checked;
    if (!state.debugLive) { clearTimeout(liveSend.timer); liveSend.timer = null; liveSend.pending = null; }
    else if (!state.controller.connected) toast("未连接总线；连接后拖动滑块才会驱动", true);
    $("debugStatus").textContent = baseDebugStatus();
  });
  $("debugSlider").addEventListener("input", () => {
    $("debugEntry").value = $("debugSlider").value;
    syncSliderFill();
    if (state.debugLive) {
      const {connection_id, motion_epoch} = state.controller;
      liveSend.pending = {channel: state.debugChannel, mode: state.debugMode,
        value: $("debugEntry").value, speed: $("debugSpeed").value, motion_guard: {connection_id, motion_epoch}};
      scheduleLiveSend();
    }
  });
  $("debugEntry").addEventListener("input", syncSliderFill);
  $("btnDebugRun").addEventListener("click", runDebug);
  $("btnDebugZero").addEventListener("click", () => {
    const base = state.controller.bases[state.debugChannel] || 0;
    $("debugEntry").value = state.debugMode === "offset" ? "0" : String(base);
    syncSliderFill();
    // 复位走受信基准路径：舵机停在包络外的远端点时也能一步回基准
    post("debug_reset", { channel: state.debugChannel }).then(r => onResult(r));
  });
  for (const btn of document.querySelectorAll(".quick [data-step]")) {
    btn.addEventListener("click", () => {
      const current = parseInt($("debugEntry").value, 10) || 0;
      $("debugEntry").value = String(current + Number(btn.dataset.step));
      syncSliderFill();
      runDebug();
    });
  }
  $("btnDebugBaseHere").addEventListener("click", () =>
    post("base_here", { channel: state.debugChannel }).then(r => onResult(r)));
  $("btnDebugBaseApply").addEventListener("click", () =>
    post("set_base", { channel: state.debugChannel, value: $("debugEntry").value }).then(r => onResult(r)));
  // 跟随开关：调试动作/改基准都会暂停跟随，在本页即可恢复
  $("btnDebugArm").addEventListener("click", armFollow);
  $("btnDebugPause").addEventListener("click", () =>
    post("pause").then(r => onResult(r)));
  // 快照
  for (const btn of document.querySelectorAll("[data-snap]")) {
    btn.addEventListener("click", () => {
      const kind = btn.dataset.snap === "save-auto" ? "auto" : "manual";
      post("save_snapshot", { kind }).then(r => onResult(r));
    });
  }
  $("btnSnapRestore").addEventListener("click", () => {
    if (!state.snapSel) { toast("请先在列表中选中一条快照", true); return; }
    if (!state.controller.connected) { toast("请先连接总线", true); return; }
    post("restore_snapshot", state.snapSel).then(r => onResult(r));
  });
  $("btnSnapDelete").addEventListener("click", () => {
    if (!state.snapSel) { toast("请先在列表中选中一条快照", true); return; }
    post("delete_snapshot", state.snapSel).then(r => onResult(r));
  });
  // 手势页
  for (const select of document.querySelectorAll("[data-gesture]"))
    select.addEventListener("change", markDirty);
  $("btnGestureApply").addEventListener("click", applyMapping);
  $("presetName").addEventListener("change", renderPreset);
  $("btnPresetRun").addEventListener("click", runPreset);
  $("btnPresetStop").addEventListener("click", () => post("pause").then(r => onResult(r)));
  $("btnPresetNew").addEventListener("click", () => startPresetEdit(null));
  $("btnPresetEdit").addEventListener("click", () => startPresetEdit($("presetName").value));
  $("btnPresetCancel").addEventListener("click", () => {
    state.presetDraft = null;
    refreshPresetList(state.presetOriginal);
    updatePresetControls();
  });
  $("btnPresetSave").addEventListener("click", savePreset);
  $("btnPresetAddStep").addEventListener("click", () => {
    state.presetDraft = readPresetSteps();
    if (state.presetDraft.length >= 100) { toast("每个动作最多 100 步", true); return; }
    state.presetDraft.push({names: [], deltas: {}, wait: 0});
    renderPresetEditor();
  });
  $("btnPresetDelete").addEventListener("click", deletePreset);
  $("btnPresetConfirm").addEventListener("click", confirmPresetAction);
  $("btnPresetConfirmCancel").addEventListener("click", () => { state.presetConfirm = null; updatePresetControls(); });
  $("btnImportPreset").addEventListener("click", async () => {
    const result = await post("import_preset", { name: $("presetName").value });
    if (!result.ok) { toast(result.error, true); return; }
    for (const [name, value] of Object.entries(result.deltas)) {
      const input = document.querySelector(`#mapTable [data-ch="${name}"][data-f="closed_delta"]`);
      if (input) input.value = String(value);
    }
    markDirty();
    selectPage("mapping");
    renderCurve();
    $("footer").textContent = "旧预设末姿态已填入，尚未保存或启用；请实测核对当前锚点。";
  });
  // 全局键
  window.addEventListener("keydown", (e) => {
    if (e.key === "Escape") { state.presetConfirm = null; updatePresetControls(); post("pause"); }
    if (e.key === "F12") { e.preventDefault(); post("emergency_stop"); }
  });
  // 页面重新可见时立即刷新状态与画面，不等下一个轮询/拉帧周期
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) return;
    pollNow();
    if (state.running) { clearTimeout(frameTimer); frameLoop(); }
  });
}

function val(setting) { return document.querySelector(`[data-setting="${setting}"]`).value; }
function chanVal(channel, field) {
  return document.querySelector(`#mapTable [data-ch="${channel}"][data-f="${field}"]`).value;
}

async function capture(key, onlyChannel = null) {
  if (captureBusy) return;
  const generation = formGeneration;
  const root = onlyChannel === "thumb_root";
  const other = key === "human_open" ? "human_closed" : "human_open";
  let peer;
  if (root) peer = rootTeaching?.[other];
  else if (thumbPoses[onlyChannel] && chanVal(onlyChannel, other) !== "")
    peer = Number(chanVal(onlyChannel, other));
  captureBusy = true;
  let result;
  try {
    result = await post("capture", { key, channel: onlyChannel, peer });
  } finally {
    captureBusy = false;
  }
  if (generation !== formGeneration) return;
  if (!result.ok) { toast(result.error, true); return; }
  for (const [name, value] of Object.entries(result.values)) {
    if (onlyChannel && name !== onlyChannel) continue;
    const input = document.querySelector(`#mapTable [data-ch="${name}"][data-f="${key}"]`);
    if (root) {
      rootTeaching = { ...rootTeaching, [key]: value };
      for (const scalar of document.querySelectorAll('#mapTable [data-ch="thumb_root"][readonly]')) scalar.value = "";
    } else if (input) input.value = value.toFixed(5);
  }
  markDirty();
  $("footer").textContent = "人手端点已采集，需应用并保存。实机舵机端点仍需单独核对。";
  toast(root ? "已记录拇指根部相对掌面的方向" : "已采集最近约1秒的中位数指标");
}

async function runDebug() {
  onResult(await post("debug_move", {
    channel: state.debugChannel, mode: state.debugMode,
    value: $("debugEntry").value, speed: $("debugSpeed").value,
  }));
}

async function armFollow() {
  if (draftDirty) { toast("映射页有未保存修改，请先应用或重新加载", true); return; }
  const c = state.controller;
  if (!c.connected || c.faulted) { toast("请先连接软体手并处理故障", true); return; }
  const lines = state.meta.channels.filter(ch => c.active_endpoints[ch.name]).map(ch => {
    const endpoints = ch.name === "thumb_root" && state.config.channels.thumb_root.palm_directions
      ? "让开 / 靠向食指" : "张开/弯曲";
    return `${ch.label}：基准 ${c.bases[ch.name]}，${endpoints}偏移 ${c.active_endpoints[ch.name].join(" / ")} 步`;
  });
  if (!lines.length) { toast("尚未启用任何通道", true); return; }
  if (!confirm("请核对已应用的通道、基准和端点：\n" + lines.join("\n") +
      "\n\n已核实绳路与运动空间，启用跟随？")) return;
  onResult(await post("arm", {review: {...currentReview(c), motion_epoch: c.motion_epoch, confirmed: true}}),
    "已提交启用请求，请查看跟随状态");
}

function baseDebugStatus() {
  const base = state.debugMode === "offset"
    ? "相对当前基准：0 对应本路基准位置，正负为偏移。"
    : "绝对步数：直接驱动到该绝对位置（±20000 内）。";
  return state.debugLive ? base + "实时发送已开启：拖动滑块即时下发目标。" : base;
}

function scheduleLiveSend() {
  if (!state.debugLive || !liveSend.pending || liveSend.busy) return;
  const delay = Math.max(0, liveSend.lastAt + LIVE_INTERVAL_MS - Date.now());
  clearTimeout(liveSend.timer);
  liveSend.timer = setTimeout(liveDebugMove, delay);
}

async function liveDebugMove() {
  liveSend.timer = null;
  if (!state.debugLive || !liveSend.pending || liveSend.busy) return;
  liveSend.busy = true;
  liveSend.lastAt = Date.now();
  const target = liveSend.pending;
  liveSend.pending = null;
  const result = await post("debug_move", target);
  liveSend.busy = false;
  if (!result.ok) {
    // 拖动期间避免错误弹窗刷屏：同一错误只提示一次
    if (result.error && result.error !== liveSend.lastError) {
      liveSend.lastError = result.error;
      toast(result.error, true);
    }
  } else {
    liveSend.lastError = "";
  }
  scheduleLiveSend();
}

function syncSliderFill() {
  const slider = $("debugSlider");
  const value = Number($("debugEntry").value) || 0;
  if (document.activeElement !== $("debugEntry")) slider.value = Math.max(-20000, Math.min(20000, value));
  const fill = (slider.value - slider.min) / (slider.max - slider.min) * 100;
  slider.style.setProperty("--fill", fill + "%");
}

function renderPreset() {
  const steps = state.presets[$("presetName").value] || [];
  const rows = steps.map((step, index) => {
    const li = document.createElement("li");
    li.textContent = describePresetStep(step, index);
    return li;
  });
  if (!rows.length) {
    const li = document.createElement("li");
    li.textContent = "暂无动作，点击“新增”编排第一组动作。";
    rows.push(li);
  }
  $("presetPreview").replaceChildren(...rows);
  updatePresetControls();
}

function describePresetStep(step, index) {
  const moves = step.names.map(name => {
    const label = state.meta.channels.find(c => c.name === name)?.label || name;
    const value = step.deltas[name];
    return `${label}到相对基准 ${value === null || value === undefined ? "未填写" : (value >= 0 ? "+" : "") + value + " 步"}`;
  });
  return `第 ${index + 1} 步：${moves.length ? moves.join("，") : "尚未选择手指"}；发送后停留 ${step.wait ?? "未填写"} 秒。`;
}

function refreshPresetList(preferred = $("presetName").value) {
  $("presetName").replaceChildren(...Object.keys(state.presets).map(n => new Option(n, n)));
  if (Object.hasOwn(state.presets, preferred)) $("presetName").value = preferred;
  renderPreset();
}

function syncPresets(data) {
  state.presetsError = data.presets_error || "";
  if (data.presets_revision !== state.presetRevision) {
    if (state.presetConfirm) { state.presetConfirm = null; toast("动作列表已变化，请重新核对后操作", true); }
    state.presets = data.presets || {};
    state.presetRevision = data.presets_revision;
    if (state.presetDraft === null) refreshPresetList();
  }
}

function updatePresetControls() {
  const editing = state.presetDraft !== null, c = state.controller;
  const running = !!c.sequence?.running, selected = Object.hasOwn(state.presets, $("presetName").value);
  const blocked = state.presetBusy || !!state.presetsError || !!state.presetConfirm;
  $("presetName").disabled = editing || running || blocked;
  $("presetSpeed").disabled = editing || running || blocked;
  $("btnPresetRun").disabled = blocked || editing || running || !selected || !c.connected || c.faulted;
  $("btnPresetEdit").disabled = blocked || editing || running || !selected;
  $("btnPresetDelete").disabled = blocked || editing || running || !selected;
  $("btnPresetNew").disabled = blocked || editing || running;
  $("btnPresetStop").disabled = !running;
  $("btnImportPreset").disabled = editing || running || !selected;
  $("presetEditor").hidden = !editing;
  $("presetPreview").hidden = editing;
  $("presetImportRow").hidden = editing;
  $("presetConfirm").hidden = !state.presetConfirm;
  $("btnPresetConfirm").disabled = state.presetBusy;
  $("btnPresetConfirmCancel").disabled = state.presetBusy;
  $("btnPresetSave").disabled = blocked || (editing && state.presetEditRevision !== state.presetRevision);
  $("btnPresetCancel").disabled = state.presetBusy;
  $("btnPresetAddStep").disabled = state.presetBusy;
  $("presetEditName").disabled = state.presetBusy;
  const cards = [...$("presetSteps").children];
  cards.forEach((card, index) => {
    for (const row of card.querySelectorAll(".preset-move")) {
      const check = row.querySelector('input[type="checkbox"]');
      check.disabled = state.presetBusy;
      row.querySelector('input[type="number"]').disabled = state.presetBusy || !check.checked;
    }
    card.querySelector('[data-role="wait"]').disabled = state.presetBusy;
    const buttons = card.querySelectorAll(".preset-step-head .btn");
    buttons[0].disabled = state.presetBusy || index === 0;
    buttons[1].disabled = state.presetBusy || index === cards.length - 1;
    buttons[2].disabled = state.presetBusy;
  });
  $("presetStatus").textContent = state.presetsError ||
    (running ? `${c.sequence.name} · ${c.sequence.status}` : c.sequence?.status || "保存和编辑不会运动；运行前请核对当前基准与全部步骤。");
  if (editing && state.presetEditRevision !== state.presetRevision)
    $("presetEditStatus").textContent = "动作列表已被其他页面修改，当前草稿保留；请取消后重新打开动作，避免覆盖新版本。";
}

async function startPresetEdit(original) {
  const result = await post("pause");
  if (!onResult(result)) return;
  state.presetOriginal = original;
  state.presetEditRevision = state.presetRevision;
  state.presetDraft = original === null ? [{names: [], deltas: {}, wait: 0}] :
    JSON.parse(JSON.stringify(state.presets[original]));
  $("presetEditName").value = original || "";
  $("presetEditorTitle").textContent = original === null ? "新增动作" : "修改动作";
  $("btnPresetSave").textContent = original === null ? "保存新动作" : "确认修改";
  $("presetEditStatus").textContent = "修改只在确认保存后生效；取消可放弃本次草稿。";
  renderPresetEditor();
  updatePresetControls();
}

function readPresetSteps() {
  return [...$("presetSteps").children].map(card => {
    const names = [], deltas = {};
    for (const row of card.querySelectorAll(".preset-move")) {
      if (!row.querySelector('input[type="checkbox"]').checked) continue;
      const raw = row.querySelector('input[type="number"]').value;
      names.push(row.dataset.channel);
      deltas[row.dataset.channel] = raw === "" ? null : Number(raw);
    }
    const wait = card.querySelector('[data-role="wait"]').value;
    return {names, deltas, wait: wait === "" ? null : Number(wait)};
  });
}

function renderPresetEditor() {
  $("presetSteps").replaceChildren();
  state.presetDraft.forEach((step, index) => {
    const card = document.createElement("div");
    card.className = "preset-step";
    const head = document.createElement("div");
    head.className = "preset-step-head";
    const title = document.createElement("h3");
    title.textContent = `第 ${index + 1} 步`;
    head.appendChild(title);
    const actions = document.createElement("div"); actions.className = "cluster";
    for (const [label, offset] of [["上移", -1], ["下移", 1], ["移除这步", 0]]) {
      const button = document.createElement("button"); button.className = "btn"; button.textContent = label;
      button.disabled = !!offset && (index + offset < 0 || index + offset >= state.presetDraft.length);
      button.addEventListener("click", () => {
        state.presetDraft = readPresetSteps();
        if (offset) [state.presetDraft[index], state.presetDraft[index + offset]] = [state.presetDraft[index + offset], state.presetDraft[index]];
        else state.presetDraft.splice(index, 1);
        renderPresetEditor();
      });
      actions.appendChild(button);
    }
    head.appendChild(actions); card.appendChild(head);
    const moves = document.createElement("div"); moves.className = "preset-moves";
    for (const ch of state.meta.channels) {
      const row = document.createElement("div"); row.className = "preset-move"; row.dataset.channel = ch.name;
      const label = document.createElement("label");
      const check = document.createElement("input"); check.type = "checkbox"; check.checked = step.names.includes(ch.name);
      label.append(check, document.createTextNode(ch.label));
      const input = document.createElement("input"); input.className = "input"; input.type = "number";
      input.step = "1"; input.min = -ch.limit; input.max = ch.limit;
      input.value = step.deltas[ch.name] ?? ""; input.disabled = !check.checked;
      input.placeholder = "目标步数";
      input.setAttribute("aria-label", `第 ${index + 1} 步${ch.label}目标步数`);
      check.addEventListener("change", () => { input.disabled = !check.checked; });
      row.append(label, input, document.createTextNode("步")); moves.appendChild(row);
    }
    card.appendChild(moves);
    const dwell = document.createElement("label"); dwell.className = "preset-dwell";
    dwell.appendChild(document.createTextNode("发送后停留"));
    const wait = document.createElement("input"); wait.className = "input narrow"; wait.type = "number";
    wait.min = "0"; wait.max = "3600"; wait.step = "0.1"; wait.dataset.role = "wait"; wait.value = step.wait ?? "";
    wait.setAttribute("aria-label", `第 ${index + 1} 步停留秒数`);
    dwell.append(wait, document.createTextNode("秒")); card.appendChild(dwell);
    const summary = document.createElement("p"); summary.className = "preset-step-summary";
    summary.textContent = describePresetStep(step, index); card.appendChild(summary);
    card.addEventListener("input", () => {
      state.presetDraft = readPresetSteps();
      summary.textContent = describePresetStep(state.presetDraft[index], index);
    });
    $("presetSteps").appendChild(card);
  });
}

async function savePreset() {
  state.presetBusy = true; updatePresetControls();
  const result = await post("save_preset", {name: $("presetEditName").value,
    original: state.presetOriginal, revision: state.presetEditRevision, steps: readPresetSteps()});
  state.presetBusy = false;
  if (result.ok) {
    state.presets = result.presets; state.presetRevision = result.revision; state.presetDraft = null;
    refreshPresetList(result.name); toast("动作已保存，没有自动运行"); pollNow();
  } else $("presetEditStatus").textContent = result.error || "保存失败，草稿已保留，可重试";
  updatePresetControls();
}

async function deletePreset() {
  const name = $("presetName").value, revision = state.presetRevision;
  state.presetConfirm = {action: "delete_preset", args: {name, revision, confirmed: true}};
  $("presetConfirmTitle").textContent = `删除动作“${name}”？`;
  $("presetConfirmText").textContent = "确认后从动作列表中删除，改前配置会保留备份。此操作不会运行机械手。";
  $("btnPresetConfirm").textContent = "确认删除";
  updatePresetControls();
}

async function runPreset() {
  const name = $("presetName").value, c = state.controller, revision = state.presetRevision;
  const connection = {connection_id: c.connection_id, bases: {...c.bases}};
  const speed = $("presetSpeed").value;
  state.presetConfirm = {action: "run_preset", args: {name, revision, speed, confirmed: true, ...connection}};
  $("presetConfirmTitle").textContent = `${"将驱动真实软体手"}：${name}`;
  $("presetConfirmText").textContent = `速度 ${speed}；共 ${(state.presets[name] || []).length} 步。请核对上方全部步骤、当前基准和绳路。\n停止 / Esc 可取消后续步骤，已发送的指令无法撤回。`;
  $("btnPresetConfirm").textContent = "确认运行";
  updatePresetControls();
}

async function confirmPresetAction() {
  const pending = state.presetConfirm;
  if (!pending) return;
  state.presetBusy = true; updatePresetControls();
  const result = await post(pending.action, pending.args);
  state.presetBusy = false; state.presetConfirm = null;
  if (result.ok && pending.action === "delete_preset") {
    state.presets = result.presets; state.presetRevision = result.revision; refreshPresetList();
  }
  onResult(result, pending.action === "delete_preset" ? "动作已删除，改前配置已备份" : "动作已提交，请观察运行状态");
  updatePresetControls();
}

/* ---------- 启动 ---------- */

async function boot() {
  // 先取一次状态拿元数据
  let data;
  try {
    const res = await fetch("/api/state?seq=0");
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    data = await res.json();
  } catch {
    $("footer").textContent = "正在连接本地服务，稍后自动重试…";
    setTimeout(boot, 1000);
    return;
  }
  state.meta = data.meta;
  state.presets = data.presets;
  state.presetRevision = data.presets_revision;
  buildStatic();
  bindActions();
  fillForm(data.config);
  state.curve = data.curve_points;
  $("source").value = data.source;
  $("busKind").value = data.bus_kind;
  if (data.port) $("port").value = data.port;
  sourceHelp();
  applyTheme(data.theme);
  document.title = `手势 · 软体手映射控制台 v${data.version}`;
  refreshPresetList();
  $("presetSpeed").value = data.config.speed;
  renderCurve();
  renderState(data);
  syncSliderFill();
  selectPage("work");
  poll();
}

boot();
