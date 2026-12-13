const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => Array.from(el.querySelectorAll(s));

// Comfy 口袋 · 手机端
// 结构：提示词 / 生成结果 / 历史 三页 + 模型、高级参数、LoRA、连接、放大、诊断、参数详情 七个弹层

// 不预置任何网关地址：由使用者在连接面板填自己的电脑 IP / Tailscale 地址。
const APK_DEFAULT_GATEWAY = "";
const DEFAULT_REMOTE_GATEWAY = "";
const APP_VERSION = "2.2.0";
const pageOrigin = /^https?:$/.test(location.protocol) ? location.origin : "";
const trimUrl = (u) => String(u || "").trim().replace(/\/$/, "");

const state = {
  gateway: trimUrl(localStorage.getItem("gateway") || pageOrigin || APK_DEFAULT_GATEWAY),
  gatewayLan: trimUrl(localStorage.getItem("gwLan") || pageOrigin || APK_DEFAULT_GATEWAY),
  gatewayRemote: trimUrl(localStorage.getItem("gwRemote") || DEFAULT_REMOTE_GATEWAY),
  autoGw: localStorage.getItem("gwAuto") !== "0",
  key: localStorage.getItem("key") || "",
  link: null,
  linkAt: 0,
  relay: null,

  models: [],
  checkpoints: [],
  diffusion_models: [],
  vae: [],
  text_encoders: [],
  allLoras: [],
  upscalers: [],
  upscaleMethods: [],
  samplers: [],
  schedulers: [],
  archs: {},
  archSpec: null,
  modelKind: "checkpoint",

  model: localStorage.getItem("model") || "",
  arch: localStorage.getItem("arch") || "",
  vae: localStorage.getItem("vae") || "",
  te: localStorage.getItem("te") || "",
  mode: "txt2img",

  width: 1024,
  height: 1024,
  steps: 8,
  cfg: 7,
  seed: 0,
  sampler: "",
  scheduler: "",
  batch: 1,
  denoise: 0.6,
  initImage: "",

  loras: [],
  triggers: {},
  triggerAuto: true,
  sets: [],
  activeSetId: "",

  busy: false,
  promptId: "",
  canceled: false,
  lastBlob: null,
  lastName: "comfy.png",
  lastImage: null,
  history: [],
  serverHistory: null,
  paramsItem: null,
  viewerItem: null,

  diagData: null,
  upTarget: null,
  upMode: "ultimate",
  upScale: 2,
  scrollY: 0,
};

try {
  state.history = JSON.parse(localStorage.getItem("history") || "[]");
  if (!Array.isArray(state.history)) state.history = [];
} catch (e) { state.history = []; }

try {
  state.triggers = JSON.parse(localStorage.getItem("loraTriggers") || "{}") || {};
} catch (e) { state.triggers = {}; }

try {
  state.sets = JSON.parse(localStorage.getItem("loraSets") || "[]") || [];
} catch (e) { state.sets = []; }

try {
  const cur = JSON.parse(localStorage.getItem("loras") || "[]");
  if (Array.isArray(cur)) state.loras = cur;
} catch (e) { /* ignore */ }

state.triggerAuto = localStorage.getItem("triggerAuto") !== "0";
state.activeSetId = localStorage.getItem("loraSetId") || "";

/* ---------------- 基础工具 ---------------- */

function esc(s) {
  return String(s == null ? "" : s)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}

let toastTimer = 0;
function toast(msg) {
  const box = $("#toast");
  if (!box) return;
  box.textContent = msg;
  box.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => box.classList.remove("show"), 2600);
}

function pad2(n) { return String(n).padStart(2, "0"); }

