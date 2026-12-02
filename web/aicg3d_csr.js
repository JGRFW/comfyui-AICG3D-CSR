// comfyui-AICG3D-CSR 前端扩展
// 1) 节点②：九宫格参考图（图像1~图像9，点击上传 / 点叉删除）+ 参考视频区（点击上传 / 点叉删除）
//    + 「＋加一格 / －减一格」按钮（默认展开 3 格）；
//    图像与参考视频的路径下拉框全部隐藏，仅作为数据载体（值由前端写入）。
//    「场景图槽位」选中的格子标成橙色“（场景）”，绑定关系一目了然。
// 2) 节点③④：节点内进度条，显示百分比、已用时间与预计剩余时间
import { app } from "../../scripts/app.js";
import { api } from "../../scripts/api.js";

const MEDIA = "AICG3DMediaStage";
const PROMPT = "AICG3DPromptStage";
const SYNTH = "AICG3DSynthStage";

const TOTAL_SLOTS = 9;
const DEFAULT_OPEN = 3;
const IMAGE_WIDGETS = Array.from({ length: TOTAL_SLOTS }, (_, i) => "image_" + (i + 1));
const HIDDEN_WIDGETS = new Set([...IMAGE_WIDGETS, "source_video"]);
const NONE = new Set(["", "none", "无"]);

function slotLabel(i, isScene) {
  return "图像" + i + (isScene ? "（场景）" : "");
}

function cleanName(v) {
  if (typeof v !== "string") return "";
  let s = v.trim();
  const cut = s.indexOf(" [");
  if (cut > 0) s = s.slice(0, cut); // 去掉 " [input]" 这类标注
  return s;
}

function viewUrl(name, type) {
  let sub = "";
  let file = name;
  const i = name.lastIndexOf("/");
  if (i > 0) {
    sub = name.slice(0, i);
    file = name.slice(i + 1);
  }
  const q = new URLSearchParams({ filename: file, subfolder: sub, type: type || "input", t: String(Date.now()) });
  return api.apiURL("/view?" + q.toString());
}

function fmtSec(s) {
  s = Math.max(0, s);
  if (s < 60) return Math.round(s) + " 秒";
  const m = Math.floor(s / 60);
  const r = Math.round(s % 60);
  return m + " 分 " + String(r).padStart(2, "0") + " 秒";
}

