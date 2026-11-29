/* hdmi-capture 网页控制。不依赖任何库：每秒请求一次 /api/status，把结果显示出来。 */
(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const STORAGE_KEY = "hdmi-capture.settings.v1";
  const TOKEN_KEY = "hdmi-capture.token";
  const POLL_MS = 1000;
  const FILES_MS = 15000;
  const LOG_MAX = 500;
  const TAGS = { record: "录制", capture: "采集", stream: "推流", web: "网页" };

  // ---------------------------------------------------------------- 口令

  function safeGet(key) {
    try { return sessionStorage.getItem(key); } catch (e) { return null; }
  }
  const params = new URLSearchParams(location.search);
  const tokenInUrl = params.get("token");
  if (tokenInUrl) {
    try { sessionStorage.setItem(TOKEN_KEY, tokenInUrl); } catch (e) { /* 隐私模式：这次能用就行 */ }
  }
  const token = tokenInUrl || safeGet(TOKEN_KEY) || "";

  function api(path, body) {
    const headers = {};
    if (body !== undefined) headers["Content-Type"] = "application/json";
    if (token) headers.Authorization = "Bearer " + token;
    let request = fetch(path, {
      method: body === undefined ? "GET" : "POST",
      headers,
      body: body === undefined ? undefined : JSON.stringify(body || {}),
      cache: "no-store",
    });
    return request
      .catch(() => { throw new Error("连不上板子的网页服务"); })
      .then(async (response) => {
        let data = {};
        try { data = await response.json(); } catch (e) { /* 没有内容 */ }
        if (!response.ok) throw new Error(data.error || `请求失败（${response.status}）`);
        return data;
      });
  }

  // 下载是 <a> 标签，带不了自定义头：口令放在地址里。
  function withToken(path) {
    return token ? path + (path.includes("?") ? "&" : "?") + "token=" + encodeURIComponent(token) : path;
  }

  // ---------------------------------------------------------------- 小工具

  function el(tag, attrs = {}, ...children) {
    const node = document.createElement(tag);
    for (const [key, value] of Object.entries(attrs)) {
      if (value === undefined || value === null || value === false) continue;
      if (key === "class") node.className = value;
      else if (key === "text") node.textContent = value;
      else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
      else if (key in node) node[key] = value;
      else node.setAttribute(key, value);
    }
    for (const child of children.flat(4)) {
      if (child === undefined || child === null || child === false) continue;
      node.append(child.nodeType ? child : document.createTextNode(String(child)));
    }
    return node;
  }

  function fmtBytes(n) {
    if (n === null || n === undefined || Number.isNaN(n)) return "—";
    if (n < 1024) return `${n} B`;
    const units = ["KB", "MB", "GB", "TB"];
    let value = n / 1024, i = 0;
    while (value >= 1024 && i < units.length - 1) { value /= 1024; i += 1; }
    return `${value >= 100 ? value.toFixed(0) : value.toFixed(1)} ${units[i]}`;
  }

  function fmtClock(seconds) {
    if (seconds === null || seconds === undefined || Number.isNaN(seconds) || seconds < 0) return "--:--";
    const total = Math.floor(seconds);
    const h = Math.floor(total / 3600), m = Math.floor((total % 3600) / 60), s = total % 60;
    const mm = String(m).padStart(2, "0"), ss = String(s).padStart(2, "0");
    return h ? `${h}:${mm}:${ss}` : `${m}:${ss}`;
  }

  function fmtDate(epoch) {
    const d = new Date(epoch * 1000);
    const pad = (n) => String(n).padStart(2, "0");
    const now = new Date();
    const sameDay = d.toDateString() === now.toDateString();
  return sameDay
      ? `今天 ${pad(d.getHours())}:${pad(d.getMinutes())}`
      : `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
  }

  function fmtFps(fps) {
    return Number.isInteger(fps) ? String(fps) : Number(fps).toFixed(2);
  }

  let toastTimer = null;
  function toast(message, kind = "") {
    const box = $("toast");
    box.textContent = message;
    box.className = "toast " + kind;
    box.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { box.hidden = true; }, kind === "err" ? 6000 : 2500);
  }

  async function copyAddress(address) {
    const text = address.textContent;
    if (!text) return;
    const copied = () => toast("已复制：" + text);
    if (navigator.clipboard && navigator.clipboard.writeText) {
      try {
        await navigator.clipboard.writeText(text);
        return copied();
      } catch (e) { /* 写入被拒绝，试用选区复制 */ }
    }

    // 局域网 HTTP 没有 Clipboard API，选中页面上的地址后复制。
    if (address.textContent !== text) return;
    const selection = document.getSelection();
    const range = document.createRange();
    range.selectNodeContents(address);
    selection.removeAllRanges();
    selection.addRange(range);
    try {
      if (document.execCommand("copy")) {
        selection.removeAllRanges();
        return copied();
      }
    } catch (e) { /* 保留选区，方便手动复制 */ }
    toast("自动复制失败，请手动复制选中的地址", "err");
  }

  function setBadge(node, kind, text) {
    node.className = "badge " + kind;
    node.textContent = text;
  }

  function tile(label, value, sub = "") {
    return el("div", { class: "tile" },
      el("div", { class: "tile-label", text: label }),
      el("div", { class: "tile-value", text: value }),
      sub ? el("div", { class: "tile-sub", text: sub, title: sub }) : null);
  }

  function fileName(path) {
    return path.slice(path.lastIndexOf("/") + 1);
  }

  function codecName(encoder) {
    return encoder && encoder.includes("265") ? "H.265" : "H.264";
  }

  // ---------------------------------------------------------------- 录制参数

  const FIELDS = { out_dir: "fOutDir", prefix: "fPrefix", container: "fContainer", video: "fVideo",
    bitrate: "fBitrate", duration: "fDuration", segment_min: "fSegment" };
  const DEFAULTS = { out_dir: "", prefix: "capture", container: "mp4", video: "h264", audio: true,
    bitrate: null, duration: null, segment_min: null };
  let settings = { ...DEFAULTS };
  try { settings = { ...DEFAULTS, ...JSON.parse(localStorage.getItem(STORAGE_KEY) || "{}") }; } catch (e) { /* 用默认值 */ }

  function readForm() {
    const out = {
      out_dir: $(FIELDS.out_dir).value,
      prefix: $(FIELDS.prefix).value.trim(),
      container: $(FIELDS.container).value,
      video: $(FIELDS.video).value,
      audio: $("fAudio").value === "1",
    };
    for (const key of ["bitrate", "duration", "segment_min"]) {
      const raw = $(FIELDS[key]).value.trim();
      out[key] = raw === "" ? null : Number(raw);
    }
    return out;
  }

  function writeForm(values) {
    const dirs = $(FIELDS.out_dir);
    if (values.out_dir && [...dirs.options].some((o) => o.value === values.out_dir)) dirs.value = values.out_dir;
    $(FIELDS.prefix).value = values.prefix ?? DEFAULTS.prefix;
    $(FIELDS.container).value = values.container || DEFAULTS.container;
    $(FIELDS.video).value = values.video || DEFAULTS.video;
    $("fAudio").value = values.audio === false ? "0" : "1";
    for (const key of ["bitrate", "duration", "segment_min"]) $(FIELDS[key]).value = values[key] == null ? "" : values[key];
    updateSummary();
  }

  function saveSettings() {
    try { localStorage.setItem(STORAGE_KEY, JSON.stringify(readForm())); } catch (e) { /* 存不了就算了 */ }
  }

  function updateSummary() {
    const v = readForm();
    const parts = [v.container.toUpperCase(), v.video === "hevc" ? "H.265" : "H.264", v.audio ? "带音频" : "只录画面",
      `前缀 ${v.prefix || "capture"}`];
    if (v.duration != null) parts.push(`${v.duration} 秒`);
    if (v.segment_min != null) parts.push(`每 ${v.segment_min} 分钟一段`);
    if (v.bitrate != null) parts.push(`${v.bitrate} Mbps`);
    $("settingsSummary").textContent = "录制参数 · " + parts.join(" · ");
  }

  // ---------------------------------------------------------------- 状态

  const state = { since: 0, status: null, receivedAt: 0, filesAt: 0, filesLoaded: false, filesProblem: false, lastPhase: null, offline: false };

  async function poll() {
    try {
      const s = await api("/api/status?since=" + state.since);
      if (s.logs.length) state.since = s.logs[s.logs.length - 1][0];
      state.receivedAt = Date.now();
      state.status = s;
      if (state.offline) setOffline(false);
      try {
        render(s);
      } catch (e) {                 // 显示出错不等于连不上：分开报告，免得把人引向错误的方向
        console.error(e);
        toast(`页面显示出了点问题：${e.message}`, "err");
      }
    } catch (e) {
      const message = friendly(e);
      if (!state.offline) toast(message, "err");
      setOffline(true, message);
    } finally {
      setTimeout(poll, POLL_MS);
    }
  }

  function friendly(error) {
    // 接口拒绝时带回的中文说明；口令不对时顺带说一下怎么带口令。
    return /口令/.test(error.message) ? "口令不对：在网页地址后面加上 ?token=口令 再打开" : error.message;
  }

  function setOffline(offline, message = "") {
    state.offline = offline;
    $("dot").classList.toggle("off", offline);
    for (const id of ["btnStart", "btnStop", "btnForce", "btnStreamOn", "btnStreamOff"]) {
      $(id).disabled = offline;
    }
    if (offline) {
      setBadge($("recBadge"), "bad", "连不上");
      $("recHint").textContent = message || "正在重试…";
    }
  }

  function render(s) {
    $("host").textContent = location.host;
    $("temp").textContent = s.temp_c === null || s.temp_c === undefined ? "" : `SoC ${Math.round(s.temp_c)}°C`;
    renderAlerts(s.alerts);
    renderRecord(s);
    renderSignal(s);
    renderStream(s);
    renderDirs(s);
    renderLogs(s.logs);
    // 录制结束后目录里多了文件，刷新一下列表。
    if (state.lastPhase && state.lastPhase !== "idle" && s.record.phase === "idle") refreshFiles();
    state.lastPhase = s.record.phase;
  }

  function renderAlerts(alerts) {
    const box = $("alerts");
    const items = (alerts || []).map((text) => el("div", { class: "alert", text }));
    box.hidden = items.length === 0;
    box.replaceChildren(...items);
  }

  function renderRecord(s) {
    const r = s.record;
    const seg = r.segment && !r.segment.closed ? r.segment : null;
    const last = s.last;
    const badge = $("recBadge"), hint = $("recHint"), stats = $("recStats");
    const start = $("btnStart"), stop = $("btnStop"), force = $("btnForce");
    let kind = "idle", text = "未录制", note;

    if (r.phase === "adopting") {
      kind = "warn"; text = "正在收尾上次的录制";
      note = "上一个网页服务留下的录制进程还在收尾，结束后就能开始。";
    } else if (r.phase === "starting") {
      kind = "warn"; text = "正在启动…";
      note = "录制进程刚起来，稍等。";
    } else if (r.phase === "waiting") {
      const c = r.candidate;
      kind = "warn";
      if (c) {
        text = "检测到信号";
        note = `${c.width}×${c.height}p${fmtFps(c.fps)}，${c.audio ? `有音频 ${c.audio_rate} Hz` : "没有音频"}。等信号稳定（最多 3 秒）后自动开录。`;
      } else {
        text = "等待信号";
        note = `等待信号：${r.waiting || "还没有可录制的信号"}。信号来了会自动开始。`;
      }
    } else if (r.phase === "recording") {
      kind = "rec"; text = "录制中";
      note = seg && seg.audio ? "这一段带音频。" : "这一段只有画面。";
      if (r.audio_broken) note += " 这个信号源的音频没法正常录，已经改成只录视频。";
    } else if (r.phase === "finalizing") {
      kind = "warn"; text = "收尾中";
      note = r.stop_requested
        ? "正在把手里剩下的画面写进文件。HDMI 信号不在的话，要等信号回来才关得掉。"
        : "信号断了，正在收尾这一段；信号回来后会自动开一个新文件。";
    } else if (last) {
      note = `上一次：${last.text}（${fmtDate(last.ended_at)}）`;
      if (last.exit_code !== 0) kind = "bad";
    } else {
      note = "点「开始录制」。没接信号时会一直等，信号稳定后自动开录。";
    }
    // 选中的输出目录现在用不了（比如移动硬盘没挂载）：点开始也会被拒绝，先在这里说清楚。
    const unavailable = r.phase === "idle" && s.dir_problems ? s.dir_problems[$("fOutDir").value] : null;
    if (unavailable) {
      kind = "bad";
      note = `选中的输出目录现在不可用：${unavailable}。换一个目录，或者把盘插好再点开始。`;
    }
    setBadge(badge, kind, text);
    hint.textContent = note || "";

    // starting：进程刚起、还没报状态。waiting / recording / finalizing：已经有这一段的信息了。
    const busy = ["starting", "waiting", "recording", "finalizing"].includes(r.phase);
    const active = busy && r.phase !== "starting";
    stats.hidden = !active;
    if (active) {
      const dir = (r.args && r.args.out_dir) || $(FIELDS.out_dir).value;
      const free = s.free_gb[dir];
      const tiles = [];
      if (seg) {
        const fps = seg.elapsed_s > 0 ? seg.frames_out / seg.elapsed_s : 0;
        tiles.push(tile("信号", `${seg.width}×${seg.height}`, `${fmtFps(seg.fps)} fps · ${codecName(seg.encoder)}`));
        tiles.push(tile("帧率", `${fps.toFixed(1)} fps`, `编码 ${seg.frames_out} · 采集 ${seg.frames_in}`));
        tiles.push(tile("大小", fmtBytes(seg.file_bytes ?? seg.bytes), fileName(seg.output)));
        tiles.push(tile("音频", seg.audio ? "带音频" : "只录画面", r.audio_broken ? "这个信号源的音频录不了" : ""));
      } else {
        const c = r.candidate;
        tiles.push(tile("信号", c ? `${c.width}×${c.height}` : "—", c ? `${fmtFps(c.fps)} fps · ${c.fourcc}` : ""));
        tiles.push(tile("音频", c ? (c.audio ? `${c.audio_rate / 1000} kHz` : "无") : "—"));
        const a = r.args || {};
        tiles.push(tile("编码", a.video === "hevc" ? "H.265" : "H.264", (a.container || "mp4").toUpperCase()));
        tiles.push(tile("文件", a.prefix ? `${a.prefix}_时间_分辨率` : "—"));
      }
      tiles.push(tile("磁盘剩余", free === null || free === undefined ? "—" : `${free} GB`, dir));
      stats.replaceChildren(...tiles);
    }

    start.hidden = busy;
    stop.hidden = !busy;
    force.hidden = !(r.phase === "finalizing" && r.can_force);
    start.disabled = state.offline || r.phase === "adopting";     // 收尾上次的录制时按钮留着但变灰，页面不跳
    // 收尾中按钮保持可点：信号断了之后自动收尾时点它，意思是「收完这一段就退出，不要再等信号」。
    stop.disabled = state.offline || r.stop_requested;
    stop.textContent = r.stop_requested ? "正在停止…" : r.phase === "finalizing" ? "收完就退出" : "停止录制";
    $("dot").classList.toggle("rec", r.phase === "recording");
    tick();
  }

  // 已录时长：两次请求之间自己往前走，不然每秒跳一次。
  function tick() {
    const r = state.status && state.status.record;
    if (!r) return;
    const seg = r.segment && !r.segment.closed ? r.segment : null;
    let seconds = null;
    if (seg && seg.elapsed_s !== null && seg.elapsed_s !== undefined) {
      seconds = r.phase === "recording" ? seg.elapsed_s + (Date.now() - state.receivedAt) / 1000 : seg.elapsed_s;
    }
    $("recTime").textContent = fmtClock(seconds);
    $("recTime").classList.toggle("on", r.phase === "recording");
  }

  function renderSignal(s) {
    const card = $("signalCard");
    const running = s.record.phase === "starting" || s.record.phase === "recording" || s.record.phase === "finalizing";
    card.hidden = running;
    document.body.classList.toggle("no-signal", running);     // 宽屏下让格子跟着收拢
    if (running || !s.signal) return;
    const sig = s.signal;
    const rows = [];
    if (!sig.present) {
      setBadge($("sigBadge"), "bad", "没有信号");
      rows.push(["状态", sig.reason]);
      if (/5V/.test(sig.reason || "")) {
        rows.push(["检查", "线没插，或者信号源没开。换根线、换个分配器输出口试试。"]);
      } else if (/锁定/.test(sig.reason || "")) {
        rows.push(["检查", "信号源输出的格式板子可能收不了（HDR、VRR、120Hz）。把分配器的 EDID 设成 1080P 或 4K60 SDR，或者在信号源上关掉 HDR。"]);
      } else {
        rows.push(["检查", "过几秒再看。一直是这样的话，在板子上运行 hdmi-capture status 看详情。"]);
      }
    } else {
      setBadge($("sigBadge"), sig.supported ? "ok" : "bad", sig.supported ? "可以录制" : "不支持");
      rows.push(["分辨率", `${sig.width}×${sig.height}${sig.interlaced ? "i" : "p"} @ ${sig.fps_text} fps`]);
      rows.push(["像素格式", sig.gst_format ? `${sig.fourcc}（${sig.gst_format}）` : sig.fourcc]);
      if (sig.color_space) rows.push(["色彩空间", sig.color_space]);
      rows.push(["色彩范围", sig.range === "full" ? "full（0–255）" : sig.range === "limited" ? "limited（16–235）" : "信号源没有说明"]);
      rows.push(["音频", sig.audio ? `有，${sig.audio_rate} Hz` : "无"]);
      if (sig.hdcp !== null && sig.hdcp !== undefined) rows.push(["HDCP", sig.hdcp ? "已加密（只有视频类 App 才会这样）" : "未加密"]);
      if (sig.problems && sig.problems.length) rows.push(["采集", "不支持：" + sig.problems.join("；")]);
    }
    $("sigList").replaceChildren(...rows.flatMap(([k, v]) => [el("dt", { text: k }), el("dd", { text: v })]));
  }

  function renderStream(s) {
    const { running: on, phase } = s.stream;
    const pending = {
      starting: "正在启动",
      waiting: "等待 HDMI 信号",
      switching: "正在切换采集",
      stopping: "正在停止",
    }[phase];
    setBadge($("streamBadge"), on ? (pending ? "warn" : "rec") : "idle", on ? (pending || "推流中") : "未开启");
    $("btnStreamOn").hidden = on;
    $("btnStreamOff").hidden = !on;
    $("btnStreamOn").disabled = state.offline;
    $("btnStreamOff").disabled = state.offline || phase === "stopping";
    $("streamTo").disabled = on;
    const hint = on ? s.stream.hint || "" : "";
    const address = $("streamAddress");
    $("streamHint").hidden = !hint;
    if (address.textContent !== hint) address.textContent = hint;
  }

  // 往下拉框里放录像目录。选项的值或文字都没变就什么都不做，返回 false。
  function fillDirSelect(select, dirs, label) {
    const options = [...select.options];
    if (options.map((o) => o.value).join("\n") === dirs.join("\n")
        && options.map((o) => o.textContent).join("\n") === dirs.map(label).join("\n")) {
      return false;
    }
    const current = select.value;
    select.replaceChildren(...dirs.map((d) => el("option", { value: d, text: label(d) })));
    if (dirs.includes(current)) select.value = current;
    return true;
  }

  function renderDirs(s) {
    const free = s.free_gb || {};
    const problems = s.dir_problems || {};      // 现在不可用的目录 → 原因（比如移动硬盘没挂载）
    const dirs = Object.keys(free);
    const label = (d) => (problems[d] ? `${d}（不可用）` : d);
    const listed = fillDirSelect($("fileDir"), dirs, label);
    fillDirSelect($("fOutDir"), dirs, label);   // 录制参数里的输出目录跟着标注
    if (listed && !state.filesLoaded) refreshFiles();     // 目录列表刚出来：马上取一次文件列表，别等下一轮
    const shown = $("fileDir").value;
    const unavailable = Boolean(problems[shown]);
    if (unavailable !== state.filesProblem) {   // 盘被拔了或者又插回来了：列表跟着换
      state.filesProblem = unavailable;
      refreshFiles();
    }
    const used = (s.record.args && s.record.args.out_dir) || shown;
    $("filesFree").classList.toggle("bad-text", unavailable);
    $("filesFree").textContent = unavailable ? `这个目录不可用：${problems[shown]}`
      : free[used] === undefined || free[used] === null ? "" : `剩余 ${free[used]} GB`;
  }

  // ---------------------------------------------------------------- 日志

  const LOG_CLASS = [[/错误|失败|放弃|Traceback|出错|Error/, "err"], [/警告|拦下/, "warn"], [/已保存|开始录制/, "ok"]];

  function renderLogs(lines) {
    if (!lines || !lines.length) return;
    const box = $("log");
    const follow = $("logFollow").checked && box.scrollHeight - box.scrollTop - box.clientHeight < 40;
    const frag = document.createDocumentFragment();
    for (const [seq, kind, text] of lines) {
      const cls = (LOG_CLASS.find(([re]) => re.test(text)) || [])[1] || "";
      frag.append(el("div", { class: "line " + cls }, el("span", { class: "tag", text: TAGS[kind] || kind }), text));
    }
    box.append(frag);
    while (box.childElementCount > LOG_MAX) box.firstElementChild.remove();
    if (follow) box.scrollTop = box.scrollHeight;
  }

  // ---------------------------------------------------------------- 录像

  async function refreshFiles() {
    const dir = $("fileDir").value;
    if (!dir) return;
    let data;
    try {
      data = await api("/api/files?dir=" + encodeURIComponent(dir));
    } catch (e) {
      if (/不可用/.test(e.message)) {          // 比如移动硬盘没挂载：写在列表的位置上，不弹提示
        $("fileList").replaceChildren(el("li", { class: "empty", text: e.message }));
        return;
      }
      toast(e.message, "err");
      return;
    }
    state.filesAt = Date.now();
    state.filesLoaded = true;
    const query = `dir=${encodeURIComponent(data.dir)}&name=`;
    const rows = data.files.map((f) => {
      const actions = el("div", { class: "file-actions" },
        el("a", { class: "btn small", href: withToken(`/api/files/download?${query}${encodeURIComponent(f.name)}`), download: f.name }, "下载"),
        f.recording ? el("span", { class: "rec-tag", text: "录制中" })
          : el("button", { class: "btn small danger-text", type: "button", onclick: () => removeFile(data.dir, f.name) }, "删除"));
      return el("li", { class: "file" + (f.recording ? " recording" : "") },
        el("div", { class: "file-name", text: f.name, title: f.name }),
        actions,
        el("div", { class: "file-meta", text: `${fmtBytes(f.size)} · ${fmtDate(f.mtime)}` }));
    });
    const empty = el("li", { class: "empty", text: "这个目录里还没有录像" });
    $("fileList").replaceChildren(...(rows.length ? rows : [empty]));
  }

  async function removeFile(dir, name) {
    if (!window.confirm(`删除「${name}」？删了就找不回来。`)) return;
    try {
      await api("/api/files/delete", { dir, name });
      toast(`已删除 ${name}`);
    } catch (e) {
      toast(e.message, "err");
    }
    refreshFiles();
  }

  // ---------------------------------------------------------------- 操作

  async function startRecording() {
    saveSettings();
    const body = readForm();
    if (!body.prefix) { toast("文件名前缀不能是空的", "err"); return; }
    for (const [key, label] of [["bitrate", "码率"], ["duration", "时长"], ["segment_min", "分段"]]) {
      if (body[key] !== null && (!Number.isFinite(body[key]) || body[key] <= 0)) {
        toast(`${label}要填一个正数，不填就用自动的`, "err");
        return;
      }
    }
    try {
      await api("/api/record/start", body);
      state.since = 0;                  // 新的一段从头的日志都要
    } catch (e) {
      toast(e.message, "err");
    }
  }

  async function stopRecording(force) {
    if (force && !window.confirm("强制停止会丢掉最后不到 1 秒的内容，已经录下的部分仍然可以播放。确定吗？")) return;
    try {
      await api(force ? "/api/record/force" : "/api/record/stop", {});
    } catch (e) {
      toast(e.message, "err");
    }
  }

  async function startStream() {
    const to = $("streamTo").value.trim();
    if (!to) { toast("先填推流地址，例如 srt://:7001", "err"); return; }
    const { video, audio, bitrate } = readForm();
    try {
      await api("/api/stream/start", { to, video, audio, bitrate });
      toast("推流已开启");
    } catch (e) {
      toast(e.message, "err");
    }
  }

  async function stopStream() {
    try {
      await api("/api/stream/stop", {});
    } catch (e) {
      toast(e.message, "err");
    }
  }

  // ---------------------------------------------------------------- 启动

  async function init() {
    $("host").textContent = location.host;
    if (location.hash === "#settings") $("settings").open = true;     // 想直接调参数：地址后面加 #settings
    writeForm(settings);
    $("btnStart").addEventListener("click", startRecording);
    $("btnStop").addEventListener("click", () => stopRecording(false));
    $("btnForce").addEventListener("click", () => stopRecording(true));
    $("btnStreamOn").addEventListener("click", startStream);
    $("btnStreamOff").addEventListener("click", stopStream);
    $("btnStreamCopy").addEventListener("click", () => copyAddress($("streamAddress")));
    $("btnRefresh").addEventListener("click", refreshFiles);
    $("fileDir").addEventListener("change", refreshFiles);
    $("chipSrt").addEventListener("click", () => { $("streamTo").value = "srt://:7001"; });
    $("settingsForm").addEventListener("input", updateSummary);
    $("settingsForm").addEventListener("change", updateSummary);
    setInterval(tick, 250);
    setInterval(() => { if (Date.now() - state.filesAt > FILES_MS) refreshFiles(); }, FILES_MS);
    try {
      const cfg = await api("/api/config");
      if (!cfg.dirs.some((d) => d.path === settings.out_dir)) settings.out_dir = cfg.defaults.out_dir;
      fillDirSelect($("fOutDir"), cfg.dirs.map((d) => d.path),
        (d) => { const entry = cfg.dirs.find((e) => e.path === d); return entry && entry.problem ? `${d}（不可用）` : d; });
      writeForm(settings);
    } catch (e) {
      toast(friendly(e), "err");
    }
    refreshFiles();
    poll();
  }

  init();
})();