function fmtTs(ts) {
  const d = new Date(Number(ts) || Date.now());
  return `${pad2(d.getMonth() + 1)}/${pad2(d.getDate())} ${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
}

function nativeBridge() {
  return window.Native && window.Native.cachePut ? window.Native : null;
}

function netInfo() {
  if (window.Native && window.Native.netInfo) {
    try {
      const info = JSON.parse(window.Native.netInfo() || "{}");
      return {
        wifi: info.wifi !== false,
        metered: !!info.metered,
        online: info.online !== false && navigator.onLine !== false,
      };
    } catch (e) { /* ignore */ }
  }
  return { wifi: true, metered: false, online: navigator.onLine !== false };
}

function blobToBase64(blob) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result).split(",", 2)[1] || "");
    reader.onerror = reject;
    reader.readAsDataURL(blob);
  });
}

/* ---------------- 网关 ---------------- */

function gatewayKind(base) {
  if (!base) return "";
  try {
    const host = new URL(base).hostname;
    if (host.startsWith("100.") || host.endsWith(".ts.net")) return "远程";
    if (/^(10\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.)/.test(host)) return "局域网";
    return host;
  } catch (e) {
    return "";
  }
}

function localizeUrl(url) {
  if (!url || url === "undefined" || url === "null") return "";
  try {
    const u = new URL(url);
    const g = new URL(state.gateway);
    u.protocol = g.protocol;
    u.host = g.host;
    return u.toString();
  } catch (e) {
    return "";
  }
}

async function probeGateway(base, timeout = 2500) {
  if (!base) return null;
  const t0 = performance.now();
  try {
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), timeout);
    const res = await fetch(base + "/health", {
      headers: state.key ? { "X-API-Key": state.key } : {},
      signal: ctrl.signal,
      cache: "no-store",
    });
    clearTimeout(timer);
    if (!res.ok) return null;
    const info = await res.json();
    return { base, ms: Math.round(performance.now() - t0), info };
  } catch (e) {
    return null;
  }
}

async function pickGateway(force) {
  const list = [...new Set([state.gatewayLan, state.gatewayRemote].filter(Boolean))];
  if (!list.length) return state.gateway;
  const alive = (await Promise.all(list.map((b) => probeGateway(b)))).filter(Boolean);
  alive.sort((a, b) => a.ms - b.ms);
  if (alive.length) {
    const best = alive[0];
    if (best.base !== state.gateway || force) {
      state.gateway = best.base;
      localStorage.setItem("gateway", best.base);
    }
    if (best.info) state.relay = best.info;
  }
  return state.gateway;
}

async function api(path, opts = {}) {
  const headers = Object.assign({}, opts.headers || {});
  if (opts.body) headers["Content-Type"] = "application/json";
  if (state.key) headers["X-API-Key"] = state.key;
  let res;
  try {
    res = await fetch(state.gateway + path, Object.assign({}, opts, { headers }));
  } catch (e) {
    const err = new Error("网关没响应");
    err.status = 0;
    throw err;
  }
  const text = await res.text();
  let data = {};
  try {
    data = text ? JSON.parse(text) : {};
  } catch (e) {
    data = { error: text.slice(0, 160) };
  }
  if (!res.ok) {
    const err = new Error(data.error || "HTTP " + res.status);
    err.status = res.status;
    throw err;
  }
  return data;
}

/* ---------------- 页签 ---------------- */

function showTab(name) {
  const map = { gen: "#pageGen", res: "#pageRes", hist: "#pageHist" };
  Object.keys(map).forEach((k) => {
    const el = $(map[k]);
    if (el) el.classList.toggle("hidden", k !== name);
  });
  $$("#tabs .tab").forEach((t) => t.classList.toggle("active", t.dataset.tab === name));
  if (name === "hist") loadServerHistory();
  window.scrollTo(0, 0);
}

/* ---------------- 尺寸 ---------------- */

function sizeLimits() {
  const spec = state.archSpec || {};
  return { step: Number(spec.size_step) || 8, max: Number(spec.size_max) || 16384 };
}

function snapSize(value, step) {
  const n = Math.round(Number(value) || 0);
  return Math.max(step, Math.round(Math.max(64, n) / step) * step);
}

function sizeRatio(w, h) {
  const known = [[1, 1], [3, 4], [4, 3], [2, 3], [3, 2], [16, 9], [9, 16], [9, 21], [21, 9]];
  const target = w / h;
  for (const [a, b] of known) {
    if (Math.abs(target - a / b) / (a / b) < 0.03) return `${a}:${b}`;
  }
  const gcd = (x, y) => (y ? gcd(y, x % y) : x);
  const d = gcd(w, h) || 1;
  return `${Math.round(w / d)}:${Math.round(h / d)}`;
}

function applySize(w, h) {
  const { step } = sizeLimits();
  state.width = snapSize(w, step);
  state.height = snapSize(h, step);
  localStorage.setItem("size:" + state.arch, JSON.stringify([state.width, state.height]));
  renderSize();
}

function renderSize() {
  const { step, max } = sizeLimits();
  const w = state.width, h = state.height;
  const mp = (w * h) / 1e6;

  const sizeLabel = $("#advSize");
  if (sizeLabel) sizeLabel.textContent = `${w}×${h}`;

  [["#widthInput", w], ["#heightInput", h]].forEach(([sel, v]) => {
    const el = $(sel);
    if (el && document.activeElement !== el) el.value = v;
  });

  const wr = $("#widthRange"), hr = $("#heightRange");
  if (wr) {
    wr.max = String(Math.min(max, 4096));
    wr.value = String(Math.min(w, Number(wr.max)));
    $("#widthVal").textContent = String(w);
  }
  if (hr) {
    hr.max = String(Math.min(max, 4096));
    hr.value = String(Math.min(h, Number(hr.max)));
    $("#heightVal").textContent = String(h);
  }

  let hint = `${sizeRatio(w, h)} · ${mp.toFixed(2)} MP · 对齐 ${step}`;
  if (mp > 4) hint += " · 较大，显存不够会失败";
  const hintEl = $("#sizeHint");
  if (hintEl) hintEl.textContent = hint;

  const box = $("#sizeChips");
  if (box) {
    const sizes = (state.archSpec && state.archSpec.sizes) || [];
    box.innerHTML = sizes.map(([cw, ch]) =>
      `<button class="chip ${cw === w && ch === h ? "active" : ""}" data-w="${cw}" data-h="${ch}">${cw}×${ch}</button>`
    ).join("");
  }
}

/* ---------------- 模型 ---------------- */

function archLabel(key) {
  return (state.archs[key] || {}).label || key || "—";
}

function kindLabel(spec) {
  if (!spec) return "—";
  return spec.kind === "checkpoint" ? "Checkpoint" : "Diffusion model";
}

function modelTitle(m) {
  return String(m || "").replace(/\.(safetensors|ckpt|pt|pth)$/i, "");
}

function renderModelHead() {
  const name = $("#modelName");
  const kind = $("#modelKind");
  if (name) name.textContent = state.model ? modelTitle(state.model) : "选择模型";
  if (kind) {
    const spec = state.archSpec || {};
    kind.textContent = state.model
      ? `${kindLabel(spec).toUpperCase()} · ${archLabel(state.arch)}`
      : "点右上角图标选模型";
  }
}

function renderModelList() {
  const box = $("#modelList");
  if (!box) return;
  const kind = state.modelKind || "checkpoint";
  const list = (state.models || []).filter((m) => m.kind === kind);
  if (!list.length) {
    box.innerHTML = `<p class="empty">ComfyUI 里没有${
      kind === "checkpoint" ? " Checkpoint" : " Diffusion 模型"}</p>`;
    return;
  }
  box.innerHTML = list.map((m) => {
    const on = m.name === state.model;
    return `<div class="model-item ${on ? "on" : ""}" data-name="${esc(m.name)}">
      <span class="name">${esc(m.name)}</span>
      <span class="tag">${esc(archLabel(m.arch))}</span>
    </div>`;
  }).join("");
}

function applyArch(keepSize) {
  const spec = (state.archs || {})[state.arch];
  state.archSpec = spec || null;
  if (!spec) return;

  if (!keepSize) {
    let pick = spec.default_size || (spec.sizes || [])[0] || [1024, 1024];
    try {
      const saved = JSON.parse(localStorage.getItem("size:" + state.arch) || "null");
      if (Array.isArray(saved)) pick = saved;
    } catch (e) { /* ignore */ }
    state.width = pick[0];
    state.height = pick[1];
  }

  const { step } = sizeLimits();
  state.width = snapSize(state.width, step);
  state.height = snapSize(state.height, step);

  if (!keepSize) {
    state.steps = Number(spec.steps) || 20;
    state.cfg = Number(spec.cfg) || 7;
    state.sampler = spec.sampler || "";
    state.scheduler = spec.scheduler || "";
  }

  const dit = spec.kind === "dit";
  $("#vaeField").classList.toggle("hidden", !dit);
  $("#teField").classList.toggle("hidden", !dit);

  if (dit) {
    if (!state.vae || !state.vae.includes(".")) state.vae = spec.vae || "";
    if (!state.te || !state.te.includes(".")) state.te = spec.text_encoder || "";
  } else {
    state.vae = "";
    state.te = "";
  }
  const vaeSel = $("#vae");
  if (vaeSel) vaeSel.value = state.vae;
  const teSel = $("#te");
  if (teSel) teSel.value = state.te;

  const neg = $("#negative");
  if (neg && !neg.value.trim() && spec.negative) neg.value = spec.negative;

  renderModelHead();
  renderSize();
  renderSliderLimits();
  renderChips();
  updateCounts();
}

function renderSliderLimits() {
  const spec = state.archSpec || {};
  const steps = $("#steps");
  if (steps) { steps.max = "80"; steps.value = String(state.steps); }
  const cfg = $("#cfg");
  if (cfg) { cfg.max = String(Math.max(15, Number(spec.cfg_max) || 15)); cfg.value = String(state.cfg); }
  $("#stepsVal").textContent = String(state.steps);
  $("#cfgVal").textContent = Number(state.cfg).toFixed(1).replace(/\.0$/, "");
  $("#batchVal").textContent = String(state.batch);
  $("#denoiseVal").textContent = Number(state.denoise).toFixed(2);
}

function renderChips() {
  const sBox = $("#samplerChips");
  if (sBox) {
    sBox.innerHTML = (state.samplers || []).map((s) =>
      `<button class="chip ${s === state.sampler ? "active" : ""}" data-sampler="${esc(s)}">${esc(s)}</button>`
    ).join("");
  }
  const cBox = $("#schedulerChips");
  if (cBox) {
    cBox.innerHTML = (state.schedulers || []).map((s) =>
      `<button class="chip ${s === state.scheduler ? "active" : ""}" data-scheduler="${esc(s)}">${esc(s)}</button>`
    ).join("");
  }
}

/* ---------------- 提示词 / LoRA ---------------- */

function updateCounts() {
  const p = $("#prompt").value || "";
  const n = $("#negative").value || "";
  $("#promptCount").textContent = String(p.length);
  $("#negCount").textContent = `${n.length}/∞`;
}

function loraLabel(name) {
  return String(name || "").replace(/\.(safetensors|pt)$/i, "");
}

function renderLoraSummary() {
  const v = $("#loraSummary");
  const box = $("#advLoras");
  if (!state.loras.length) {
    const auto = state.archSpec && state.archSpec.auto_lora;
    if (v) v.textContent = auto ? `默认自动挂载 ${loraLabel(auto)}` : "未选择";
    if (box) box.innerHTML = `<p class="empty">未使用 LoRA</p>`;
    return;
  }
  if (v) {
    v.textContent = state.loras.length === 1
      ? loraLabel(state.loras[0].name)
      : `${loraLabel(state.loras[0].name)} 等 ${state.loras.length} 个`;
  }
  if (box) {
    box.innerHTML = state.loras.map((l) => `
      <div class="adv-lora">
        <span class="n">${esc(loraLabel(l.name))}</span>
        <span class="w">${Number(l.sm).toFixed(2)}</span>
      </div>`).join("");
  }
  localStorage.setItem("loras", JSON.stringify(state.loras));
}

function saveTriggers() {
  localStorage.setItem("loraTriggers", JSON.stringify(state.triggers));
}

function composePrompt() {
  const base = ($("#prompt").value || "").trim();
  if (!state.triggerAuto || !state.loras.length) return { prompt: base, extra: "" };
  const seen = [];
  state.loras.forEach((l) => {
    const raw = (state.triggers[l.name] || "").trim();
    if (!raw) return;
    raw.split(/[,，;；、\n]+/).map((x) => x.trim()).filter(Boolean).forEach((w) => {
      if (!seen.includes(w) && !base.toLowerCase().includes(w.toLowerCase())) seen.push(w);
    });
  });
  if (!seen.length) return { prompt: base, extra: "" };
  return { prompt: base ? base + ", " + seen.join(", ") : seen.join(", "), extra: seen.join(", ") };
}

/* ---------------- 载入模型清单 ---------------- */

function fillSelect(sel, items) {
  const el = $(sel);
  if (!el) return;
  el.innerHTML = items.map((n) => `<option value="${esc(n)}">${esc(n)}</option>`).join("");
}

function setConn(text, ok) {
  const box = $("#connStatus");
  if (box) {
    box.classList.toggle("ok", ok === true);
    box.classList.toggle("bad", ok === false);
    const t = $("#connText");
    if (t) t.textContent = text;
  }
  const note = $("#genNote");
  if (note && !state.busy) note.textContent = ok === false ? text : "";
}

async function loadMeta() {
  const reg = await api("/api/models");
  state.models = reg.models || [];
  state.checkpoints = reg.checkpoints || [];
  state.diffusion_models = reg.diffusion_models || [];
  state.vae = reg.vae || [];
  state.text_encoders = reg.text_encoders || [];
  state.allLoras = reg.loras || [];
  state.upscalers = reg.upscalers || [];
  state.upscaleMethods = reg.upscale_methods || [];
  state.samplers = reg.samplers || [];
  state.schedulers = reg.schedulers || [];
  state.archs = reg.archs || {};

  fillSelect("#vae", reg.vae || []);
  fillSelect("#te", reg.text_encoders || []);
  fillSelect("#model", (reg.models || []).map((m) => m.name));
  fillUpModelSelect();

  if (!state.model || !state.models.some((m) => m.name === state.model)) {
    const first = state.models[0];
    if (first) {
      state.model = first.name;
      state.arch = first.arch;
      localStorage.setItem("model", state.model);
      localStorage.setItem("arch", state.arch);
    }
  }
  if (state.model && !state.arch) {
    const hit = state.models.find((m) => m.name === state.model);
    if (hit) state.arch = hit.arch;
  }

  applyArch(false);
  renderModelList();
  renderLoraList($("#loraSearch") ? $("#loraSearch").value : "");
  renderLoraSummary();
}

/* ---------------- 模型切换 ---------------- */

function selectModel(name) {
  const hit = state.models.find((m) => m.name === name);
  if (!hit) return;
  state.model = name;
  state.arch = hit.arch;
  localStorage.setItem("model", name);
  localStorage.setItem("arch", hit.arch);
  applyArch(false);
  renderModelList();
  closeSheets();
  toast("已切换到 " + modelTitle(name));
}

function openModelSheet() {
  const cur = state.models.find((m) => m.name === state.model);
  state.modelKind = cur ? cur.kind : "checkpoint";
  $$("#modelSeg .seg-item").forEach((b) => b.classList.toggle("on", b.dataset.kind === state.modelKind));
  renderModelList();
  openSheet("#modelSheet");
}

/* ---------------- LoRA 抽屉 ---------------- */

function renderLoraList(keyword) {
  const box = $("#loraList");
  if (!box) return;
  const kw = String(keyword || "").toLowerCase();
  const items = (state.allLoras || []).filter((n) => !kw || n.toLowerCase().includes(kw));
  if (!items.length) {
    box.innerHTML = `<p class="empty">没有匹配的 LoRA</p>`;
    return;
  }
  box.innerHTML = items.map((name) => {
    const picked = state.loras.find((l) => l.name === name);
    return `<div class="lora-item ${picked ? "active" : ""}" data-name="${esc(name)}">
      <div class="lora-top">
        <span class="lora-name">${esc(loraLabel(name))}</span>
        <span class="check">✓</span>
      </div>
      ${picked ? `<div class="lora-strength">
        <input type="range" min="0" max="1.5" step="0.05" value="${picked.sm}" data-strength="${esc(name)}">
        <span>${Number(picked.sm).toFixed(2)}</span>
      </div>
      <div class="lora-trigger">
        <input type="text" data-trigger="${esc(name)}" value="${esc(state.triggers[name] || "")}"
               placeholder="触发词，例如 rella style">
      </div>` : ""}
    </div>`;
  }).join("");
}

function toggleLora(name) {
  const i = state.loras.findIndex((l) => l.name === name);
  if (i >= 0) state.loras.splice(i, 1);
  else state.loras.push({ name, sm: 0.8, sc: 0.8 });
  renderLoraList($("#loraSearch").value);
  renderLoraSummary();
}

function renderSets() {
  const sel = $("#setSelect");
  if (!sel) return;
  sel.innerHTML = `<option value="">未选择配置</option>` + state.sets.map((s) =>
    `<option value="${esc(s.id)}">${esc(s.name)}（${(s.loras || []).length}）</option>`).join("");
  sel.value = state.activeSetId || "";
  const cur = state.sets.find((s) => s.id === state.activeSetId);
  if (cur && $("#setName")) $("#setName").value = cur.name;
}

/* ---------------- 生成 ---------------- */

function buildPayload() {
  const composed = composePrompt();
  const body = {
    prompt: composed.prompt,
    negative_prompt: ($("#negative").value || "").trim(),
    model: state.model,
    arch: state.arch,
    width: state.width,
    height: state.height,
    steps: state.steps,
    cfg: state.cfg,
    seed: Number($("#seed").value) || 0,
    sampler: state.sampler,
    scheduler: state.scheduler,
    batch_size: state.batch,
    loras: state.loras.map((l) => ({ name: l.name, strength_model: l.sm, strength_clip: l.sc })),
    wait: false,
    filename_prefix: "mobile",
  };
  if (state.archSpec && state.archSpec.kind === "dit") {
    body.vae = state.vae;
    body.text_encoder = state.te;
  }
  if (state.mode === "img2img" && state.initImage) {
    body.init_image = state.initImage;
    body.denoise = state.denoise;
  }
  return body;
}

function setBusy(busy, label) {
  const btn = $("#generateBtn");
  if (!btn) return;
  btn.disabled = !!busy;
  btn.textContent = busy ? (label || "生成中…") : "生成图像";
}

function showProgress(label) {
  $("#progressCard").classList.remove("hidden");
  $("#progLabel").textContent = label || "准备中";
  $("#progPct").textContent = "0%";
  $("#progFill").style.width = "0%";
  $("#progPrompt").textContent = ($("#prompt").value || "").slice(0, 60);
  $("#progTime").textContent = "0s";
}

function hideProgress() {
  $("#progressCard").classList.add("hidden");
}

async function pollJob(pid, started) {
  const limit = 15 * 60 * 1000;
  while (true) {
    await new Promise((r) => setTimeout(r, 900));
    if (state.canceled) {
      const err = new Error("已取消");
      err.canceled = true;
      throw err;
    }
    let prog = null;
    try {
      prog = await api("/progress/" + encodeURIComponent(pid));
    } catch (e) { /* 进度失败不影响主流程 */ }
    if (prog) {
      $("#progLabel").textContent = prog.error ? "出错" : (prog.label || prog.stage || "生成中");
      $("#progPct").textContent = (prog.pct || 0) + "%";
      $("#progFill").style.width = Math.max(3, prog.pct || 0) + "%";
      if (prog.max) $("#progPrompt").textContent = `采样 ${prog.value}/${prog.max}`;
    }
    $("#progTime").textContent = Math.round((Date.now() - started) / 1000) + "s";

    let job;
    try {
      job = await api("/job/" + encodeURIComponent(pid));
    } catch (e) {
      if (Date.now() - started > limit) throw new Error("等待超时");
      continue;
    }
    if (job.status === "success") return job;
    if (job.status === "error") throw new Error(job.error || "生成失败，检查模型 / VAE / 提示词");
    if (prog && prog.stage === "canceled") {
      const err = new Error("已取消");
      err.canceled = true;
      throw err;
    }
    if (Date.now() - started > limit) throw new Error("等待超时");
  }
}

async function generate() {
  if (state.busy) return;
  const promptText = ($("#prompt").value || "").trim();
  if (!promptText) { toast("先写点提示词"); $("#prompt").focus(); return; }
  if (!state.model) { toast("先选一个模型"); openModelSheet(); return; }
  if (state.mode === "img2img" && !state.initImage) { toast("图生图需要先选参考图"); return; }

  state.busy = true;
  state.canceled = false;
  setBusy(true, "提交中");
  showProgress("提交中");
  const started = Date.now();

  try {
    const queued = await api("/generate", { method: "POST", body: JSON.stringify(buildPayload()) });
    state.promptId = queued.prompt_id || "";
    if (queued.note) toast(queued.note);
    $("#progLabel").textContent = "排队中";

    const job = await pollJob(state.promptId, started);
    if (!job.images || !job.images.length) throw new Error("没有返回图片");
    const sec = Math.round((Date.now() - started) / 1000);
    await showResult(job.images[0], promptText, sec);
  } catch (e) {
    if (e && e.canceled) toast("已取消");
    else toast(e.message || "生成失败");
  } finally {
    hideProgress();
    state.promptId = "";
    state.busy = false;
    setBusy(false);
  }
}

async function cancelGenerate() {
  if (!state.promptId) return;
  state.canceled = true;
  try {
    await api("/cancel", { method: "POST", body: JSON.stringify({ prompt_id: state.promptId }) });
  } catch (e) { /* ignore */ }
  toast("已取消");
}

/* ---------------- 结果 ---------------- */

async function fetchBlob(url, attempts = 3) {
  const sep = url.indexOf("?") >= 0 ? "&" : "?";
  const target = url + sep + "format=webp&q=92";
  for (let i = 0; i < attempts; i++) {
    if (i) await new Promise((r) => setTimeout(r, 800 * i));
    try {
      const ctrl = new AbortController();
      const timer = setTimeout(() => ctrl.abort(), 60000);
      const res = await fetch(target, {
        headers: state.key ? { "X-API-Key": state.key } : {},
        signal: ctrl.signal,
        cache: "no-store",
      });
      clearTimeout(timer);
      if (!res.ok) throw new Error("HTTP " + res.status);
      return await res.blob();
    } catch (e) { /* retry */ }
  }
  throw new Error("图片下载失败，网络不稳");
}

async function showResult(image, promptText, sec) {
  const item = {
    name: image.filename,
    url: image.cache_url || image.url,
    thumb: image.thumb_url || image.url,
    prompt: promptText,
    negative: ($("#negative").value || "").trim(),
    ts: Date.now(),
    sec,
  };
  state.lastImage = item;

  const blob = await fetchBlob(item.url);
  state.lastBlob = blob;
  state.lastName = (image.filename || "comfy.png").replace(/\.png$/i, ".webp");

  $("#resultImg").src = URL.createObjectURL(blob);
  $("#resultImg").onclick = () => openViewer(item);
  $("#resultMeta").textContent = sec + "s";
  $("#resultPrompt").textContent = promptText;
  const empty = $("#resultEmpty");
  if (empty) empty.classList.add("hidden");

  state.history.unshift({ url: item.url, thumb: item.thumb, filename: item.name, prompt: promptText, ts: Date.now() });
  state.history = state.history.slice(0, 60);
  localStorage.setItem("history", JSON.stringify(state.history));

  showTab("res");
  ensureLocal(item).catch(() => {});
  loadServerHistory();
}

async function saveToAlbum(item) {
  const target = item || state.lastImage;
  if (!target || !target.name) { toast("没有可保存的图片"); return; }
  const native = nativeBridge();
  const existing = findLocal(target.name);
  if (native && native.saveCached && existing) {
    if (native.saveCached(existing)) return;
  }
  try {
    const key = await ensureLocal(target);
    if (key && native && native.saveCached && native.saveCached(key)) return;
  } catch (e) { /* fallthrough */ }
  try {
    const blob = await fetchBlob(target.url || target.thumb, 2);
    if (window.Native && window.Native.saveImage) {
      window.Native.saveImage(target.name, await blobToBase64(blob));
    } else {
      const a = document.createElement("a");
      a.href = URL.createObjectURL(blob);
      a.download = target.name;
      a.click();
      setTimeout(() => URL.revokeObjectURL(a.href), 3000);
    }
  } catch (e) {
    toast("保存失败：" + (e.message || e));
  }
}

/* ---------------- 本地缓存 ---------------- */

function cacheKey(name, ext) {
  return String(name || "").replace(/\.(png|webp|jpg|jpeg)$/i, "." + ext);
}

function findLocal(name) {
  const native = nativeBridge();
  if (!native || !name) return "";
  for (const ext of ["png", "webp"]) {
    const k = cacheKey(name, ext);
    if (native.cacheHas(k)) return k;
  }
  return "";
}

function preferPng(link) {
  return !link || link.path === "lan" || link.path === "local";
}

async function ensureLocal(item) {
  if (!item || !item.name) return "";
  const native = nativeBridge();
  if (!native) return "";
  const existing = findLocal(item.name);
  if (existing) return existing;

  let link = null;
  try { link = await getLink(); } catch (e) { /* ignore */ }
  const png = preferPng(link);
  const key = cacheKey(item.name, png ? "png" : "webp");
  let url;
  if (png) {
    url = state.gateway + "/original/" + encodeURIComponent(item.name)
      + (state.key ? "?k=" + encodeURIComponent(state.key) : "");
  } else {
    const base = localizeUrl(item.url || item.thumb);
    url = base + (base.indexOf("?") >= 0 ? "&" : "?") + "format=webp&q=92";
  }
  if (!url) return "";
  const res = await fetch(url, { headers: state.key ? { "X-API-Key": state.key } : {} });
  if (!res.ok) throw new Error("HTTP " + res.status);
  const blob = await res.blob();
  native.cachePut(key, await blobToBase64(blob));
  return key;
}

function localSrc(name) {
  const native = nativeBridge();
  const key = findLocal(name);
  if (!key || !native) return "";
  const b64 = native.cacheGet(key);
  if (!b64) return "";
  return "data:image/" + (key.endsWith(".png") ? "png" : "webp") + ";base64," + b64;
}

async function getLink() {
  if (state.link && Date.now() - state.linkAt < 30000) return state.link;
  const info = await api("/link");
  state.link = info;
  state.linkAt = Date.now();
  return info;
}

/* ---------------- 历史 ---------------- */

function historyItems() {
  if (state.serverHistory && state.serverHistory.length) return state.serverHistory;
  return state.history.map((h) => ({
    ts: h.ts, prompt: h.prompt, thumb: h.thumb || h.url, url: h.url, name: h.filename,
  }));
}

async function loadServerHistory() {
  try {
    const data = await api("/history?limit=100");
    state.serverHistory = Array.isArray(data.items) ? data.items : [];
  } catch (e) {
    if (!state.serverHistory) state.serverHistory = [];
  }
  renderHistoryGrid();
  const c = $("#histCount");
  if (c) c.textContent = historyItems().length + " 张";
  return state.serverHistory;
}

const BLANK_IMG = "data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7";

function blankOr(src) { return src ? esc(src) : BLANK_IMG; }

function renderHistoryGrid() {
  const box = $("#historyGrid");
  if (!box) return;
  const items = historyItems();
  if (!items.length) {
    box.innerHTML = `<p class="empty">还没有作品</p>`;
    return;
  }
  box.innerHTML = items.map((item, i) => {
    const thumb = localizeUrl(item.thumb || item.url);
    const local = findLocal(item.name);
    const native = nativeBridge();
    const src = local && native
      ? "data:image/" + (local.endsWith(".png") ? "png" : "webp") + ";base64," + native.cacheGet(local)
      : thumb;
    const missing = !src;
    return `<div class="history-cell${missing ? " missing" : ""}" data-index="${i}">
      <img class="thumb${missing ? " broken" : ""}" src="${blankOr(src)}" alt="" loading="lazy"
           onerror="this.classList.add('broken');this.parentNode.classList.add('missing')">
      <span class="ts">${fmtTs(item.ts)}</span>
    </div>`;
  }).join("");
}

/* ---------------- 参数详情 ---------------- */

function paramsRow(k, v) {
  if (v === undefined || v === null || v === "") return "";
  return `<div class="params-row"><span class="k">${esc(k)}</span><span class="v">${esc(v)}</span></div>`;
}

function openParams(item) {
  const body = $("#paramsBody");
  if (!body || !item) return;
  state.paramsItem = item;
  let html = "<h3>基础参数</h3>";
  html += paramsRow("模型", item.model);
  html += paramsRow("架构", archLabel(item.arch));
  html += paramsRow("步数", item.steps);
  html += paramsRow("CFG", item.cfg);
  html += paramsRow("尺寸", item.width && item.height ? item.width + "×" + item.height : "");
  html += paramsRow("种子", item.seed);
  html += paramsRow("采样器", [item.sampler, item.scheduler].filter(Boolean).join(" / "));
  html += paramsRow("VAE", item.vae && item.vae !== "内置" ? item.vae : "");
  html += paramsRow("文本编码器", item.text_encoder);
  html += paramsRow("模式", item.mode === "img2img" ? "图生图" : "文生图");
  html += paramsRow("耗时", item.elapsed ? item.elapsed + "s" : "");
  html += paramsRow("时间", fmtTs(item.ts));

  if (item.loras && item.loras.length) {
    html += "<h3>LoRA</h3>";
    item.loras.forEach((l) => {
      const w = l.strength != null ? Number(l.strength).toFixed(2) : "";
      html += `<div class="params-row lora"><span class="k">${esc(l.name || "")}</span><span class="v">${esc(w)}</span></div>`;
    });
  }
  if (item.prompt) html += `<h3>图像生成提示词</h3><div class="params-prompt">${esc(item.prompt)}</div>`;
  if (item.negative) html += `<h3>负向提示词</h3><div class="params-prompt">${esc(item.negative)}</div>`;
  body.innerHTML = html;
  closeSheets();
  openSheet("#paramsSheet");
}

/* ---------------- 弹层 ---------------- */

function lockPage(locked) {
  const root = document.documentElement;
  const body = document.body;
  if (locked) {
    if (!body.classList.contains("no-scroll")) {
      state.scrollY = window.scrollY || 0;
      body.style.top = `-${state.scrollY}px`;
      root.classList.add("no-scroll");
      body.classList.add("no-scroll");
    }
  } else {
    root.classList.remove("no-scroll");
    body.classList.remove("no-scroll");
    body.style.top = "";
    window.scrollTo(0, state.scrollY || 0);
  }
}

function sheetOpen() {
  return !!document.querySelector(".sheet:not(.hidden)");
}

function openSheet(id) {
  $("#sheetMask").classList.remove("hidden");
  $(id).classList.remove("hidden");
  lockPage(true);
}

function closeSheets() {
  ["#sheetMask", "#loraSheet", "#settingsSheet", "#historySheet", "#paramsSheet",
    "#diagnoseSheet", "#modelSheet", "#advancedSheet", "#upscaleSheet"]
    .forEach((sel) => { const el = $(sel); if (el) el.classList.add("hidden"); });
  if (!sheetOpen() && $("#viewer").classList.contains("hidden")) lockPage(false);
}

window.__onBack = function () {
  try {
    if (!$("#viewer").classList.contains("hidden")) { closeViewer(); return true; }
    if (sheetOpen()) { closeSheets(); return true; }
    return false;
  } catch (e) {
    return false;
  }
};

/* ---------------- 全屏查看 ---------------- */

const zoom = { scale: 1, x: 0, y: 0, dist: 0, base: 1, panX: 0, panY: 0 };

function applyZoom() {
  const img = $("#viewerImg");
  if (img) img.style.transform = `translate(${zoom.x}px, ${zoom.y}px) scale(${zoom.scale})`;
}

function resetZoom() { zoom.scale = 1; zoom.x = 0; zoom.y = 0; applyZoom(); }

function bindZoom() {
  const stage = $("#viewerStage");
  if (!stage) return;
  const dist = (a, b) => Math.hypot(a.clientX - b.clientX, a.clientY - b.clientY);

  stage.addEventListener("touchstart", (e) => {
    if (e.touches.length === 2) {
      zoom.dist = dist(e.touches[0], e.touches[1]);
      zoom.base = zoom.scale;
    } else if (e.touches.length === 1 && zoom.scale > 1) {
      zoom.panX = e.touches[0].clientX;
      zoom.panY = e.touches[0].clientY;
    }
  }, { passive: true });

  stage.addEventListener("touchmove", (e) => {
    if (e.touches.length === 2) {
      e.preventDefault();
      const d = dist(e.touches[0], e.touches[1]);
      if (zoom.dist > 0) {
        zoom.scale = Math.min(6, Math.max(1, (zoom.base * d) / zoom.dist));
        applyZoom();
      }
    } else if (e.touches.length === 1 && zoom.scale > 1) {
      e.preventDefault();
      zoom.x += e.touches[0].clientX - zoom.panX;
      zoom.y += e.touches[0].clientY - zoom.panY;
      zoom.panX = e.touches[0].clientX;
      zoom.panY = e.touches[0].clientY;
      applyZoom();
    }
  }, { passive: false });

  stage.addEventListener("touchend", (e) => {
    if (e.touches.length < 2) zoom.dist = 0;
    if (zoom.scale <= 1.02) resetZoom();
  });

  let lastTap = 0;
  stage.addEventListener("click", () => {
    const now = Date.now();
    if (now - lastTap < 320) {
      zoom.scale = zoom.scale > 1 ? 1 : 2.5;
      zoom.x = 0; zoom.y = 0;
      applyZoom();
    }
    lastTap = now;
  });
}

function openViewer(item) {
  state.viewerItem = item || null;
  resetZoom();
  const img = $("#viewerImg");
  const local = item && item.name ? localSrc(item.name) : "";
  img.src = local || localizeUrl((item && (item.url || item.thumb)) || "");
  $("#viewer").classList.remove("hidden");
  lockPage(true);
  if (item && item.name && window.Native && !local) {
    ensureLocal(item).then((key) => {
      if (key && state.viewerItem === item) {
        const b64 = window.Native.cacheGet(key);
        if (b64) img.src = "data:image/" + (key.endsWith(".png") ? "png" : "webp") + ";base64," + b64;
      }
    }).catch(() => {});
  }
}

function closeViewer() {
  $("#viewer").classList.add("hidden");
  const img = $("#viewerImg");
  if (img) img.src = "";
  resetZoom();
  if (!sheetOpen()) lockPage(false);
}

/* ---------------- 放大 ---------------- */

function fillUpModelSelect() {
  const sel = $("#upModel");
  if (!sel) return;
  const list = state.upscalers || [];
  sel.innerHTML = list.length
    ? list.map((n) => `<option value="${esc(n)}">${esc(n)}</option>`).join("")
    : `<option value="">（没有放大模型）</option>`;
}

function renderUpScaleChips() {
  const box = $("#upScaleChips");
  if (!box) return;
  box.innerHTML = [1.5, 2, 3, 4].map((s) =>
    `<button class="chip ${s === state.upScale ? "active" : ""}" data-scale="${s}">${s}×</button>`
  ).join("");
}

function openUpscale(item) {
  const target = item || state.lastImage || historyItems()[0];
  if (!target || !target.name) { toast("先选一张图"); return; }
  state.upTarget = target;
  $("#upSource").textContent = target.name;
  renderUpScaleChips();
  fillUpModelSelect();
  $$("#upModeSeg .seg-item").forEach((b) => b.classList.toggle("on", b.dataset.mode === state.upMode));
  $("#upUltimateBox").classList.toggle("hidden", state.upMode !== "ultimate");
  $("#upDenoiseVal").textContent = Number($("#upDenoise").value).toFixed(2);
  $("#upStepsVal").textContent = $("#upSteps").value;
  $("#upResult").textContent = "";
  $("#upModeHint").textContent = state.upMode === "ultimate"
    ? "分块重绘：细节更实，需要采样，耗时较长"
    : "纯像素放大：几秒完成，不改画面内容";
  closeSheets();
  openSheet("#upscaleSheet");
}

async function runUpscale() {
  const item = state.upTarget;
  if (!item || !item.name) { toast("先选一张图"); return; }
  const btn = $("#upscaleRun");
  btn.disabled = true;
  btn.textContent = "放大中…";
  $("#upResult").textContent = "已提交，等待 ComfyUI…";
  try {
    const body = {
      filename: item.name,
      mode: state.upMode,
      scale: state.upScale,
      method: "lanczos",
      upscale_model: $("#upModel").value || "",
      denoise: Number($("#upDenoise").value) || 0.35,
      steps: Number($("#upSteps").value) || 12,
      prompt: item.prompt || ($("#prompt").value || ""),
      negative_prompt: item.negative || "",
      wait: true,
      timeout: 900,
      filename_prefix: "upscale",
    };
    if (!body.upscale_model && state.upMode === "ultimate") body.mode = "simple";
    const res = await api("/upscale", { method: "POST", body: JSON.stringify(body) });
    if (!res.ok || !res.images || !res.images.length) throw new Error(res.error || "没有返回图片");
    const img = res.images[0];
    $("#upResult").textContent = `完成 · ${res.mode === "ultimate" ? "重绘" : "像素"} ${res.scale}× · ${res.elapsed}s`;
    await showResult(img, item.prompt || "", res.elapsed);
    closeSheets();
  } catch (e) {
    $("#upResult").textContent = "失败：" + (e.message || e);
  } finally {
    btn.disabled = false;
    btn.textContent = "开始放大";
  }
}

/* ---------------- 图生图 ---------------- */

function setMode(mode) {
  state.mode = mode;
  $("#modeT2I").classList.toggle("on", mode === "txt2img");
  $("#modeI2I").classList.toggle("on", mode === "img2img");
  $("#i2iBox").classList.toggle("hidden", mode !== "img2img");
  if (mode === "img2img" && !state.initImage) {
    const last = state.lastImage || historyItems()[0];
    if (last) useInitImage(last);
  }
}

async function useInitImage(item) {
  if (!item || !item.name) return;
  try {
    const url = localizeUrl(item.url || item.thumb);
    const res = await fetch(url + (url.indexOf("?") >= 0 ? "&" : "?") + "format=webp&q=92", {
      headers: state.key ? { "X-API-Key": state.key } : {},
    });
    if (!res.ok) throw new Error("HTTP " + res.status);
    const blob = await res.blob();
    state.initImage = await blobToBase64(blob);
    const img = $("#i2iPreview");
    img.src = URL.createObjectURL(blob);
    img.classList.remove("hidden");
    $("#i2iHint").textContent = item.name;
    toast("已设为参考图");
  } catch (e) {
    toast("读取参考图失败");
  }
}

/* ---------------- 连接 / 互联 ---------------- */

function renderGwInfo() {
  const el = $("#gwNow");
  if (!el) return;
  el.textContent = "当前：" + state.gateway + "（" + (gatewayKind(state.gateway) || "自定义") + "）";
}

function renderRelay() {
  const url = $("#relayUrl");
  if (!url) return;
  let base = state.gateway;
  try {
    const u = new URL(state.gateway);
    const port = (state.relay && state.relay.proxy_port) || 8190;
    base = `${u.protocol}//${u.hostname}:${port}`;
  } catch (e) { /* ignore */ }
  url.textContent = base;
  const hint = $("#relayHint");
  if (hint) {
    hint.textContent = "酒馆里选 ComfyUI，地址填这个；它直接连电脑的 8188，不经过网关鉴权。";
  }
}