// ---------------------------------------------------------------------------
// 节点②：参考视频区 + 九宫格（点击上传 / 叉删除 / 增减格子）
// ---------------------------------------------------------------------------
function setupMediaStage(nodeType) {
  const origCreated = nodeType.prototype.onNodeCreated;

  nodeType.prototype.onNodeCreated = function () {
    origCreated?.apply(this, arguments);
    const node = this;
    if (typeof node.addDOMWidget !== "function") return;
    try {
    node.__csr = { open: DEFAULT_OPEN };
    mediaNodes.add(node);
    const origRemovedMedia = node.onRemoved;
    node.onRemoved = function () {
      mediaNodes.delete(node);
      origRemovedMedia?.apply(this, arguments);
    };

    // 路径下拉框全部隐藏：图像 1~9 + 参考视频，仅作为数据载体（值由本面板写入）
    for (const w of node.widgets || []) {
      if (HIDDEN_WIDGETS.has(w.name)) w.hidden = true;
    }

    // 兜底：把 ComfyUI 给上传控件自动加的内置预览（节点底部重复显示视频的那个）藏起来，
    // 视频只在顶部自定义预览区显示一份
    function hideBuiltInPreviews() {
      for (const w of node.widgets || []) {
        if (typeof w.name !== "string" || w.name.startsWith("AICG3D")) continue;
        if (/preview/i.test(w.name)) {
          w.hidden = true;
          if (w.element) w.element.style.display = "none";
        }
      }
    }
    hideBuiltInPreviews();

    const root = document.createElement("div");
    root.style.cssText = "display:flex;flex-direction:column;gap:6px;width:100%;padding:2px 0;";

    // ---- 参考视频区：点击上传 / 叉删除 ----
    const videoBox = document.createElement("div");
    videoBox.style.cssText = "position:relative;border:1px dashed #5a6472;border-radius:6px;background:#14161a;cursor:pointer;overflow:hidden;display:flex;align-items:center;justify-content:center;min-height:56px;";
    const videoHint = document.createElement("div");
    videoHint.style.cssText = "font-size:12px;opacity:.75;padding:12px 8px;text-align:center;line-height:1.5;";
    videoHint.textContent = "参考视频（原片）：点击上传";
    const videoEl = document.createElement("video");
    videoEl.style.cssText = "width:100%;max-height:180px;display:none;background:#000;";
    videoEl.controls = true;
    const videoX = document.createElement("button");
    videoX.textContent = "✕";
    videoX.title = "删除参考视频";
    videoX.style.cssText = "position:absolute;top:4px;right:4px;width:22px;height:22px;line-height:1;font-size:13px;border-radius:4px;border:1px solid #777;background:rgba(0,0,0,.55);color:#eee;cursor:pointer;display:none;z-index:2;";
    videoBox.append(videoHint, videoEl, videoX);
    const videoCap = document.createElement("div");
    videoCap.style.cssText = "font-size:11px;opacity:.85;padding:1px 2px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;display:none;";

    // ---- 九宫格 ----
    const grid = document.createElement("div");
    grid.style.cssText = "display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:6px;width:100%;";

    // ---- 增减格子按钮 ----
    const bar = document.createElement("div");
    bar.style.cssText = "display:flex;gap:6px;align-items:center;flex-wrap:wrap;";
    const btnAdd = document.createElement("button");
    btnAdd.textContent = "＋加一格";
    const btnDel = document.createElement("button");
    btnDel.textContent = "－减一格";
    const hint = document.createElement("span");
    hint.style.cssText = "font-size:11px;opacity:.65;";
    for (const b of [btnAdd, btnDel]) {
      b.style.cssText = "padding:3px 8px;font-size:12px;cursor:pointer;border-radius:4px;border:1px solid #555;background:#2a2a2a;color:#eee;";
    }
    bar.append(btnAdd, btnDel, hint);

    root.append(videoBox, videoCap, grid, bar);

    // ---- 分辨率 / 高宽比的尺寸预览行 ----
    const resCap = document.createElement("div");
    resCap.style.cssText = "font-size:11px;opacity:.85;padding:1px 2px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;";

    function computeResSize(resVal, ratioVal) {
      const m = /(\d+)/.exec(String(resVal || ""));
      const px = m ? parseInt(m[1], 10) : 480;
      const mm = /^\s*(\d+(?:\.\d+)?)\s*[:：]\s*(\d+(?:\.\d+)?)\s*$/.exec(String(ratioVal || "16:9"));
      const ratio = mm ? parseFloat(mm[1]) / Math.max(1e-6, parseFloat(mm[2])) : 16 / 9;
      let w, h;
      if (ratio >= 1) { h = px; w = px * ratio; } else { w = px; h = px / ratio; }
      const snap = (v) => Math.max(32, Math.round(v / 32) * 32);
      return { w: snap(w), h: snap(h) };
    }
    root.append(resCap);

    let fileInput = null;
    function pickFile(accept, cb) {
      if (!fileInput) {
        fileInput = document.createElement("input");
        fileInput.type = "file";
        fileInput.style.display = "none";
        document.body.append(fileInput);
      }
      fileInput.accept = accept;
      fileInput.onchange = () => {
        const f = fileInput.files?.[0];
        fileInput.value = "";
        if (f) cb(f);
      };
      fileInput.click();
    }

    async function uploadFile(file) {
      const body = new FormData();
      body.append("image", file);
      body.append("type", "input");
      const resp = await api.fetchApi("/upload/image", { method: "POST", body });
      if (!resp.ok) throw new Error("HTTP " + resp.status);
      const data = await resp.json();
      if (!data?.name) throw new Error("服务器未返回文件名");
      return data.subfolder ? data.subfolder + "/" + data.name : data.name;
    }

    function getWidget(name) {
      return (node.widgets || []).find((x) => x.name === name);
    }
    function setWidgetValue(w, v) {
      if (!w) return;
      w.value = v;
      try { w.callback?.(v); } catch (e) {}
      saveMedia();
    }

    // ---- 素材快照：写进 node.properties（必定随工作流保存与切换），
    //      切走工作流再切回、或前端配置时序异常时自动恢复素材 ----
    const MEDIA_PROPS = "__csr_media_v1";
    function saveMedia() {
      try {
        const data = { open: node.__csr.open, video: cleanName(getWidget("source_video")?.value ?? "") };
        for (const rec of cells) data["image_" + rec.i] = cleanName(getWidget("image_" + rec.i)?.value ?? "");
        node.properties[MEDIA_PROPS] = data;
      } catch (e) {}
    }
    function restoreMedia() {
      try {
        const data = node.properties?.[MEDIA_PROPS];
        if (!data) return;
        const vw = getWidget("source_video");
        if (vw && NONE.has(cleanName(vw.value)) && !NONE.has(String(data.video ?? ""))) {
          vw.value = String(data.video);
        }
        for (const rec of cells) {
          const w = getWidget("image_" + rec.i);
          if (w && NONE.has(cleanName(w.value)) && !NONE.has(String(data["image_" + rec.i] ?? ""))) {
            w.value = String(data["image_" + rec.i]);
          }
        }
      } catch (e) {}
    }
    function sceneIndex() {
      const m = /(\d+)/.exec(cleanName(getWidget("scene_slot")?.value || ""));
      return m ? Math.min(TOTAL_SLOTS, Math.max(1, parseInt(m[1], 10))) : 0;
    }
    function resize() {
      node.setSize?.(node.computeSize());
      app.graph?.setDirtyCanvas?.(true, true);
    }

    // ---- 参考视频规格显示：分辨率 ｜ 高宽比 ｜ 时长 ----
    function gcd2(a, b) { return b ? gcd2(b, a % b) : a; }
    function fmtRatio(w, h) {
      if (!w || !h) return "";
      const t = w / h;
      const commons = [[16, 9], [9, 16], [4, 3], [3, 4], [1, 1], [21, 9], [2, 1], [1, 2], [3, 2], [2, 3], [5, 4], [4, 5]];
      for (const [a, b] of commons) {
        if (Math.abs(t - a / b) / (a / b) < 0.02) return a + ":" + b;
      }
      const g = gcd2(w, h);
      const a = w / g, b = h / g;
      if (a <= 64 && b <= 64) return a + ":" + b;
      return "≈" + t.toFixed(2) + ":1";
    }
    function updateVideoMeta() {
      const vw = videoEl.videoWidth || 0;
      const vh = videoEl.videoHeight || 0;
      if (!vw || !vh) return false;
      const parts = ["原片规格：" + vw + " × " + vh, "高宽比 " + fmtRatio(vw, vh)];
      const dur = videoEl.duration;
      if (isFinite(dur) && dur > 0) parts.push("时长 " + dur.toFixed(1) + " 秒");
      videoCap.textContent = parts.join(" ｜ ");
      videoCap.style.display = "";
      return true;
    }
    videoEl.addEventListener("loadedmetadata", () => {
      if (updateVideoMeta()) resize();
    });

    const cells = [];
    for (let i = 1; i <= TOTAL_SLOTS; i++) {
      const cell = document.createElement("div");
      cell.style.cssText = "position:relative;border:1px dashed #5a6472;border-radius:6px;background:#14161a;cursor:pointer;overflow:hidden;display:flex;flex-direction:column;align-items:center;justify-content:center;min-height:88px;";
      const img = document.createElement("img");
      img.style.cssText = "width:100%;height:88px;object-fit:contain;background:#101114;display:none;";
      const cap = document.createElement("div");
      cap.style.cssText = "font-size:11px;opacity:.85;padding:2px 3px;text-align:center;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:100%;";
      const x = document.createElement("button");
      x.textContent = "✕";
      x.title = "删除这张图";
      x.style.cssText = "position:absolute;top:2px;right:2px;width:20px;height:20px;line-height:1;font-size:12px;border-radius:4px;border:1px solid #777;background:rgba(0,0,0,.55);color:#eee;cursor:pointer;display:none;z-index:2;";
      cell.append(img, cap, x);
      grid.append(cell);
      const rec = { i, cell, img, cap, x, last: "" };
      cells.push(rec);

      cell.addEventListener("click", (e) => {
        if (e.target === x) return;
        pickFile("image/*", async (f) => {
          try {
            const name = await uploadFile(f);
            setWidgetValue(getWidget("image_" + i), name);
            hint.textContent = "图像" + i + " 已上传";
            refresh();
            resize();
          } catch (err) {
            hint.textContent = "图像" + i + " 上传失败：" + err.message;
          }
        });
      });
      x.addEventListener("click", (e) => {
        e.preventDefault();
        e.stopPropagation();
        setWidgetValue(getWidget("image_" + i), "none");
        refresh();
        resize();
      });
    }

    // 参考视频：空态点击上传；有视频时点视频不弹窗（用 ✕ 删除）
    videoBox.addEventListener("click", (e) => {
      if (e.target === videoEl || videoEl.contains?.(e.target) || e.target === videoX) return;
      pickFile("video/*", async (f) => {
        try {
          const name = await uploadFile(f);
          setWidgetValue(getWidget("source_video"), name);
          hint.textContent = "参考视频已上传";
          refresh();
          resize();
        } catch (err) {
          hint.textContent = "参考视频上传失败：" + err.message;
        }
      });
    });
    videoX.addEventListener("click", (e) => {
      e.preventDefault();
      e.stopPropagation();
      setWidgetValue(getWidget("source_video"), "none");
      refresh();
      resize();
    });

    btnAdd.addEventListener("click", (e) => {
      e.preventDefault();
      e.stopPropagation();
      if (node.__csr.open >= TOTAL_SLOTS) {
        hint.textContent = "9 格已经全部展开";
        return;
      }
      node.__csr.open += 1;
      refresh();
      resize();
    });

    btnDel.addEventListener("click", (e) => {
      e.preventDefault();
      e.stopPropagation();
      const lastRec = cells[node.__csr.open - 1];
      if (lastRec && !NONE.has(cleanName(getWidget("image_" + lastRec.i)?.value ?? ""))) {
        hint.textContent = "图像" + lastRec.i + " 里还有图，先点 ✕ 删除再收起";
        return;
      }
      if (node.__csr.open <= 1) {
        hint.textContent = "至少保留一格";
        return;
      }
      node.__csr.open -= 1;
      refresh();
      resize();
    });

    // 「场景图槽位」「分辨率」「高宽比」改动时刷新九宫格标注 / 尺寸预览
    for (const name of ["scene_slot", "resolution", "aspect_ratio"]) {
      const w = getWidget(name);
      if (w) {
        const origCb = w.callback;
        w.callback = function (...args) {
          origCb?.apply(this, args);
          refresh();
          resize();
        };
      }
    }

    const widget = node.addDOMWidget("AICG3D_ref_grid", "preview", root, {
      serialize: false,
      hideOnZoom: false,
      getValue() {
        return "";
      },
    });

    function layoutHeight() {
      const hasV = !NONE.has(cleanName(getWidget("source_video")?.value ?? ""));
      const rows = Math.max(1, Math.ceil(node.__csr.open / 3));
      return 8 + (hasV ? 212 : 56) + rows * 120 + 50;
    }
    widget.computeSize = (width) => [width, layoutHeight()];

    function refresh() {
      hideBuiltInPreviews();
      // 分辨率：预设时隐藏宽/高；自定义时才显示
      const resVal = String(getWidget("resolution")?.value ?? "自定义");
      const isCustomRes = resVal === "自定义";
      const wW = getWidget("width"), hW = getWidget("height");
      if (wW) wW.hidden = !isCustomRes;
      if (hW) hW.hidden = !isCustomRes;
      if (isCustomRes) {
        const w = parseInt(getWidget("width")?.value ?? 0, 10) || 0;
        const h = parseInt(getWidget("height")?.value ?? 0, 10) || 0;
        resCap.textContent = w && h ? `分辨率：自定义 ｜ 当前 ${w} × ${h}（32 倍数会自动对齐）` : "分辨率：自定义（使用宽 / 高设置）";
      } else {
        const size = computeResSize(resVal, getWidget("aspect_ratio")?.value);
        resCap.textContent = `分辨率：${resVal} ｜ 高宽比 ${String(getWidget("aspect_ratio")?.value ?? "")} → ${size.w} × ${size.h}（已对齐 32 倍数）`;
      }
      // 已填图的格子自动展开
      for (const rec of cells) {
        const val = cleanName(getWidget("image_" + rec.i)?.value ?? "");
        if (!NONE.has(val) && rec.i > node.__csr.open) node.__csr.open = rec.i;
      }
      const si = sceneIndex();
      for (const rec of cells) {
        const val = cleanName(getWidget("image_" + rec.i)?.value ?? "");
        const filled = !NONE.has(val);
        const visible = rec.i <= node.__csr.open;
        rec.cell.style.display = visible ? "" : "none";
        if (!visible) continue;
        const isScene = rec.i === si;
        rec.cell.style.borderStyle = filled ? "solid" : "dashed";
        rec.cell.style.borderColor = isScene ? "#c98a3a" : filled ? "#3f7fd0" : "#5a6472";
        if (filled) {
          const url = viewUrl(val);
          if (rec.last !== url) {
            rec.img.style.display = "block";
            rec.img.src = url;
            rec.last = url;
          }
          rec.cap.textContent = slotLabel(rec.i, isScene) + " · " + val.split("/").pop();
          rec.x.style.display = "block";
        } else {
          rec.img.style.display = "none";
          rec.img.removeAttribute("src");
          rec.last = "";
          rec.cap.textContent = "＋ " + slotLabel(rec.i, isScene);
          rec.x.style.display = "none";
        }
      }
      const v = cleanName(getWidget("source_video")?.value ?? "");
      const hasV = !NONE.has(v);
      if (hasV) {
        const url = viewUrl(v);
        if (videoEl.dataset.src !== url) {
          videoEl.src = url;
          videoEl.dataset.src = url;
        }
        videoEl.style.display = "block";
        videoHint.style.display = "none";
        videoX.style.display = "block";
        videoBox.style.borderStyle = "solid";
        if (!updateVideoMeta()) videoCap.style.display = "none";
      } else {
        videoEl.style.display = "none";
        videoEl.removeAttribute("src");
        videoEl.dataset.src = "";
        videoHint.style.display = "";
        videoX.style.display = "none";
        videoBox.style.borderStyle = "dashed";
        videoCap.style.display = "none";
      }
      hint.textContent = `已展开 ${node.__csr.open}/${TOTAL_SLOTS} 格（场景槽位：${si ? "图像" + si : "无"}）`;
      saveMedia();
      node.setDirtyCanvas?.(true, true);
    }

    node.__csrRefresh = refresh;
    node.__csrHidePreviews = hideBuiltInPreviews;
    node.__csrInitSlots = () => {
      restoreMedia();                       // 先从属性快照找回丢失的素材值
      node.__csr.open = DEFAULT_OPEN;
      for (const rec of cells) {
        const val = cleanName(getWidget("image_" + rec.i)?.value ?? "");
        if (!NONE.has(val) && rec.i > node.__csr.open) node.__csr.open = rec.i;
      }
      refresh();
    };
    node.__csrInitSlots();
    } catch (err) {
      console.warn("[AICG3D-CSR] 节点②九宫格面板初始化失败（节点本身仍可用）：", err);
    }
  };

  const origConfigure = nodeType.prototype.onConfigure;
  nodeType.prototype.onConfigure = function () {
    origConfigure?.apply(this, arguments);
    // 切换工作流标签回来时的恢复兜底：配置后多次延迟重试（防止时序问题）
    const n = this;
    [30, 200, 600, 1200].forEach((t) => setTimeout(() => {
      try { n.__csrInitSlots?.(); } catch (e) {}
    }, t));
  };

  const origAfter = nodeType.prototype.onAfterConfigure;
  nodeType.prototype.onAfterConfigure = function () {
    origAfter?.apply(this, arguments);
    try {
      this.__csrHidePreviews?.();
      this.__csrInitSlots?.();
      const n = this;
      [60, 250, 800].forEach((t) => setTimeout(() => {
        try { n.__csrInitSlots?.(); } catch (e) {}
      }, t));
    } catch (e) {}
  };
}