async function saveSettings() {
  state.gatewayLan = trimUrl($("#lanInput").value);
  state.gatewayRemote = trimUrl($("#remoteInput").value);
  state.autoGw = $("#autoGwInput").checked;
  state.key = ($("#keyInput").value || "").trim();
  localStorage.setItem("gwLan", state.gatewayLan);
  localStorage.setItem("gwRemote", state.gatewayRemote);
  localStorage.setItem("gwAuto", state.autoGw ? "1" : "0");
  localStorage.setItem("key", state.key);
  if (!state.autoGw) {
    const single = state.gatewayLan || state.gatewayRemote;
    if (single) {
      state.gateway = single;
      localStorage.setItem("gateway", single);
    }
  }
  try {
    await pickGateway(true);
    await loadMeta();
    renderGwInfo();
    renderRelay();
    closeSheets();
    toast("连接成功 · " + gatewayKind(state.gateway));
  } catch (e) {
    setConn("未连接 · " + (e.message || "检查地址与 Key"), false);
    toast("连接失败：" + (e.message || e));
  }
}

/* ---------------- 诊断 ---------------- */

function diagDot(level) { return level === "ok" ? "✓" : level === "warn" ? "!" : "✕"; }

function diagClock(ts) {
  const d = new Date(Number(ts) * 1000 || Date.now());
  return `${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())}`;
}

function parseBase(base) {
  try {
    const u = new URL(base);
    return { host: u.hostname, port: Number(u.port) || 8189 };
  } catch (e) { return null; }
}

function isIp(host) { return /^\d{1,3}(\.\d{1,3}){3}$/.test(host || ""); }

function ipToInt(ip) {
  return ip.split(".").reduce((acc, p) => ((acc << 8) + (Number(p) & 255)) >>> 0, 0);
}

function sameSubnet(a, prefix, b) {
  if (!isIp(a) || !isIp(b)) return null;
  const p = Number(prefix) || 24;
  const mask = p >= 32 ? 0xffffffff : (0xffffffff << (32 - p)) >>> 0;
  return ((ipToInt(a) & mask) >>> 0) === ((ipToInt(b) & mask) >>> 0);
}

function nativeDetail() {
  if (window.Native && window.Native.netDetail) {
    try { return JSON.parse(window.Native.netDetail() || "{}"); } catch (e) { /* ignore */ }
  }
  return {};
}

async function tcpCheck(host, port) {
  if (window.Native && window.Native.tcpProbe) {
    try { return JSON.parse(window.Native.tcpProbe(host, port, 2500) || "{}"); } catch (e) { /* ignore */ }
  }
  const r = await probeGateway(`http://${host}:${port}`, 2500);
  return r ? { ok: true, ms: r.ms, error: "" } : { ok: false, ms: 2500, error: "timeout" };
}