// ---------------------------------------------------------------------------
// 节点③：替换模式状态行（切换模式即时反馈，不弹模板正文，节点高度固定）
// ---------------------------------------------------------------------------
function setupPromptStage(nodeType) {
  const origCreated = nodeType.prototype.onNodeCreated;

  nodeType.prototype.onNodeCreated = function () {
    origCreated?.apply(this, arguments);
    const node = this;
    if (typeof node.addDOMWidget !== "function") return;
    try {
      // 只保留一行紧凑状态（固定高度），不弹出模板正文，避免节点被撑长变形
      const root = document.createElement("div");
      root.style.cssText = "display:flex;flex-direction:column;width:100%;padding:1px 0;";
      const title = document.createElement("div");
      title.style.cssText = "font-size:11px;opacity:.8;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;";
      root.append(title);

      const widget = node.addDOMWidget("AICG3D_template_hint", "preview", root, {
        serialize: false,
        hideOnZoom: false,
        getValue() {
          return "";
        },
      });
      widget.computeSize = () => [0, 20];

      function getWidget(name) {
        return (node.widgets || []).find((x) => x.name === name);
      }
      function clean(v) {
        let s = String(v ?? "").trim();
        const c = s.indexOf(" [");
        if (c > 0) s = s.slice(0, c);
        return s;
      }
      function resize() {
        node.setSize?.(node.computeSize());
        app.graph?.setDirtyCanvas?.(true, true);
      }

      // 从上游节点②读取实际填的参考数量
      function mediaInfo() {
        try {
          const input = (node.inputs || []).find((i) => i.name === "bundle");
          if (!input || input.link == null) return null;
          const up = app.graph?.getNodeById?.(app.graph.links[input.link]?.origin_id);
          if (!up || up.type !== "AICG3DMediaStage") return null;
          const wval = (n) => {
            const w = (up.widgets || []).find((x) => x.name === n);
            return w ? clean(w.value) : "none";
          };
          const NONE = new Set(["", "none", "无"]);
          let sceneIdx = 0;
          const m = /(\d+)/.exec(wval("scene_slot"));
          if (m) sceneIdx = Math.min(9, Math.max(1, parseInt(m[1], 10)));
          let charCount = 0, sceneCount = 0;
          for (let i = 1; i <= 9; i++) {
            if (NONE.has(wval("image_" + i))) continue;
            if (i === sceneIdx) sceneCount++;
            else charCount++;
          }
          const hasVideo = !NONE.has(wval("source_video"));
          return { hasVideo, charCount, sceneCount };
        } catch (e) {
          return null;
        }
      }

      function refresh() {
        const mode = String(getWidget("mode")?.value ?? "换人+换场景");
        const pm = String(getWidget("prompt_mode")?.value ?? "自动模板(推荐)");
        const isAuto = pm.includes("自动模板");
        // 「自定义提示词」只在自定义方式下有效，其余时候隐藏避免误导
        const promptW = getWidget("prompt");
        if (promptW) {
          promptW.hidden = !isAuto;
          // 新 API 的多行文本 widget 对 hidden 标记不生效，追加 DOM 级隐藏兜底
          try {
            const el = promptW.inputEl || promptW.element || (promptW.widget && (promptW.widget.inputEl || promptW.widget.element));
            if (el && el.style) el.style.display = isAuto ? "" : "none";
          } catch (e) { /* 忽略，不影响其他功能 */ }
        }

        if (!isAuto) {
          title.textContent = "提示词：使用下方「自定义提示词」原文 + 「补充提示词」（当前模式：" + mode + "）";
          resize();
          return;
        }
        const info = mediaInfo();
        if (!info) {
          title.textContent = "自动模板：" + mode + "（未连到节点②，运行时按实际参考数量自动拼英文提示词）";
        } else {
          title.textContent = "自动模板：" + mode + " ｜ 角色/物品 " + info.charCount + " 张 + 场景 " +
            info.sceneCount + " 张" + (info.hasVideo ? " + 参考视频" : "（无参考视频）");
        }
        resize();
      }

      for (const name of ["mode", "prompt_mode"]) {
        const w = getWidget(name);
        if (w) {
          const orig = w.callback;
          w.callback = function (...args) {
            orig?.apply(this, args);
            refresh();
          };
        }
      }

      node.__csrPromptRefresh = refresh;
      refresh();
    } catch (err) {
      console.warn("[AICG3D-CSR] 节点③模板提示初始化失败（节点本身仍可用）：", err);
    }
  };

  const origAfter = nodeType.prototype.onAfterConfigure;
  nodeType.prototype.onAfterConfigure = function () {
    origAfter?.apply(this, arguments);
    try {
      this.__csrPromptRefresh?.();
    } catch (e) {}
  };
  // 载入/切换工作流后 widgets 与连线恢复晚于 onNodeCreated，
  // 不重试刷新的话状态行会停留在默认值（显示"换人+换场景（未连到节点②）"误导用户）
  const origConfigure3 = nodeType.prototype.onConfigure;
  nodeType.prototype.onConfigure = function () {
    origConfigure3?.apply(this, arguments);
    const n = this;
    [30, 200, 600, 1200].forEach((t) => setTimeout(() => {
      try { n.__csrPromptRefresh?.(); } catch (e) {}
    }, t));
  };
}