function tcpText(r, port) {
  if (!r) return { level: "warn", text: "未检测" };
  if (r.ok) return { level: "ok", text: `端口 ${port} 可连 · ${r.ms}ms` };
  if (r.error === "refused") return { level: "fail", text: `端口 ${port} 拒绝连接` };
  if (r.error === "dns") return { level: "fail", text: "域名解析失败" };
  if (r.error === "timeout") return { level: "fail", text: `连接超时（${port} 无响应）` };
  return { level: "fail", text: `连接失败（${r.error || "未知"}）` };
}

async function linkGroups(settledLan, settledRemote) {
  const d = nativeDetail();
  const hasNative = !!(window.Native && window.Native.tcpProbe);

  const lan = { key: "lan", title: "局域网", checks: [] };
  const lanBase = state.gatewayLan || "";
  const lanHost = parseBase(lanBase);
  const wifiIp = d.wifiIp || "";
  const prefix = d.wifiPrefix || 24;

  if (hasNative) {
    if (wifiIp) {
      const same = lanHost && isIp(lanHost.host) ? sameSubnet(wifiIp, prefix, lanHost.host) : null;
      if (same === true) {
        lan.checks.push({ level: "ok", label: "手机地址", detail: `${wifiIp}/${prefix} · 与电脑 ${lanHost.host} 同网段` });
      } else if (same === false) {
        lan.checks.push({ level: "fail", label: "手机地址", detail: `${wifiIp}/${prefix} · 电脑在 ${lanHost.host}，不同网段`,
          action: "换成电脑所在的那个 WiFi" });
      } else {
        lan.checks.push({ level: "ok", label: "手机地址", detail: `${wifiIp}/${prefix}` });
      }
    } else if (d.cellIp) {
      lan.checks.push({ level: "fail", label: "手机地址", detail: `只有移动数据 ${d.cellIp}`,
        action: "局域网访问必须和电脑连同一个 WiFi" });
    } else {
      lan.checks.push({ level: "warn", label: "手机地址", detail: "没读到 WiFi 地址" });
    }
  }

  if (lanHost) {
    const r = settledLan || (await tcpCheck(lanHost.host, lanHost.port));
    const t = tcpText(r, lanHost.port);
    lan.checks.push({
      level: t.level, label: `连接 ${lanBase}`, detail: t.text,
      action: t.level === "ok" ? ""
        : r && r.error === "refused" ? "网关没启动（电脑是开着的）"
          : "电脑关机、不在同一 WiFi，或被防火墙拦住",
    });
    lan.ok = t.level === "ok";
    lan.refused = !!(r && r.error === "refused");
    lan.timeout = !!(r && (r.error === "timeout" || r.error === "unreachable"));
  } else {
    lan.checks.push({ level: "fail", label: "局域网地址", detail: "没有填写" });
    lan.ok = false;
  }

  const remote = { key: "remote", title: "远程（Tailscale）", checks: [] };
  const remoteBase = state.gatewayRemote || "";
  const remoteHost = parseBase(remoteBase);

  if (remoteHost) {
    const r = settledRemote || (await tcpCheck(remoteHost.host, remoteHost.port));
    const t = tcpText(r, remoteHost.port);
    if (hasNative) {
      if (t.level === "ok" && d.vpnIp) {
        remote.checks.push({ level: "ok", label: "Tailscale", detail: `隧道已建立 · 手机 ${d.vpnIp}` });
      } else if (d.vpn && d.vpnIp) {
        remote.checks.push({ level: "ok", label: "Tailscale", detail: `隧道已建立 · 手机 ${d.vpnIp}` });
      } else if (d.vpn) {
        remote.checks.push({ level: "warn", label: "Tailscale", detail: "VPN 开着但没拿到 100.x 地址" });
      } else {
        remote.checks.push({ level: "fail", label: "Tailscale", detail: "手机上没开 Tailscale",
          action: "打开 Tailscale App 并保持连接" });
      }
    }
    remote.checks.push({
      level: (t.level === "ok" ? "ok" : (r && r.error === "dns" ? "warn" : "fail")),
      label: `连接 ${remoteHost.host}:${remoteHost.port}`,
      detail: t.text,
      action: t.level === "ok" ? ""
        : r && r.error === "dns" ? "域名解析不了，确认 Tailscale 已连接"
          : r && r.error === "refused" ? "网关没启动（电脑是开着的）"
            : "电脑关机或 Tailscale 中继不通",
    });
    remote.ok = t.level === "ok";
    remote.refused = !!(r && r.error === "refused");
    remote.timeout = !!(r && (r.error === "timeout" || r.error === "unreachable"));
  } else {
    remote.checks.push({ level: "warn", label: "远程地址", detail: "没有填写" });
    remote.ok = false;
  }

  return [lan, remote];
}

function linkVerdict(groups, server) {
  const lan = groups[0] || {};
  const remote = groups[1] || {};
  if (lan.ok && remote.ok) {
    return { level: "ok", title: "两条链路都通", detail: "局域网和远程都能连上网关", action: "" };
  }
  if (lan.ok && !remote.ok) {
    return { level: "warn", title: "局域网可用，远程不通", detail: "现在能正常出图",
      action: "手机上打开 Tailscale 并确认已连上" };
  }
  if (!lan.ok && remote.ok) {
    return { level: "warn", title: "远程可用，局域网不通", detail: "通过 Tailscale 可以出图",
      action: "手机连的可能不是电脑所在的 WiFi" };
  }
  const gatewayAlive = (server || []).some((c) => c.label === "网关服务" && c.level === "ok");
  if (gatewayAlive) {
    return { level: "warn", title: "网关在跑，但链路探测异常", detail: "服务端自检是通的",
      action: "手机上如果开着代理/分应用代理，先关掉再检测" };
  }
  if (lan.refused || remote.refused) {
    return { level: "fail", title: "电脑在，但网关没启动", detail: "端口能连上却被拒绝",
      action: "双击 D 盘 ComfyClient 里的 start-gateway.bat" };
  }
  if (lan.timeout && remote.timeout) {
    return { level: "fail", title: "两种方式都不通", detail: "局域网和远程都超时",
      action: "确认电脑开着且没睡眠" };
  }
  return { level: "fail", title: "连不上网关", detail: "两条链路都没通", action: "按下面逐条排查" };
}

function groupHtml(group) {
  const rows = group.checks.map((c) => `
    <div class="diag-row ${c.level}">
      <span class="diag-mark">${diagDot(c.level)}</span>
      <div class="diag-text">
        <span class="diag-label">${esc(c.label)}</span>
        <span class="diag-detail">${esc(c.detail || "")}</span>
        ${c.action ? `<span class="diag-fix">→ ${esc(c.action)}</span>` : ""}
      </div>
    </div>`).join("");
  return `<div class="diag-group ${group.ok ? "ok" : "bad"}">
    <div class="diag-group-head"><span>${esc(group.title)}</span><em>${group.ok ? "可用" : "不通"}</em></div>
    ${rows}</div>`;
}

function deviceChecks() {
  const out = [];
  const net = netInfo();
  out.push({
    level: net.online === false ? "fail" : "ok",
    label: "手机联网",
    detail: (net.online === false ? "离线" : "在线") + (net.metered ? " · 移动数据" : " · WiFi"),
    action: net.online === false ? "手机没有联网" : "",
  });
  out.push({ level: "ok", label: "客户端", detail: `App v${APP_VERSION}`, action: "" });
  const native = nativeBridge();
  if (native && native.cacheInfo) {
    try {
      const st = JSON.parse(native.cacheInfo() || "{}");
      out.push({ level: "ok", label: "本地原图",
        detail: `${st.count || 0} 张 · ${((st.bytes || 0) / 1048576).toFixed(1)} MB`, action: "" });
    } catch (e) { /* ignore */ }
  }
  return out;
}