// ---------------------------------------------------------------------------
// 节点③④：进度条 + 剩余时间
// ---------------------------------------------------------------------------
const liveNodes = new Map(); // node -> {root, fill, text, label}
const mediaNodes = new Set(); // 节点②实例：执行前再兜底恢复一次素材面板
let execNode = null;
const states = new Map(); // nodeId(string) -> {value, max, state, t0, v0, lastAt}

function stateFor(node) {
  const key = String(node.id);
  let st = states.get(key);
  if (!st && execNode != null && String(execNode) === key) {
    st = { value: 0, max: 1, state: "running", t0: performance.now(), v0: 0 };
    states.set(key, st);
  }
  return st;
}

function paint(node, entry) {
  const st = stateFor(node);
  if (!st) {
    entry.fill.style.width = "0%";
    entry.text.textContent = entry.label + "：等待运行";
    entry.root.style.opacity = "0.6";
    return;
  }
  const max = Math.max(1e-6, Number(st.max) || 1);
  const value = Math.max(0, Number(st.value) || 0);
  const pct = Math.max(0, Math.min(100, (value / max) * 100));
  entry.fill.style.width = pct.toFixed(1) + "%";
  entry.root.style.opacity = st.state === "finished" ? "0.75" : "1";

  const now = performance.now();
  if (st.t0 == null) {
    st.t0 = now;
    st.v0 = value;
  }
  const elapsed = (now - st.t0) / 1000;
  const done = Math.max(1e-6, value - st.v0);
  let eta = "";
  if (st.state === "finished") {
    return (entry.text.textContent = entry.label + "：已完成 ｜ 用时 " + fmtSec(elapsed) + " ｜ 100%");
  }
  if (value > st.v0 + 1e-6) {
    const rate = done / elapsed;
    eta = " ｜ 预计还需 " + fmtSec(Math.max(0, (max - value) / rate));
  } else if (elapsed > 2) {
    eta = " ｜ 正在准备（载入模型 / 编码参考）…";
  }
  const phase = entry.node === SYNTH_NODE ? (pct >= 94 ? "解码合成" : pct >= 3 ? "采样中" : "准备中") : entry.phase || "";
  entry.text.textContent = `${entry.label}：${phase ? phase + " ｜ " : ""}${pct.toFixed(0)}% ｜ 已用 ${fmtSec(elapsed)}${eta}`;
}

const SYNTH_NODE = SYNTH;

function addProgress(nodeType, label, phaseKind, withPreview) {
  const origCreated = nodeType.prototype.onNodeCreated;
  nodeType.prototype.onNodeCreated = function () {
    origCreated?.apply(this, arguments);
    const node = this;
    if (typeof node.addDOMWidget !== "function") return;
    try {
    const root = document.createElement("div");
    root.style.cssText = "display:flex;flex-direction:column;gap:3px;width:100%;padding:3px 0;";
    // 视频式实时预览区（仅节点④）：单张大画面循环播放 + 步数角标
    const previewWrap = document.createElement("div");
    previewWrap.style.cssText = "display:none;position:relative;width:100%;line-height:0;";
    const img = document.createElement("img");
    img.style.cssText = "display:block;width:100%;height:auto;border-radius:6px;border:1px solid #3a3f47;background:#111;";
    const badge = document.createElement("span");
    badge.style.cssText = "position:absolute;left:8px;top:8px;background:rgba(10,12,16,.72);color:#dfe7f3;font-size:10px;padding:2px 8px;border-radius:999px;line-height:1.4;";
    previewWrap.append(img, badge);
    const bar = document.createElement("div");
    bar.style.cssText = "height:9px;border-radius:5px;background:#24262b;border:1px solid #45484f;overflow:hidden;";
    const fill = document.createElement("div");
    fill.style.cssText = "height:100%;width:0%;background:linear-gradient(90deg,#3f7fd0,#5ec37f);transition:width .25s;";
    bar.append(fill);
    const text = document.createElement("div");
    text.style.cssText = "font-size:11px;line-height:1.25;opacity:.9;white-space:normal;";
    text.textContent = label + "：等待运行";
    const entry = {
      root, fill, text, label, node: node.constructor?.type ?? phaseKind, phase: phaseKind,
      imgWrap: previewWrap, img, badge, frames: [], frameIdx: 0, cycleTimer: null,
      lastDims: { w: 384, h: 216 },
    };
    root.append(...(withPreview ? [previewWrap] : []), bar, text);

    const widget = node.addDOMWidget("AICG3D_progress", "preview", root, {
      serialize: false,
      hideOnZoom: false,
      getValue() {
        return "";
      },
    });
    widget.computeSize = (width) => {
      if (withPreview && entry.imgWrap.style.display !== "none") {
        const d = entry.lastDims || { w: 384, h: 216 };
        return [width, Math.max(120, Math.round(width * (d.h / Math.max(1, d.w))) + 52)];
      }
      return [width, 40];
    };

    liveNodes.set(node, entry);
    node.__csrEntry = entry;
    paint(node, entry);

    const origRemoved = node.onRemoved;
    node.onRemoved = function () {
      if (this.__csrEntry?.cycleTimer) clearInterval(this.__csrEntry.cycleTimer);
      liveNodes.delete(this);
      origRemoved?.apply(this, arguments);
    };
    } catch (err) {
      console.warn("[AICG3D-CSR] 节点进度条初始化失败（节点本身仍可用）：", err);
    }
  };
}