function renderDiagnose(payload) {
  const v = payload.verdict || {};
  const verdictEl = $("#diagVerdict");
  if (verdictEl) verdictEl.className = "diag-verdict " + (v.level || "ok");
  $("#diagTitle").textContent = v.title || "";
  $("#diagDetail").textContent = v.detail || "";
  const act = $("#diagAction");
  if (act) {
    if (v.action) { act.classList.remove("hidden"); act.textContent = "建议：" + v.action; }
    else act.classList.add("hidden");
  }

  const box = $("#diagChecks");
  if (box) {
    let html = (payload.links || []).map(groupHtml).join("");
    if (payload.server && payload.server.length) {
      html += `<div class="diag-group"><div class="diag-group-head"><span>服务端</span><em>网关自检</em></div>
        ${payload.server.map((c) => `
        <div class="diag-row ${c.level}">
          <span class="diag-mark">${diagDot(c.level)}</span>
          <div class="diag-text">
            <span class="diag-label">${esc(c.label)}</span>
            <span class="diag-detail">${esc(c.detail || "")}</span>
            ${c.action ? `<span class="diag-fix">→ ${esc(c.action)}</span>` : ""}
          </div>
        </div>`).join("")}</div>`;
    }
    html += `<div class="diag-group"><div class="diag-group-head"><span>手机</span><em>本地</em></div>
      ${deviceChecks().map((c) => `
      <div class="diag-row ${c.level}">
        <span class="diag-mark">${diagDot(c.level)}</span>
        <div class="diag-text">
          <span class="diag-label">${esc(c.label)}</span>
          <span class="diag-detail">${esc(c.detail || "")}</span>
        </div>
      </div>`).join("")}</div>`;
    box.innerHTML = html;
  }

  $("#diagLogNote").classList.add("hidden");
  const logBox = $("#diagLog");
  if (logBox) {
    const log = payload.log || [];
    logBox.textContent = log.length ? log.map((e) => {
      const lv = e.level === "error" ? "ERR" : e.level === "warn" ? "WRN" : "INF";
      return `${diagClock(e.ts)} ${lv} ${String(e.tag || "").padEnd(9)} ${e.msg}`;
    }).join("\n") : "（暂无日志）";
    logBox.scrollTop = logBox.scrollHeight;
  }
  state.diagData = payload;
}

async function runDiagnose(silent) {
  const btn = $("#diagRun");
  if (btn) { btn.disabled = true; btn.textContent = "检测中…"; }
  try {
    const lanHost = parseBase(state.gatewayLan);
    const remoteHost = parseBase(state.gatewayRemote);
    const [lanProbe, remoteProbe] = await Promise.all([
      lanHost ? tcpCheck(lanHost.host, lanHost.port) : Promise.resolve(null),
      remoteHost ? tcpCheck(remoteHost.host, remoteHost.port) : Promise.resolve(null),
    ]);
    const links = await linkGroups(lanProbe, remoteProbe);

    let server = null, log = [], version = "";
    try {
      const data = await api("/diagnose?log=200");
      server = data.checks || [];
      log = data.log || [];
      version = data.version || "";
    } catch (e) {
      try {
        const cached = JSON.parse(localStorage.getItem("diagCache") || "null");
        if (cached) { log = cached.log || []; version = cached.version || ""; }
        if (cached && log.length) {
          $("#diagLogNote").textContent = `网关当前不可达，这是 ${fmtTs(cached.at)} 的日志`;
          $("#diagLogNote").classList.remove("hidden");
        }
      } catch (err) { /* ignore */ }
      if (links[0].ok || links[1].ok) {
        server = [{ level: e.status === 401 ? "fail" : "warn", label: "网关接口",
          detail: e.status === 401 ? "401 · API Key 不对或没填" : (e.message || "请求失败"),
          action: e.status === 401 ? "设置里重新粘贴 API Key" : "" }];
      }
    }

    if (links[0].ok || links[1].ok) {
      try { localStorage.setItem("diagCache", JSON.stringify({ at: Date.now(), log: log.slice(-120), version })); }
      catch (e) { /* ignore */ }
    }

    renderDiagnose({ verdict: linkVerdict(links, server), links, server, log, version });
    return true;
  } catch (e) {
    renderDiagnose({
      verdict: { level: "fail", title: "诊断失败", detail: e.message || "未知错误", action: "" },
      links: [], server: null, log: [], version: "",
    });
    if (!silent) toast(e.message || "诊断失败");
    return false;
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "重新检测"; }
  }
}

function diagReportText() {
  const d = state.diagData;
  if (!d) return "还没有诊断结果";
  const lines = [`Comfy 口袋 连接诊断  ${new Date().toLocaleString("zh-CN")}`,
    `客户端 v${APP_VERSION} · 网关 ${d.version || "?"}`];
  const v = d.verdict || {};
  lines.push(`结论：${v.title || ""} ${v.detail || ""}`.trim());
  if (v.action) lines.push(`建议：${v.action}`);
  const push = (c) => lines.push(`${diagDot(c.level)} ${c.label}: ${c.detail || ""}${c.action ? "  → " + c.action : ""}`);
  (d.links || []).forEach((g) => {
    lines.push("", `【${g.title}】${g.ok ? "可用" : "不通"}`);
    (g.checks || []).forEach(push);
  });
  if (d.server && d.server.length) { lines.push("", "【服务端】"); d.server.forEach(push); }
  lines.push("", "【手机】");
  deviceChecks().forEach(push);
  lines.push("", "--- 日志 ---");
  (d.log || []).forEach((e) => {
    const lv = e.level === "error" ? "ERR" : e.level === "warn" ? "WRN" : "INF";
    lines.push(`${diagClock(e.ts)} ${lv} ${e.tag} ${e.msg}`);
  });
  return lines.join("\n");
}

/* ---------------- 绑定 ---------------- */