function bindProgress() {
  api.addEventListener("executing", (e) => {
    execNode = e.detail ?? null;
    if (execNode != null) {
      const key = String(execNode);
      if (!states.has(key)) states.set(key, { value: 0, max: 1, state: "running", t0: performance.now(), v0: 0 });
      // 新一次执行开始：清掉上一轮的预览帧，等新帧到达再展开
      for (const [, entry] of liveNodes) {
        if (entry.cycleTimer) { clearInterval(entry.cycleTimer); entry.cycleTimer = null; }
        entry.frames = [];
        if (entry.imgWrap) entry.imgWrap.style.display = "none";
      }
    }
    for (const [node, entry] of liveNodes) {
      paint(node, entry);
      node.__csrPromptRefresh?.();   // 排队/执行前把节点③的模板预览刷新到最新
    }
    for (const n of mediaNodes) {
      try { n.__csrInitSlots?.(); } catch (e) {}   // 执行前兜底恢复节点②素材面板
    }
  });

  api.addEventListener("progress_state", (e) => {
    const nodes = e.detail?.nodes || {};
    for (const id in nodes) {
      const s = nodes[id];
      const key = String(s.node_id || s.real_node_id || id);
      const prev = states.get(key);
      if (!prev || prev.state !== s.state || s.state === "running") {
        states.set(key, {
          value: s.value,
          max: s.max,
          state: s.state,
          t0: prev && prev.state === "running" ? prev.t0 : performance.now(),
          v0: prev && prev.state === "running" ? prev.v0 : s.value,
        });
      } else {
        prev.value = s.value;
        prev.max = s.max;
      }
    }
    for (const [node, entry] of liveNodes) paint(node, entry);
  });

  api.addEventListener("progress", (e) => {
    const d = e.detail || {};
    const key = d.node != null ? String(d.node) : execNode != null ? String(execNode) : null;
    if (!key) return;
    const prev = states.get(key);
    states.set(key, {
      value: d.value ?? prev?.value ?? 0,
      max: d.max ?? prev?.max ?? 1,
      state: "running",
      t0: prev && prev.state === "running" ? prev.t0 : performance.now(),
      v0: prev && prev.state === "running" ? prev.v0 : d.value ?? 0,
    });
    for (const [node, entry] of liveNodes) paint(node, entry);
  });

  // 视频式实时预览：后端推 csr_preview 事件（一小段 JPEG 帧循环播放）
  api.addEventListener("csr_preview", (e) => {
    const d = e.detail || {};
    const key = d.node != null ? String(d.node) : null;
    if (!key || !Array.isArray(d.frames) || !d.frames.length) return;
    for (const [node, entry] of liveNodes) {
      if (String(node.id) !== key || !entry.img) continue;
      entry.frames = d.frames;
      entry.frameIdx = 0;
      entry.lastDims = { w: Number(d.w) || 384, h: Number(d.h) || 216 };
      entry.imgWrap.style.display = "block";
      entry.img.src = "data:image/jpeg;base64," + entry.frames[0];
      entry.badge.textContent = d.total
        ? `实时预览 · 第 ${d.step}/${d.total} 步 · ${entry.frames.length} 帧循环`
        : "实时预览";
      if (!entry.cycleTimer) {
        entry.cycleTimer = setInterval(() => {
          const fr = entry.frames || [];
          if (fr.length > 1) {
            entry.frameIdx = (entry.frameIdx + 1) % fr.length;
            entry.img.src = "data:image/jpeg;base64," + fr[entry.frameIdx];
          }
        }, 160);
      }
      try { app.graph.setDirtyCanvas(true, true); } catch (err) {}
    }
  });

  api.addEventListener("execution_error", () => {
    for (const [node, entry] of liveNodes) {
      const st = stateFor(node);
      if (st && st.state !== "finished") entry.text.textContent = entry.label + "：运行中断";
    }
  });

  api.addEventListener("execution_success", () => {
    for (const [node, entry] of liveNodes) {
      if (entry.cycleTimer) { clearInterval(entry.cycleTimer); entry.cycleTimer = null; }
      const st = stateFor(node);
      if (st) {
        st.state = "finished";
        st.value = st.max;
        paint(node, entry);
      }
    }
  });

  // 每秒刷一次剩余时间
  setInterval(() => {
    if (liveNodes.size) for (const [node, entry] of liveNodes) paint(node, entry);
  }, 1000);
}

function setupSynthStage(nodeType) {
  const origCreated = nodeType.prototype.onNodeCreated;
  nodeType.prototype.onNodeCreated = function () {
    origCreated?.apply(this, arguments);
    const node = this;
    const find = (n) => (node.widgets || []).find((w) => w.name === n);
    const en = find("rvsr_enable");
    if (!en) return;
    const extras = ["rvsr_model", "rvsr_vae", "rvsr_detail"].map(find).filter(Boolean);
    let resizing = false;
    function apply() {
      const v = en.value;
      const on = v === true || v === 1 || String(v).toLowerCase() === "true";
      for (const w of extras) w.hidden = !on;
      if (resizing) return;
      resizing = true;
      requestAnimationFrame(() => {
        resizing = false;
        try {
          node.setSize?.(node.computeSize());
          app.graph?.setDirtyCanvas?.(true, true);
        } catch (e) { /* 忽略 */ }
      });
    }
    const origCb = en.callback;
    en.callback = function (...args) {
      origCb?.apply(this, args);
      apply();
    };
    const origConfigure = node.onConfigure;
    node.onConfigure = function (...args) {
      origConfigure?.apply(this, args);
      apply();
    };
    apply();
  };
}

// ---------------------------------------------------------------------------
// 节点①：LoRA 加载区面板（老工作流样式：每行 = 下拉框 + 强度框 + 圆形开关）
// 原生的 4 组「LoRA / 强度 / 启用」控件全部隐藏，仅作为数据载体；
// 面板里点圆形开关只停用 LoRA（配置保留，随时可再打开），强度框横向一排放完。
// ---------------------------------------------------------------------------
const MODEL = "AICG3DModelStage";
const LORA_COUNT = 4;
const MODEL_STYLE_ID = "aicg3d-csr-model-stage-style";
const MODEL_CSS = `
.csr1-lora { display:flex; flex-direction:column; gap:6px; width:100%; padding:6px 2px; color:#dfe7f3; font-size:11px; }
.csr1-head { display:flex; align-items:center; gap:7px; }
.csr1-head strong { font-size:12px; color:#edf3fc; font-weight:600; }
.csr1-tag { margin-left:auto; color:#8ea3c2; font-size:10px; }
.csr1-rows { display:flex; flex-direction:column; gap:5px; }
.csr1-row { display:grid; grid-template-columns:16px minmax(0,1fr) 64px 22px; gap:6px; align-items:center; }
.csr1-num { color:#8ea3c2; font-size:10px; text-align:center; }
.csr1-sel, .csr1-str { height:26px; border:1px solid #3e4a5f; border-radius:5px; background:#171c24; color:#e5edf8; font-size:11px; padding:0 6px; min-width:0; width:100%; box-sizing:border-box; }
.csr1-str { text-align:right; }
.csr1-sel:focus, .csr1-str:focus { outline:none; border-color:#628dd0; }
.csr1-tog { width:22px; height:22px; border-radius:50%; border:1px solid #435066; background:#242b36; cursor:pointer; padding:0; font-size:10px; line-height:1; color:#d8e2f0; }
.csr1-tog.on { border-color:#4e8c6f; background:#2e5745; }
.csr1-note { color:#8393ab; font-size:10px; }
`;