function bind() {
  $$("#tabs .tab").forEach((t) => t.addEventListener("click", () => showTab(t.dataset.tab)));

  $("#modelsBtn").addEventListener("click", openModelSheet);
  $("#modelPick").addEventListener("click", openModelSheet);
  $("#modelDone").addEventListener("click", closeSheets);

  $("#modelSeg").addEventListener("click", (e) => {
    const b = e.target.closest(".seg-item");
    if (!b) return;
    state.modelKind = b.dataset.kind;
    $$("#modelSeg .seg-item").forEach((x) => x.classList.toggle("on", x === b));
    renderModelList();
  });

  $("#modelList").addEventListener("click", (e) => {
    const item = e.target.closest(".model-item");
    if (item) selectModel(item.dataset.name);
  });

  $("#settingsBtn").addEventListener("click", () => {
    $("#lanInput").value = state.gatewayLan;
    $("#remoteInput").value = state.gatewayRemote;
    $("#autoGwInput").checked = state.autoGw;
    $("#keyInput").value = state.key;
    $("#verLine").textContent = `客户端 v${APP_VERSION}`;
    renderGwInfo();
    renderRelay();
    openSheet("#settingsSheet");
  });
  $("#settingsDone").addEventListener("click", closeSheets);
  $("#saveSettings").addEventListener("click", saveSettings);

  $("#relayCopy").addEventListener("click", async () => {
    const text = $("#relayUrl").textContent;
    try {
      await navigator.clipboard.writeText(text);
      toast("已复制");
    } catch (e) {
      if (window.Native && window.Native.copyText) {
        window.Native.copyText(text) ? toast("已复制") : toast("复制失败");
      } else toast("复制失败，可长按选择");
    }
  });

  $("#clearCacheBtn").addEventListener("click", () => {
    if (window.Native && window.Native.cacheClear) {
      window.Native.cacheClear();
      toast("本机图片已清空");
      renderHistoryGrid();
    } else {
      localStorage.removeItem("history");
      state.history = [];
      renderHistoryGrid();
      toast("已清空本地记录");
    }
  });

  $("#openDiagnose").addEventListener("click", () => {
    closeSheets();
    openSheet("#diagnoseSheet");
    runDiagnose(true);
  });
  $("#diagnoseDone").addEventListener("click", closeSheets);
  $("#diagRun").addEventListener("click", () => runDiagnose(false));
  $("#diagCopy").addEventListener("click", async () => {
    const text = diagReportText();
    try {
      await navigator.clipboard.writeText(text);
      toast("报告已复制");
    } catch (e) {
      if (window.Native && window.Native.copyText) {
        window.Native.copyText(text) ? toast("报告已复制") : toast("复制失败");
      } else toast("复制失败");
    }
  });

  $("#prompt").addEventListener("input", updateCounts);
  $("#negative").addEventListener("input", updateCounts);

  $("#modeT2I").addEventListener("click", () => setMode("txt2img"));
  $("#modeI2I").addEventListener("click", () => setMode("img2img"));

  $("#advBtn").addEventListener("click", () => {
    renderSize();
    renderChips();
    renderSliderLimits();
    renderLoraSummary();
    openSheet("#advancedSheet");
  });
  $("#advDone").addEventListener("click", closeSheets);
  $("#advReset").addEventListener("click", () => {
    applyArch(false);
    toast("已恢复默认参数");
  });

  $("#widthInput").addEventListener("change", () => applySize($("#widthInput").value, state.height));
  $("#heightInput").addEventListener("change", () => applySize(state.width, $("#heightInput").value));
  $("#swapBtn").addEventListener("click", () => applySize(state.height, state.width));
  $("#widthRange").addEventListener("input", (e) => applySize(e.target.value, state.height));
  $("#heightRange").addEventListener("input", (e) => applySize(state.width, e.target.value));

  $("#sizeChips").addEventListener("click", (e) => {
    const c = e.target.closest(".chip");
    if (c) applySize(c.dataset.w, c.dataset.h);
  });

  $("#samplerChips").addEventListener("click", (e) => {
    const c = e.target.closest(".chip");
    if (!c) return;
    state.sampler = c.dataset.sampler;
    renderChips();
  });
  $("#schedulerChips").addEventListener("click", (e) => {
    const c = e.target.closest(".chip");
    if (!c) return;
    state.scheduler = c.dataset.scheduler;
    renderChips();
  });

  $("#steps").addEventListener("input", (e) => {
    state.steps = Number(e.target.value);
    $("#stepsVal").textContent = String(state.steps);
  });
  $("#cfg").addEventListener("input", (e) => {
    state.cfg = Number(e.target.value);
    $("#cfgVal").textContent = Number(state.cfg).toFixed(1).replace(/\.0$/, "");
  });
  $("#batch").addEventListener("input", (e) => {
    state.batch = Number(e.target.value);
    $("#batchVal").textContent = String(state.batch);
  });
  $("#denoise").addEventListener("input", (e) => {
    state.denoise = Number(e.target.value);
    $("#denoiseVal").textContent = state.denoise.toFixed(2);
  });
  $("#diceBtn").addEventListener("click", () => {
    $("#seed").value = Math.floor(Math.random() * 2147483647);
  });

  $("#loraBtn").addEventListener("click", () => { renderSets(); renderLoraList($("#loraSearch").value); openSheet("#loraSheet"); });
  $("#loraBtn2").addEventListener("click", () => { renderSets(); renderLoraList($("#loraSearch").value); openSheet("#loraSheet"); });
  $("#loraDone").addEventListener("click", () => { closeSheets(); renderLoraSummary(); });
  $("#loraSearch").addEventListener("input", (e) => renderLoraList(e.target.value));

  $("#loraList").addEventListener("click", (e) => {
    if (e.target.matches('input[type="range"]') || e.target.matches('input[type="text"]')) return;
    const item = e.target.closest(".lora-item");
    if (item) toggleLora(item.dataset.name);
  });
  $("#loraList").addEventListener("input", (e) => {
    const range = e.target.closest("input[data-strength]");
    if (range) {
      const name = range.dataset.strength;
      const l = state.loras.find((x) => x.name === name);
      if (l) {
        l.sm = Number(range.value);
        l.sc = Number(range.value);
        range.nextElementSibling.textContent = l.sm.toFixed(2);
        renderLoraSummary();
      }
      return;
    }
    const trig = e.target.closest("input[data-trigger]");
    if (trig) {
      state.triggers[trig.dataset.trigger] = trig.value;
      saveTriggers();
    }
  });

  $("#setSelect").addEventListener("change", (e) => { state.activeSetId = e.target.value; renderSets(); });
  $("#setApply").addEventListener("click", () => {
    const set = state.sets.find((s) => s.id === state.activeSetId);
    if (!set) { toast("先选一套配置"); return; }
    const missing = (set.loras || []).filter((l) => !state.allLoras.includes(l.name));
    state.loras = (set.loras || []).filter((l) => state.allLoras.includes(l.name)).map((l) => ({ ...l }));
    if (missing.length) toast(`${missing.length} 个 LoRA 文件已不存在`);
    renderLoraSummary();
    renderLoraList($("#loraSearch").value);
  });
  $("#setSave").addEventListener("click", () => {
    const name = ($("#setName").value || "").trim();
    if (!name) { toast("填一个配置名称"); return; }
    const existing = state.sets.find((s) => s.id === state.activeSetId);
    if (existing) {
      existing.name = name;
      existing.loras = state.loras.map((l) => ({ ...l }));
    } else {
      state.sets.push({ id: "s" + Date.now(), name, loras: state.loras.map((l) => ({ ...l })) });
    }
    localStorage.setItem("loraSets", JSON.stringify(state.sets));
    renderSets();
    toast("已保存");
  });
  $("#setDelete").addEventListener("click", () => {
    if (!state.activeSetId) { toast("先选一套配置"); return; }
    state.sets = state.sets.filter((s) => s.id !== state.activeSetId);
    state.activeSetId = "";
    localStorage.setItem("loraSets", JSON.stringify(state.sets));
    renderSets();
    toast("已删除");
  });

  $("#generateBtn").addEventListener("click", generate);
  $("#cancelBtn").addEventListener("click", cancelGenerate);

  $("#downloadBtn").addEventListener("click", () => saveToAlbum(state.lastImage));
  $("#upscaleBtn").addEventListener("click", () => openUpscale(state.lastImage));
  $("#againBtn").addEventListener("click", generate);
  $("#resultParamsBtn").addEventListener("click", () => {
    const name = (state.lastImage || {}).name;
    const item = (state.serverHistory || []).find((x) => x.name === name) || state.lastImage;
    if (item) openParams(item);
    else toast("还没有可看的参数");
  });

  $("#historyRefresh").addEventListener("click", () => { loadServerHistory(); toast("已刷新"); });
  $("#historyGrid").addEventListener("click", (e) => {
    const cell = e.target.closest(".history-cell");
    if (!cell) return;
    const item = historyItems()[Number(cell.dataset.index)];
    if (!item) return;
    if (state.mode === "img2img") { useInitImage(item); showTab("gen"); return; }
    openViewer(item);
  });

  $("#pickImage").addEventListener("click", () => $("#filePick").click());
  $("#filePick").addEventListener("change", async (e) => {
    const file = e.target.files && e.target.files[0];
    if (!file) return;
    state.initImage = await blobToBase64(file);
    const img = $("#i2iPreview");
    img.src = URL.createObjectURL(file);
    img.classList.remove("hidden");
    $("#i2iHint").textContent = file.name;
  });

  $("#upscaleDone").addEventListener("click", closeSheets);
  $("#upModeSeg").addEventListener("click", (e) => {
    const b = e.target.closest(".seg-item");
    if (!b) return;
    state.upMode = b.dataset.mode;
    $$("#upModeSeg .seg-item").forEach((x) => x.classList.toggle("on", x === b));
    $("#upUltimateBox").classList.toggle("hidden", state.upMode !== "ultimate");
    $("#upModeHint").textContent = state.upMode === "ultimate"
      ? "分块重绘：细节更实，需要采样，耗时较长"
      : "纯像素放大：几秒完成，不改画面内容";
  });
  $("#upScaleChips").addEventListener("click", (e) => {
    const c = e.target.closest(".chip");
    if (!c) return;
    state.upScale = Number(c.dataset.scale);
    renderUpScaleChips();
  });
  $("#upDenoise").addEventListener("input", (e) => {
    $("#upDenoiseVal").textContent = Number(e.target.value).toFixed(2);
  });
  $("#upSteps").addEventListener("input", (e) => {
    $("#upStepsVal").textContent = e.target.value;
  });
  $("#upscaleRun").addEventListener("click", runUpscale);

  $("#paramsSave").addEventListener("click", () => saveToAlbum(state.paramsItem));
  $("#paramsDone").addEventListener("click", closeSheets);
  $("#paramsReuse").addEventListener("click", () => {
    const item = state.paramsItem;
    if (!item) return;
    if (item.prompt) { $("#prompt").value = item.prompt; updateCounts(); }
    if (item.negative) { $("#negative").value = item.negative; updateCounts(); }
    if (item.model && state.models.some((m) => m.name === item.model)) {
      state.model = item.model;
      if (item.arch) state.arch = item.arch;
      applyArch(true);
    }
    if (item.steps) { state.steps = item.steps; $("#steps").value = item.steps; }
    if (item.cfg) { state.cfg = item.cfg; $("#cfg").value = item.cfg; }
    if (item.width && item.height) applySize(item.width, item.height);
    renderSliderLimits();
    closeSheets();
    showTab("gen");
    toast("已载入参数");
  });

  $("#paramsOriginal").addEventListener("click", async () => {
    const item = state.paramsItem;
    if (!item || !item.name) return;
    const url = state.gateway + "/original/" + encodeURIComponent(item.name)
      + (state.key ? "?k=" + encodeURIComponent(state.key) : "");
    try {
      const res = await fetch(url, { headers: state.key ? { "X-API-Key": state.key } : {} });
      if (!res.ok) throw new Error("HTTP " + res.status);
      const blob = await res.blob();
      if (window.Native && window.Native.saveImage) {
        window.Native.saveImage(item.name, await blobToBase64(blob));
      } else {
        const a = document.createElement("a");
        a.href = URL.createObjectURL(blob);
        a.download = item.name;
        a.click();
        setTimeout(() => URL.revokeObjectURL(a.href), 3000);
        toast("已下载原图 " + Math.round(blob.size / 1024) + " KB");
      }
    } catch (e) {
      toast("原图下载失败：" + (e.message || e));
    }
  });

  $("#viewerClose").addEventListener("click", closeViewer);
  $("#viewerParams").addEventListener("click", () => {
    if (state.viewerItem) { closeViewer(); openParams(state.viewerItem); }
  });
  $("#viewerSave").addEventListener("click", () => saveToAlbum(state.viewerItem));
  bindZoom();

  $("#sheetMask").addEventListener("click", closeSheets);
}

/* ---------------- 启动 ---------------- */

async function init() {
  bind();
  updateCounts();
  renderModelHead();
  renderRelay();

  const net = netInfo();
  setConn(net.online === false ? "手机未联网" : "连接中…", net.online === false ? false : null);

  try {
    await pickGateway();
    await loadMeta();
    setConn("已连接 · " + gatewayKind(state.gateway), true);
  } catch (e) {
    setConn("未连接 · 点右上角连接图标", false);
    if (!state.models.length) toast("连不上网关，检查连接设置");
  }

  loadServerHistory();
  getLink().catch(() => {});
  showTab("gen");
}

document.addEventListener("DOMContentLoaded", init);