function setupModelStage(nodeType) {
  const origCreated = nodeType.prototype.onNodeCreated;
  nodeType.prototype.onNodeCreated = function () {
    origCreated?.apply(this, arguments);
    const node = this;
    if (typeof node.addDOMWidget !== "function" || node.__csrLoraSync) return;

    const find = (n) => (node.widgets || []).find((w) => w.name === n);
    const recs = [];
    for (let i = 1; i <= LORA_COUNT; i++) {
      const rec = {
        i,
        name: find("lora_" + i),
        strength: find("lora_" + i + "_strength"),
        enabled: find("lora_" + i + "_enabled"),
      };
      if (!rec.name || !rec.enabled) return;   // 旧画布上的节点没有新字段，保持原样
      recs.push(rec);
    }
    for (const rec of recs) for (const w of [rec.name, rec.strength, rec.enabled]) w.hidden = true;

    if (!document.getElementById(MODEL_STYLE_ID)) {
      const tag = document.createElement("style");
      tag.id = MODEL_STYLE_ID;
      tag.textContent = MODEL_CSS;
      document.head.append(tag);
    }

    const boolOf = (v) => v === true || v === 1 || String(v).toLowerCase() === "true";
    const setVal = (w, v) => {
      if (!w) return;
      w.value = v;
      try { w.callback?.(v); } catch (e) {}
      node.setDirtyCanvas?.(true, true);
    };
    const loraOptions = () => {
      let vals = recs[0]?.name?.options?.values;
      try { if (typeof vals === "function") vals = vals(); } catch (e) { vals = null; }
      return Array.isArray(vals) ? vals.filter((v) => v != null && String(v) !== "none") : [];
    };

    const root = document.createElement("div");
    root.className = "csr1-lora";
    const head = document.createElement("div");
    head.className = "csr1-head";
    head.append(Object.assign(document.createElement("strong"), { textContent: "LoRA 加载区" }));
    head.append(Object.assign(document.createElement("span"), { className: "csr1-tag", textContent: "圆形开关 = 启用 / 停用" }));
    root.append(head);

    const rowsBox = document.createElement("div");
    rowsBox.className = "csr1-rows";
    root.append(rowsBox);

    const rows = [];
    for (const rec of recs) {
      const row = document.createElement("div");
      row.className = "csr1-row";
      const num = document.createElement("span");
      num.className = "csr1-num";
      num.textContent = String(rec.i);
      const sel = document.createElement("select");
      sel.className = "csr1-sel";
      const str = document.createElement("input");
      str.className = "csr1-str";
      str.type = "number";
      str.min = "-10";
      str.max = "10";
      str.step = "0.05";
      const tog = document.createElement("button");
      tog.className = "csr1-tog";
      tog.type = "button";
      tog.textContent = "✓";
      row.append(num, sel, str, tog);
      rowsBox.append(row);

      const isEnabled = () => boolOf(rec.enabled.value);
      const sync = () => {
        const cur = String(rec.name.value ?? "none");
        const list = ["none", ...loraOptions()];
        if (cur !== "none" && !list.includes(cur)) list.push(cur);
        sel.replaceChildren();
        for (const item of list) {
          const opt = document.createElement("option");
          opt.value = item;
          opt.textContent = item === "none" ? "（不使用）" : item;
          sel.append(opt);
        }
        sel.value = cur;
        str.value = Number(rec.strength?.value ?? 1).toFixed(2);
        const on = isEnabled() && cur !== "none";
        tog.classList.toggle("on", on);
        tog.title = on ? "已启用，点击停用（配置保留）" : "已停用，点击启用";
        str.disabled = !on;
      };
      sel.onchange = () => {
        const v = sel.value || "none";
        setVal(rec.name, v);
        setVal(rec.enabled, v !== "none");
        sync();
      };
      str.onchange = () => setVal(rec.strength, Number(str.value) || 0);
      tog.onclick = () => {
        if (String(rec.name.value ?? "none") === "none") { sel.focus(); return; }
        setVal(rec.enabled, !isEnabled());
        sync();
      };
      rows.push({ rec, sel, str, tog, sync });
    }

    const note = document.createElement("div");
    note.className = "csr1-note";
    note.textContent = "圆形开关只临时停用 LoRA，选中的文件与强度都会保留；想彻底卸载就把下拉框改回（不使用）。";
    root.append(note);

    root.onpointerdown = root.onmousedown = root.ontouchstart = (e) => e.stopPropagation();
    node.addDOMWidget("AICG3D_lora_panel", "preview", root, {
      serialize: false,
      hideOnZoom: false,
    });
    node.__csrLoraSync = () => { try { for (const r of rows) r.sync(); } catch (e) {} };
    node.__csrLoraSync();
  };

  const origAfterConfigure = nodeType.prototype.onAfterConfigure;
  nodeType.prototype.onAfterConfigure = function (...args) {
    const result = origAfterConfigure?.apply(this, args);
    setTimeout(() => this.__csrLoraSync?.(), 0);
    return result;
  };
}

app.registerExtension({
  name: "AICG3D.CSR.OneWire",
  async beforeRegisterNodeDef(nodeType, nodeData) {
    const name = nodeData?.name;
    try {
      if (name === MEDIA) setupMediaStage(nodeType);
      else if (name === MODEL) setupModelStage(nodeType);
      else if (name === PROMPT) {
        addProgress(nodeType, "③ 参考绑定与编码", "编码中");
        setupPromptStage(nodeType);
      } else if (name === SYNTH) {
        addProgress(nodeType, "④ 采样与合成", "准备中", true);
        setupSynthStage(nodeType);
      }
    } catch (e) {
      console.warn("[AICG3D-CSR] 该节点的界面增强初始化失败（节点本身仍可用）：", name, e);
    }
  },
  async setup() {
    try {
      bindProgress();
    } catch (e) {
      console.warn("[AICG3D-CSR] 进度绑定失败", e);
    }
  },
});
