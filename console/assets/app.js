/* HomeCortex 统一控制台前端逻辑（原生 ES6，零打包依赖） */

const state = {
  user: null,
  insecureUsername: false,
  captchaId: "",
  page: "overview",
  overview: null,
  hubOverview: null,
  hubVod: [],
  hubLiveChannels: [],
  hubSeeds: [],
  tvDevices: [],
  tvBoxConfig: null,
  memory: null,
  narwal: null,
  selectedVacRooms: new Set(),
};

const PAGE_META = {
  overview: ["全屋总览", "实时设备心跳、云端片源健康与语音大脑状态"],
  sourcehub: ["云端片源池", "上游种子自动爬取、四级测活自愈、4K/1080P 优选与去广告"],
  tv: ["客厅电视遥控", "聚合搜片起播、自由推流、物理遥控与私有片库"],
  vacuum: ["云鲸扫地机", "云鲸 J3 云端直连控制、实时电量、房间分区清扫与小爱语音联动"],
  brain: ["大脑与家庭记忆", "实时语音人格提示词、模型密钥与每位家人的独立成长记忆"],
  voice: ["声纹与对话记录", "离线家庭成员声纹管理与语音对话回放"],
  music: ["本地曲库", "本地音频故事曲库检索与连播状态"],
  security: ["安全与审计", "修改管理员账号与强密码、在线会话管理与登录审计日志"],
};

const AUDIT_ACTION_LABELS = {
  login_success: "登录成功",
  login_failed: "密码错误",
  login_captcha_failed: "验证码错误",
  login_blocked: "封禁拦截",
  login_ratelimited: "触发限流",
  logout: "退出登录",
  credentials_update: "修改账号/密码",
  revoke_other_sessions: "下线其他设备",
  clear_chats: "清空对话记录",
  narwal_bind: "绑定云鲸扫地机",
  narwal_unbind: "解绑云鲸扫地机",
};

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

function fmtTime(ts) {
  if (!ts) return "从未";
  const d = new Date(Number(ts) * 1000);
  if (Number.isNaN(d.getTime())) return "-";
  const p = (n) => String(n).padStart(2, "0");
  return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

let _toastTimer = null;
function toast(msg) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.style.display = "block";
  clearTimeout(_toastTimer);
  _toastTimer = setTimeout(() => { el.style.display = "none"; }, 3200);
}

async function api(url, opts = {}) {
  const headers = Object.assign({}, opts.headers || {});
  if (opts.body && typeof opts.body === "object" && !(opts.body instanceof FormData)) {
    headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(opts.body);
  }
  const resp = await fetch(url, Object.assign({}, opts, { headers, credentials: "same-origin" }));
  if (resp.status === 401) {
    showLogin();
    throw new Error("未登录或登录已过期");
  }
  if (resp.status === 429) {
    let msg = "请求过于频繁，请稍后再试";
    try {
      const d = await resp.json();
      if (d && d.message) msg = d.message;
    } catch (_) {}
    throw new Error(msg);
  }
  const ct = resp.headers.get("Content-Type") || "";
  if (ct.includes("application/json")) {
    return await resp.json();
  }
  return await resp.text();
}

async function loadCaptcha() {
  const box = document.getElementById("captchaBox");
  if (!box) return;
  box.innerHTML = `<span class="muted xs">加载中...</span>`;
  try {
    const resp = await fetch("/api/auth/captcha", { credentials: "same-origin", cache: "no-store" });
    const data = await resp.json();
    if (!resp.ok || !data.ok) {
      box.innerHTML = `<span class="muted xs">点击重试</span>`;
      const errEl = document.getElementById("loginErr");
      if (errEl && data.message) errEl.textContent = data.message;
      return;
    }
    state.captchaId = data.captcha_id || "";
    box.innerHTML = data.svg || "";
  } catch (_) {
    box.innerHTML = `<span class="muted xs">点击重试</span>`;
  }
}

function showLogin() {
  localStorage.removeItem("hc_token");
  document.getElementById("appShell").style.display = "none";
  document.getElementById("loginView").style.display = "grid";
  const capInput = document.getElementById("loginCaptcha");
  if (capInput) capInput.value = "";
  loadCaptcha();
}

function showApp(username, insecureUsername = false) {
  state.user = username;
  state.insecureUsername = Boolean(insecureUsername);
  document.getElementById("userNameLabel").textContent = username || "-";
  document.getElementById("userAvatar").textContent = (username || "H").slice(0, 1).toUpperCase();
  const banner = document.getElementById("insecureUserBanner");
  const badge = document.getElementById("navSecBadge");
  if (banner) banner.style.display = state.insecureUsername ? "flex" : "none";
  if (badge) badge.style.display = state.insecureUsername ? "inline-flex" : "none";
  document.getElementById("loginView").style.display = "none";
  document.getElementById("appShell").style.display = "grid";
}

function navigate(page) {
  state.page = page;
  document.querySelectorAll(".nav-item").forEach((b) => {
    b.classList.toggle("active", b.dataset.page === page);
  });
  document.querySelectorAll(".page").forEach((sec) => {
    sec.classList.toggle("active", sec.id === "page-" + page);
  });
  const [title, sub] = PAGE_META[page] || ["HomeCortex", ""];
  document.getElementById("pageTitle").textContent = title;
  document.getElementById("pageSubtitle").textContent = sub;
  document.getElementById("sidebar").classList.remove("open");
  loadCurrentPage();
}

async function loadCurrentPage() {
  try {
    if (state.page === "overview") await loadOverview();
    else if (state.page === "sourcehub") await loadSourceHub();
    else if (state.page === "tv") await loadTvPage();
    else if (state.page === "vacuum") await loadVacuumPage();
    else if (state.page === "brain") await loadBrainAndMemory();
    else if (state.page === "voice") await loadVoicePage();
    else if (state.page === "music") await loadMusicPage();
    else if (state.page === "security") await loadSecurityPage();
  } catch (err) {
    if (!String(err.message).includes("未登录")) toast("加载失败：" + err.message);
  }
}

/* ==================== 1. 全屋总览 ==================== */
async function loadOverview() {
  const data = await api("/api/overview");
  if (!data.ok) return;
  state.overview = data;
  const b = data.brain || {};
  const hubStats = (data.tv_hub && data.tv_hub.stats) || {};
  const hubUrls = (data.tv_hub && data.tv_hub.urls) || {};
  const tvs = data.tv_devices || [];
  const speakers = data.speakers || [];
  const onlineSpeakers = speakers.filter((s) => s.online).length;

  document.getElementById("navHubBadge").textContent = `${hubStats.vod_healthy || 0}/${hubStats.live_snapshot_channels || 0}`;
  document.getElementById("ovBrainModel").textContent = `${b.model || "-"} · ${b.voice || "Tina"}`;

  document.getElementById("overviewKpis").innerHTML = `
    <div class="kpi">
      <div class="kpi-label">点播活跃健康源</div>
      <div class="kpi-val">${hubStats.vod_healthy ?? "-"}</div>
      <div class="kpi-sub">总候选 ${hubStats.vod_total ?? 0} 个 · 自动测活优选</div>
    </div>
    <div class="kpi">
      <div class="kpi-label">直播可用频道</div>
      <div class="kpi-val">${hubStats.live_snapshot_channels ?? "-"}</div>
      <div class="kpi-sub">健康线路 ${hubStats.live_streams_healthy ?? 0} 条 · IPv4 优先</div>
    </div>
    <div class="kpi">
      <div class="kpi-label">声纹 / 长期记忆库</div>
      <div class="kpi-val">${b.voiceprints_count ?? 0} / ${b.long_term_memories_count ?? 0}</div>
      <div class="kpi-sub">成员档案 ${b.memory_members_count ?? 0} 人 · 向量混合检索</div>
    </div>
    <div class="kpi">
      <div class="kpi-label">在线终端 / 本地曲库</div>
      <div class="kpi-val">${onlineSpeakers + tvs.length} / ${b.music_count ?? 0}</div>
      <div class="kpi-sub">音箱 ${onlineSpeakers} 在线 · 电视 ${tvs.length} 在线</div>
    </div>
  `;

  const tvBadge = document.getElementById("ovTvBadge");
  const tvBody = document.getElementById("ovTvBody");
  if (tvs.length > 0) {
    const tv = tvs[0];
    const st = tv.state || {};
    tvBadge.className = "pill ok";
    tvBadge.textContent = `在线 · ${tv.name}`;
    const playingText = st.playing
      ? `正在播放：${st.title || st.channel || "视频流"} ${st.episode || ""}`
      : "当前空闲（主页待命）";
    tvBody.innerHTML = `
      <div class="list-row">
        <div>
          <div style="font-weight:600">${esc(playingText)}</div>
          <div class="muted xs mt-10">型号 ${esc(tv.model)} · 音量 ${st.volume ?? "-"}% · 盒子已加载 ${st.channels_count ?? 0} 频道 / ${st.vod_sources_count ?? 0} 点播源</div>
        </div>
        <span class="pill accent mono">${esc(tv.local_url || "")}</span>
      </div>
    `;
  } else {
    tvBadge.className = "pill down";
    tvBadge.textContent = "离线";
    tvBody.innerHTML = `<p class="muted sm">当前未检测到客厅电视盒子在线，请确认盒子已通电联网。</p>`;
  }

  const nw = data.narwal || {};
  const vacBadge = document.getElementById("ovVacBadge");
  const vacBody = document.getElementById("ovVacBody");
  if (vacBadge && vacBody) {
    if (nw.configured && nw.has_device) {
      const lst = nw.last_status || {};
      const bat = lst.battery != null ? `电量 ${lst.battery}%` : "已绑定";
      vacBadge.className = "pill ok";
      vacBadge.textContent = `${nw.robot_name || nw.model_label} · ${bat}`;
      const rNames = (nw.rooms || []).map((r) => r.name).filter(Boolean);
      vacBody.innerHTML = `
        <div class="list-row">
          <div>
            <div style="font-weight:600">${esc(lst.state_text || "云端已就绪（点击刷新可唤醒读取实时电量）")}</div>
            <div class="muted xs mt-10">型号 ${esc(nw.model_label || "-")} · 固件 ${esc(nw.firmware_version || "-")} · 房间：${esc(rNames.join("、") || "暂未同步")}</div>
          </div>
          <span class="pill accent">小爱语音已接通</span>
        </div>
      `;
    } else {
      vacBadge.className = "pill";
      vacBadge.textContent = "未绑定";
      vacBody.innerHTML = `<p class="muted sm">尚未绑定云鲸扫地机，点击下方「绑定 / 分区清扫」登录云鲸 App 账号即可用小爱语音与网页控制。</p>`;
    }
  }

  const spkEl = document.getElementById("ovSpeakerList");
  if (speakers.length === 0) {
    spkEl.innerHTML = `<p class="muted sm">暂无语音终端登记。</p>`;
  } else {
    spkEl.innerHTML = speakers.map((s) => `
      <div class="list-row">
        <div>
          <div style="font-weight:600">
            <span class="dot ${s.online ? "ok" : "off"}" style="margin-right:6px"></span>
            ${esc(s.alias || s.device_id)}
          </div>
          <div class="muted xs">${esc(s.device_id)} ${s.board ? "· " + esc(s.board) : ""} ${s.last_speaker ? "· 最近对话：" + esc(s.last_speaker) : ""}</div>
        </div>
        <span class="pill ${s.online ? "ok" : ""}">${s.online ? "在线" : "离线"}</span>
      </div>
    `).join("");
  }

  document.getElementById("ovHubSummary").innerHTML = hubUrls.vod_cms_url ? `
    <div class="url-card">
      <div class="xs muted">云端聚合点播接口（MacCMS JSON · 自动搜片重排 + 去广告）</div>
      <code>${esc(hubUrls.vod_cms_url)}</code>
    </div>
    <div class="url-card">
      <div class="xs muted">云端优选直播源（M3U · 归一化多线容错）</div>
      <code>${esc(hubUrls.live_m3u_url)}</code>
    </div>
  ` : `<p class="muted sm">tv-source-hub 尚未连接，请检查 8008 端口服务状态。</p>`;
}

/* ==================== 2. 云端片源池 ==================== */
async function loadSourceHub() {
  const [ov, vodRes, liveRes, seedRes] = await Promise.all([
    api("/api/tv-hub/overview"),
    api("/api/tv-hub/vod-sources"),
    api("/api/tv-hub/live-channels"),
    api("/api/tv-hub/seeds"),
  ]);
  state.hubOverview = ov;
  state.hubVod = vodRes.sources || [];
  state.hubLiveChannels = liveRes.channels || [];
  state.hubSeeds = seedRes.seeds || [];

  const st = ov.stats || {};
  document.getElementById("navHubBadge").textContent = `${st.vod_healthy || 0}/${st.live_snapshot_channels || 0}`;

  renderHubVodTable();
  populateHubLiveGroups();
  renderHubLiveChannels();
  renderHubSeedsTable();
  renderHubRuns(ov.recent_runs || []);
}

function renderHubVodTable() {
  const tbody = document.getElementById("hubVodTable");
  if (!state.hubVod.length) {
    tbody.innerHTML = `<tr><td colspan="7" class="muted">暂无点播源，请点击上方「全量爬取+测活」</td></tr>`;
    return;
  }
  tbody.innerHTML = state.hubVod.map((s) => {
    const stCls = s.status === "healthy" ? "ok" : (s.status === "down" ? "down" : "warn");
    const stTxt = s.status === "healthy" ? "健康" : (s.status === "down" ? "熔断" : (s.status === "degraded" ? "降级" : "待测"));
    return `
      <tr>
        <td><span class="pill ${stCls}">${stTxt}</span></td>
        <td style="font-weight:600">${esc(s.name)}</td>
        <td class="mono">${s.latency_ms ? s.latency_ms + "ms" : "-"}</td>
        <td class="mono">${Number(s.score || 0).toFixed(1)}</td>
        <td class="xs">${esc(s.sample_title || s.last_error || "-")}</td>
        <td class="url-cell" title="${esc(s.base_url)}">${esc(s.base_url)}</td>
        <td>
          <div class="btn-row">
            <button class="btn ghost sm" onclick="probeSingleVod(${s.id})">测活</button>
            <button class="btn ghost sm" onclick="toggleHubVod(${s.id}, ${s.enabled ? "false" : "true"})">${s.enabled ? "禁用" : "启用"}</button>
            <button class="btn danger sm" onclick="deleteHubVod(${s.id})">删</button>
          </div>
        </td>
      </tr>
    `;
  }).join("");
}

function populateHubLiveGroups() {
  const sel = document.getElementById("hubLiveGroupFilter");
  const prev = sel.value || "";
  const groups = Array.from(new Set(state.hubLiveChannels.map((c) => c.group))).filter(Boolean);
  sel.innerHTML = `<option value="">全部分组 (${state.hubLiveChannels.length})</option>` +
    groups.map((g) => `<option value="${esc(g)}">${esc(g)}</option>`).join("");
  sel.value = prev;
}

function renderHubLiveChannels() {
  const grp = document.getElementById("hubLiveGroupFilter").value;
  const kw = document.getElementById("hubLiveSearch").value.trim().toLowerCase();
  const list = state.hubLiveChannels.filter((c) =>
    (!grp || c.group === grp) && (!kw || c.name.toLowerCase().includes(kw))
  );
  const grid = document.getElementById("hubLiveGrid");
  if (!list.length) {
    grid.innerHTML = `<p class="muted sm">暂无匹配的已测活频道。</p>`;
    return;
  }
  grid.innerHTML = list.map((c) => `
    <button class="ch-tile" onclick="playLiveOnTv(${esc(JSON.stringify(c.name))})">
      <div class="ch-name">${esc(c.name)}</div>
      <div class="ch-meta">${esc(c.group)} · ${c.streams_count}线 · ${c.best_latency_ms}ms ${c.best_resolution ? "· " + esc(c.best_resolution) : ""}</div>
    </button>
  `).join("");
}

function renderHubSeedsTable() {
  const tbody = document.getElementById("hubSeedTable");
  tbody.innerHTML = state.hubSeeds.map((s) => `
    <tr>
      <td><span class="pill accent">${esc(s.kind)}</span></td>
      <td style="font-weight:600">${esc(s.name)}</td>
      <td class="xs muted">${fmtTime(s.last_crawled_at)} (${esc(s.last_status)})</td>
      <td class="mono">${s.discovered_count ?? 0}</td>
      <td class="url-cell" title="${esc(s.url)}">${esc(s.url)}</td>
      <td>
        <div class="btn-row">
          <button class="btn ghost sm" onclick="toggleHubSeed(${s.id}, ${s.enabled ? "false" : "true"})">${s.enabled ? "禁用" : "启用"}</button>
          <button class="btn danger sm" onclick="deleteHubSeed(${s.id})">删</button>
        </div>
      </td>
    </tr>
  `).join("");
}

function renderHubRuns(runs) {
  const el = document.getElementById("hubRunsList");
  if (!runs.length) {
    el.innerHTML = `<p class="muted sm">暂无巡检日志。</p>`;
    return;
  }
  el.innerHTML = runs.map((r) => `
    <div class="list-row">
      <div>
        <span class="pill ${r.ok ? "ok" : "warn"}">${esc(r.run_type)}</span>
        <span class="xs muted" style="margin-left:8px">${fmtTime(r.started_at)}</span>
      </div>
      <div class="xs mono muted">${esc(JSON.stringify(r.summary || {}))}</div>
    </div>
  `).join("");
}

async function triggerHubAction(action) {
  toast("已提交后台任务，正在执行...");
  const res = await api(`/api/tv-hub/actions/${action}`, { method: "POST" });
  toast(res.message || "任务已触发");
  setTimeout(() => loadCurrentPage(), 2500);
}

async function syncBoxToHub() {
  toast("正在同步云端稳定源到客厅电视盒子...");
  const res = await api("/api/tv-hub/actions/sync-box", { method: "POST", body: { keep_private_vod: true } });
  toast(res.message || (res.ok ? "同步成功" : "同步失败"));
  if (res.ok) loadCurrentPage();
}

async function probeSingleVod(id) {
  toast("正在三级测活该点播站...");
  const res = await api(`/api/tv-hub/vod-sources/${id}/probe`, { method: "POST" });
  const r = res.result || {};
  toast(r.ok ? `健康 (${r.latency_ms}ms) 样片：${r.sample_title || "-"}` : `失败：${r.error || "不可达"}`);
  await loadSourceHub();
}

async function addHubVodSource() {
  const name = document.getElementById("newVodName").value.trim();
  const base_url = document.getElementById("newVodUrl").value.trim();
  if (!base_url) return toast("请输入采集站 API 地址");
  const res = await api("/api/tv-hub/vod-sources", { method: "POST", body: { name, base_url } });
  if (!res.ok) return toast(res.message || "添加失败");
  document.getElementById("newVodName").value = "";
  document.getElementById("newVodUrl").value = "";
  toast("已添加到候选池");
  await loadSourceHub();
}

async function toggleHubVod(id, enabled) {
  await api(`/api/tv-hub/vod-sources/${id}`, { method: "PATCH", body: { enabled } });
  await loadSourceHub();
}

async function deleteHubVod(id) {
  await api(`/api/tv-hub/vod-sources/${id}`, { method: "DELETE" });
  toast("已删除点播源");
  await loadSourceHub();
}

async function addHubSeed() {
  const kind = document.getElementById("newSeedKind").value;
  const name = document.getElementById("newSeedName").value.trim();
  const url = document.getElementById("newSeedUrl").value.trim();
  if (!url) return toast("请输入种子地址");
  const res = await api("/api/tv-hub/seeds", { method: "POST", body: { kind, name, url } });
  toast(res.message || "已添加");
  document.getElementById("newSeedName").value = "";
  document.getElementById("newSeedUrl").value = "";
  await loadSourceHub();
}

async function toggleHubSeed(id, enabled) {
  await api(`/api/tv-hub/seeds/${id}`, { method: "PATCH", body: { enabled } });
  await loadSourceHub();
}

async function deleteHubSeed(id) {
  await api(`/api/tv-hub/seeds/${id}`, { method: "DELETE" });
  toast("已删除种子");
  await loadSourceHub();
}

/* ==================== 3. 客厅电视遥控与点播 ==================== */
async function tvRpc(cmd, params = {}) {
  const devSel = document.getElementById("tvDeviceSelect");
  const device_id = devSel && devSel.value ? devSel.value : "";
  return await api("/tv/api/rpc", { method: "POST", body: { cmd, params, device_id } });
}

async function tvCtrl(action, extra = {}) {
  const res = await tvRpc("control", Object.assign({ action }, extra));
  toast(res.message || "已发送指令");
}

async function playLiveOnTv(channelName) {
  const res = await tvRpc("play_live", { query: channelName });
  toast(res.message || `已切台至 ${channelName}`);
}

async function loadTvPage() {
  const devRes = await api("/tv/api/devices");
  state.tvDevices = devRes.devices || [];
  const sel = document.getElementById("tvDeviceSelect");
  sel.innerHTML = state.tvDevices.length
    ? state.tvDevices.map((d) => `<option value="${esc(d.device_id)}">${esc(d.name)} (${esc(d.device_id)})</option>`).join("")
    : `<option value="">暂无在线电视盒子</option>`;

  if (state.tvDevices.length) {
    const cfgRes = await tvRpc("get_config", {});
    if (cfgRes.ok && cfgRes.config) {
      state.tvBoxConfig = cfgRes.config;
      const tags = (cfgRes.config.vod_sources || []).map((s) =>
        `<span class="pill">${esc(s.type)} · ${esc(s.name)}</span>`
      ).join("");
      document.getElementById("tvBoxCurrentSources").innerHTML = tags || `<span class="muted xs">盒子里暂无点播源</span>`;
    }
  }
}

async function searchTvVod() {
  const q = document.getElementById("tvSearchInput").value.trim();
  if (!q) return toast("请输入搜索词");
  toast("正在搜索...");
  const res = await tvRpc("search_vod", { query: q });
  const box = document.getElementById("tvVodResults");
  const items = res.items || [];
  if (!items.length) {
    box.innerHTML = `<p class="muted sm">未找到「${esc(q)}」相关片源。</p>`;
    return;
  }
  box.innerHTML = items.map((it) => `
    <div class="vod-card">
      <div style="font-weight:600;font-size:14px">${esc(it.title)}</div>
      <div class="muted xs">${esc(it.source_name || "")} · ${esc(it.remarks || (it.episodes_count + "集"))}</div>
      <button class="btn primary sm" style="margin-top:auto" onclick="playVodOnTv(${esc(JSON.stringify(it.title))})">▶ 客厅电视播放</button>
    </div>
  `).join("");
}

async function playVodOnTv(title) {
  const res = await tvRpc("play_vod", { query: title });
  toast(res.message || "已推送播放");
}

async function quickPlayTv(cmd) {
  const q = document.getElementById("tvSearchInput").value.trim();
  if (!q) return toast("请输入影片名");
  const res = await tvRpc(cmd, { query: q });
  toast(res.message || "已执行");
}

async function quickPushUrl() {
  const q = document.getElementById("tvDirectUrlInput").value.trim();
  if (!q) return toast("请输入频道名或流地址");
  const cmd = q.startsWith("http") ? "play_url" : "play_live";
  const res = await tvRpc(cmd, { query: q });
  toast(res.message || "已推送");
}

async function addPrivateBoxVod() {
  if (!state.tvBoxConfig) return toast("电视盒子不在线");
  const type = document.getElementById("privSrcType").value;
  const name = document.getElementById("privSrcName").value.trim();
  const base_url = document.getElementById("privSrcUrl").value.trim();
  const token = document.getElementById("privSrcToken").value.trim();
  if (!name || !base_url) return toast("请填写名称和服务地址");
  const cfg = Object.assign({}, state.tvBoxConfig);
  cfg.vod_sources = (cfg.vod_sources || []).concat([{ name, type, base_url, token, username: "", password: "", enabled: true }]);
  const res = await tvRpc("save_config", { config: cfg });
  toast(res.message || "已保存到盒子");
  if (res.ok) await loadTvPage();
}

/* ==================== 4. 大脑与家庭记忆 ==================== */
async function loadBrainAndMemory() {
  const [brRes, memRes] = await Promise.all([api("/api/brain/config"), api("/api/memory")]);
  const c = brRes.config || {};
  document.getElementById("brAgentName").value = c.agent_name || "";
  document.getElementById("brVoiceName").value = c.voice_name || "Tina";
  document.getElementById("brSystemPrompt").value = c.system_prompt || "";
  document.getElementById("brSummaryMemory").value = c.summary_memory || "";
  document.getElementById("brDashMask").textContent = c.dashscope_api_key_masked ? `(已配置 ${c.dashscope_api_key_masked})` : "(未配置)";
  document.getElementById("brDsMask").textContent = c.deepseek_api_key_masked ? `(已配置 ${c.deepseek_api_key_masked})` : "(未配置)";
  document.getElementById("brDashKey").value = "";
  document.getElementById("brDsKey").value = "";
  document.getElementById("brDsUrl").value = c.deepseek_base_url || "";
  document.getElementById("brDsModel").value = c.deepseek_model || "";

  state.memory = memRes.memory || { shared_notes: "", members: {} };
  document.getElementById("memSharedNotes").value = state.memory.shared_notes || "";
  renderMemoryMembers();
  refreshLtmMemberOptions();
  await loadLongTermMemories();
}

function refreshLtmMemberOptions() {
  const sel = document.getElementById("ltmMemberFilter");
  if (!sel) return;
  const cur = sel.value;
  const names = Object.keys((state.memory && state.memory.members) || {});
  sel.innerHTML = `<option value="">全部家人</option><option value="family">全家通用</option>` +
    names.map((n) => `<option value="${esc(n)}">${esc(n)}</option>`).join("");
  if (cur) sel.value = cur;
}

async function loadLongTermMemories() {
  const listEl = document.getElementById("ltmTimelineList");
  const statsEl = document.getElementById("ltmStatsText");
  if (!listEl) return;
  const q = (document.getElementById("ltmSearchInput")?.value || "").trim();
  const member = document.getElementById("ltmMemberFilter")?.value || "";
  const category = document.getElementById("ltmCatFilter")?.value || "";
  const qs = new URLSearchParams();
  if (q) qs.set("q", q);
  if (member) qs.set("member", member);
  if (category) qs.set("category", category);
  qs.set("limit", "100");

  const res = await api(`/api/memories?${qs.toString()}`);
  if (!res.ok) return;
  const items = res.items || [];
  if (statsEl) {
    const modeLabel = res.mode === "semantic_search" ? `语义命中 ${items.length} 条` : `共收录 ${res.total ?? items.length} 条长期原子记忆`;
    statsEl.textContent = `${modeLabel} · SQLite 混合向量 + 中文双字检索 · 支持语音说「小爱记住…」「上次…」`;
  }
  if (!items.length) {
    listEl.innerHTML = `<p class="muted sm">${q ? "没有检索到相关长期记忆，换个关键词试试。" : "长期记忆库暂无条目，可点击右上角「从档案同步」或对小爱说「记住…」。"}</p>`;
    return;
  }
  listEl.innerHTML = items.map((it) => {
    const who = it.member === "family" ? "全家" : it.member;
    const scoreTag = it.score != null ? `<span class="pill accent">相关度 ${Math.round(it.score * 100)}%</span>` : "";
    const vecTag = it.has_embedding ? `<span class="pill ok">向量</span>` : `<span class="pill">词法</span>`;
    const pinTag = it.pinned ? `<span class="pill accent">📌 置顶</span>` : "";
    const dt = it.event_date || fmtTime(it.updated_at);
    return `
      <div class="list-row" style="align-items:flex-start;gap:12px">
        <div style="flex:1">
          <div style="display:flex;flex-wrap:wrap;align-items:center;gap:6px;margin-bottom:4px">
            ${pinTag}
            <span class="pill">${esc(who)}</span>
            <span class="pill">${esc(it.category_label || it.category)}</span>
            ${vecTag}
            ${scoreTag}
            <span class="muted xs">${esc(dt)} · 回忆 ${it.recall_count || 0} 次</span>
          </div>
          <div style="font-size:14px;line-height:1.5">${esc(it.content)}</div>
        </div>
        <div class="btn-row" style="flex-shrink:0">
          <button class="btn ghost sm" onclick="togglePinLongTermMemory(${esc(JSON.stringify(it.id))}, ${it.pinned ? "false" : "true"})">${it.pinned ? "取消置顶" : "置顶"}</button>
          <button class="btn danger sm" onclick="deleteLongTermMemory(${esc(JSON.stringify(it.id))})">删除</button>
        </div>
      </div>
    `;
  }).join("");
}

async function addLongTermMemory() {
  const content = document.getElementById("ltmNewContent").value.trim();
  const member = document.getElementById("ltmNewMember").value.trim() || "family";
  const category = document.getElementById("ltmNewCat").value || "fact";
  const pinned = Boolean(document.getElementById("ltmNewPin").checked);
  if (!content) return toast("请先输入记忆内容");
  const res = await api("/api/memories", {
    method: "POST",
    body: { content, member, category, importance: pinned ? 5 : 4, pinned },
  });
  toast(res.message || "已写入长期记忆");
  if (res.ok) {
    document.getElementById("ltmNewContent").value = "";
    document.getElementById("ltmNewPin").checked = false;
    await loadLongTermMemories();
  }
}

async function togglePinLongTermMemory(id, pinned) {
  const res = await api(`/api/memories/${encodeURIComponent(id)}`, {
    method: "PATCH",
    body: { pinned },
  });
  toast(res.message || "已更新");
  if (res.ok) await loadLongTermMemories();
}

async function deleteLongTermMemory(id) {
  if (!confirm("确认删除这条长期记忆吗？")) return;
  const res = await api(`/api/memories/${encodeURIComponent(id)}`, { method: "DELETE" });
  toast(res.message || "已删除");
  if (res.ok) await loadLongTermMemories();
}

async function seedLongTermMemories() {
  const res = await api("/api/memories/seed", { method: "POST" });
  toast(res.message || "同步完成");
  if (res.ok) await loadLongTermMemories();
}

function renderMemoryMembers() {
  const wrap = document.getElementById("memMembersList");
  const members = (state.memory && state.memory.members) || {};
  const names = Object.keys(members);
  if (!names.length) {
    wrap.innerHTML = `<p class="muted sm">暂无成员档案，语音对话或点上方按钮即可创建。</p>`;
    return;
  }
  wrap.innerHTML = names.map((name) => {
    const m = members[name] || {};
    const likes = (m.likes || []).join("、");
    const dislikes = (m.dislikes || []).join("、");
    const words = ((m.learning && m.learning.review_next) || []).join(", ");
    return `
      <div class="member-card" data-member="${esc(name)}">
        <div class="card-hd" style="margin-bottom:8px">
          <div>
            <strong>${esc(name)}</strong>
            <span class="pill ${m.role === "child" ? "accent" : ""}" style="margin-left:6px">${m.role === "child" ? "儿童" : "成人"}</span>
          </div>
          <button class="btn danger sm" onclick="removeMemoryMember(${esc(JSON.stringify(name))})">删除</button>
        </div>
        <div class="field-grid">
          <div class="field">
            <label>身份角色</label>
            <select onchange='updateMemField(${JSON.stringify(name)},"role",this.value)'>
              <option value="adult" ${m.role !== "child" ? "selected" : ""}>成人</option>
              <option value="child" ${m.role === "child" ? "selected" : ""}>儿童（启用21点睡前柔和模式）</option>
            </select>
          </div>
          <div class="field">
            <label>简介</label>
            <input value="${esc(m.introduce || "")}" oninput='updateMemField(${JSON.stringify(name)},"introduce",this.value)' />
          </div>
        </div>
        <div class="field">
          <label>喜好（顿号或逗号分隔）</label>
          <input value="${esc(likes)}" oninput='updateMemList(${JSON.stringify(name)},"likes",this.value)' />
        </div>
        <div class="field">
          <label>忌讳/不喜欢</label>
          <input value="${esc(dislikes)}" oninput='updateMemList(${JSON.stringify(name)},"dislikes",this.value)' />
        </div>
        <div class="field" style="margin-bottom:0">
          <label>待复习英语词（逗号分隔）</label>
          <input value="${esc(words)}" oninput='updateMemWords(${JSON.stringify(name)},this.value)' />
        </div>
      </div>
    `;
  }).join("");
}

function updateMemField(name, key, val) {
  if (!state.memory.members[name]) return;
  state.memory.members[name][key] = val;
}
function updateMemList(name, key, val) {
  if (!state.memory.members[name]) return;
  state.memory.members[name][key] = val.split(/[、,，\s]+/).map((x) => x.trim()).filter(Boolean);
}
function updateMemWords(name, val) {
  if (!state.memory.members[name]) return;
  state.memory.members[name].learning = state.memory.members[name].learning || { learned_words: [], review_next: [], notes: "" };
  state.memory.members[name].learning.review_next = val.split(/[,，\s]+/).map((x) => x.trim()).filter(Boolean);
}
function addMemoryMember() {
  const name = prompt("请输入家庭成员称呼（如：妈妈、宝宝）：");
  if (!name || !name.trim()) return;
  const clean = name.trim();
  state.memory.members = state.memory.members || {};
  if (!state.memory.members[clean]) {
    state.memory.members[clean] = {
      role: "adult", introduce: "", likes: [], dislikes: [],
      learning: { learned_words: [], review_next: [], notes: "" },
      recent_topics: [], recent_songs: [],
    };
  }
  renderMemoryMembers();
}
function removeMemoryMember(name) {
  if (!confirm(`确认移除「${name}」的记忆档案？`)) return;
  delete state.memory.members[name];
  renderMemoryMembers();
}

async function saveBrainConfig() {
  const body = {
    agent_name: document.getElementById("brAgentName").value.trim(),
    voice_name: document.getElementById("brVoiceName").value.trim(),
    system_prompt: document.getElementById("brSystemPrompt").value,
    summary_memory: document.getElementById("brSummaryMemory").value,
    dashscope_api_key: document.getElementById("brDashKey").value.trim(),
    deepseek_api_key: document.getElementById("brDsKey").value.trim(),
    deepseek_base_url: document.getElementById("brDsUrl").value.trim(),
    deepseek_model: document.getElementById("brDsModel").value.trim(),
  };
  const res = await api("/api/brain/config", { method: "PUT", body });
  toast(res.message || "已保存");
  await loadBrainAndMemory();
}

async function saveFamilyMemory() {
  state.memory.shared_notes = document.getElementById("memSharedNotes").value;
  const res = await api("/api/memory", { method: "PUT", body: { memory: state.memory } });
  toast(res.message || "记忆已保存");
}

/* ==================== 5. 声纹与对话记录 ==================== */
async function loadVoicePage() {
  const [vpRes, chatRes] = await Promise.all([api("/api/voiceprints"), api("/api/chats?limit=60")]);
  const vps = vpRes.voiceprints || [];
  const vpGrid = document.getElementById("vpGrid");
  if (!vps.length) {
    vpGrid.innerHTML = `<p class="muted sm">尚未录入声纹，对着音箱说「我是XX，记住我的声音」即可自动采集。</p>`;
  } else {
    vpGrid.innerHTML = vps.map((v) => `
      <div class="vp-card">
        <div class="card-hd" style="margin-bottom:8px">
          <strong>${esc(v.source_name)}</strong>
          <button class="btn danger sm" onclick="deleteVoiceprint(${esc(JSON.stringify(v.id))}, ${esc(JSON.stringify(v.source_name))})">删除</button>
        </div>
        <div class="muted xs">${esc(v.introduce || "无简介")} · 更新于 ${fmtTime(v.updated_at)}</div>
        ${v.audio_id ? `<audio controls preload="none" src="/api/audio/${encodeURIComponent(v.audio_id)}"></audio>` : ""}
      </div>
    `).join("");
  }

  const chats = chatRes.chats || [];
  const stream = document.getElementById("chatStream");
  if (!chats.length) {
    stream.innerHTML = `<p class="muted sm">暂无语音对话记录。</p>`;
  } else {
    stream.innerHTML = chats.map((c) => {
      const isUser = Number(c.chat_type) === 1;
      return `
        <div class="chat-row ${isUser ? "user" : "bot"}">
          <div class="xs muted" style="margin-bottom:4px">
            <strong>${isUser ? "家人" : "HomeCortex"}</strong> · ${fmtTime(c.created_at)}
          </div>
          <div style="font-size:13.5px;line-height:1.5">${esc(c.content)}</div>
          ${c.audio_id ? `<audio controls preload="none" style="height:28px;margin-top:6px;width:240px" src="/api/audio/${encodeURIComponent(c.audio_id)}"></audio>` : ""}
        </div>
      `;
    }).join("");
  }
}

async function deleteVoiceprint(id, name) {
  if (!confirm(`确认删除「${name}」的家庭声纹？`)) return;
  const res = await api(`/api/voiceprints/${encodeURIComponent(id)}`, { method: "DELETE" });
  toast(res.message || "已删除");
  await loadVoicePage();
}

async function clearChatHistory() {
  if (!confirm("确认清空全部历史对话记录？（声纹样本音频不会被删除）")) return;
  const res = await api("/api/chats", { method: "DELETE" });
  toast(res.message || "已清空");
  await loadVoicePage();
}

/* ==================== 6. 曲库与安全 ==================== */
async function loadMusicPage() {
  const q = document.getElementById("musicSearchInput").value.trim();
  const res = await api(`/api/music?q=${encodeURIComponent(q)}`);
  document.getElementById("musicTotalBadge").textContent = `${res.total || 0} 首`;
  const lp = res.last_plan;
  document.getElementById("musicLastPlan").textContent = lp
    ? `上次播放：${lp.current_title}（模式 ${lp.mode} · 第 ${lp.index + 1}/${lp.total} 首）`
    : "暂无上次播放记录";
  const list = res.tracks || [];
  document.getElementById("musicList").innerHTML = list.length
    ? list.map((t) => `<div class="music-row">${esc(t)}</div>`).join("")
    : `<p class="muted sm">未找到匹配音频。</p>`;
}

/* ==================== 7. 安全与审计 ==================== */
async function loadSecurityPage() {
  const res = await api("/api/security/audit");
  if (!res || !res.ok) return;
  showApp(res.username, res.insecure_username);
  const pill = document.getElementById("secCurrentUserPill");
  if (pill) {
    pill.textContent = `当前账号：${res.username}`;
    pill.className = res.insecure_username ? "pill down" : "pill accent";
  }

  const locked = res.locked_ips || [];
  const lockBox = document.getElementById("secLockedBox");
  if (lockBox) {
    lockBox.innerHTML = locked.length
      ? `<div class="sec-alert" style="margin-bottom:0"><div><strong>当前自动封禁中的 IP：</strong>${locked
          .map((x) => `<code>${esc(x.ip)}</code>（失败 ${x.failures} 次，余 ${Math.ceil(x.retry_after_sec / 60)} 分钟）`)
          .join(" · ")}</div></div>`
      : `<div class="xs muted">当前无被封禁的异常来源 IP。</div>`;
  }

  const sessions = res.sessions || [];
  const sList = document.getElementById("secSessionsList");
  if (sList) {
    sList.innerHTML = sessions.length
      ? sessions
          .map(
            (s) => `
          <div class="list-row">
            <div>
              <div style="font-weight:600">
                ${esc(s.client_ip)}
                ${s.current ? '<span class="pill ok" style="margin-left:6px">当前设备</span>' : ""}
              </div>
              <div class="muted xs">登录 ${fmtTime(s.created_at)} · 最近活跃 ${fmtTime(s.last_seen)}</div>
              <div class="muted xs" style="max-width:420px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${esc(s.user_agent)}">${esc(s.user_agent || "未知浏览器")}</div>
            </div>
            <span class="pill mono">${esc(s.id)}…</span>
          </div>`
          )
          .join("")
      : `<p class="muted sm">暂无活跃会话。</p>`;
  }

  const logs = res.audit_logs || [];
  const tbody = document.getElementById("secAuditTable");
  if (tbody) {
    tbody.innerHTML = logs.length
      ? logs
          .map((l) => {
            const label = AUDIT_ACTION_LABELS[l.action] || l.action;
            return `
            <tr>
              <td class="mono xs">${fmtTime(l.created_at)}</td>
              <td><span class="pill ${l.ok ? "ok" : "down"}">${l.ok ? "通过" : "拦截/失败"}</span></td>
              <td style="font-weight:600">${esc(label)}</td>
              <td class="mono xs">${esc(l.username || "-")}</td>
              <td class="mono xs">${esc(l.client_ip || "-")}</td>
              <td class="xs">${esc(l.detail || "")}${l.user_agent ? ` <span class="muted">· ${esc(l.user_agent.slice(0, 60))}</span>` : ""}</td>
            </tr>`;
          })
          .join("")
      : `<tr><td colspan="6" class="muted">暂无安全审计日志。</td></tr>`;
  }
}

async function updateCredentials() {
  const errEl = document.getElementById("secFormErr");
  if (errEl) errEl.textContent = "";
  const new_username = (document.getElementById("secNewUser").value || "").trim();
  const old_password = document.getElementById("pwOld").value || "";
  const new_password = document.getElementById("pwNew").value || "";
  const confirm_password = document.getElementById("pwConfirm").value || "";

  if (!old_password) {
    if (errEl) errEl.textContent = "请输入当前密码以验证身份";
    return;
  }
  if (!new_username && !new_password) {
    if (errEl) errEl.textContent = "请至少填写新账号名或新密码之一";
    return;
  }
  if (new_password && new_password !== confirm_password) {
    if (errEl) errEl.textContent = "两次输入的新密码不一致";
    return;
  }
  if (new_password && (new_password.length < 10 || !/[A-Za-z]/.test(new_password) || !/\d/.test(new_password))) {
    if (errEl) errEl.textContent = "新密码长度至少 10 位，且必须同时包含字母和数字";
    return;
  }

  const res = await api("/api/auth/credentials", {
    method: "POST",
    body: { old_password, new_username, new_password },
  });
  if (!res || !res.ok) {
    if (errEl) errEl.textContent = (res && res.message) || "修改失败";
    return;
  }
  toast(res.message || "安全凭证已更新");
  document.getElementById("secNewUser").value = "";
  document.getElementById("pwOld").value = "";
  document.getElementById("pwNew").value = "";
  document.getElementById("pwConfirm").value = "";
  showApp(res.username, false);
  await loadSecurityPage();
}

async function revokeOtherSessions() {
  if (!confirm("确认强制下线除当前浏览器之外的所有已登录设备？")) return;
  const res = await api("/api/security/sessions/revoke-others", { method: "POST" });
  toast((res && res.message) || "操作完成");
  await loadSecurityPage();
}

/* ==================== 启动绑定 ==================== */
document.getElementById("captchaBox").addEventListener("click", () => {
  loadCaptcha();
  document.getElementById("loginCaptcha").value = "";
  document.getElementById("loginCaptcha").focus();
});

document.getElementById("loginForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const errEl = document.getElementById("loginErr");
  const btn = document.getElementById("loginBtn");
  errEl.textContent = "";
  const username = document.getElementById("loginUser").value.trim();
  const password = document.getElementById("loginPass").value;
  const captcha_code = document.getElementById("loginCaptcha").value.trim();
  if (!captcha_code) {
    errEl.textContent = "请输入图形验证码";
    return;
  }
  btn.disabled = true;
  try {
    const resp = await fetch("/api/auth/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        username,
        password,
        captcha_id: state.captchaId,
        captcha_code,
      }),
      credentials: "same-origin",
    });
    const data = await resp.json();
    if (!resp.ok || !data.ok) {
      errEl.textContent = data.message || "登录失败";
      if (data.refresh_captcha || resp.status >= 400) {
        document.getElementById("loginCaptcha").value = "";
        await loadCaptcha();
      }
      return;
    }
    document.getElementById("loginPass").value = "";
    document.getElementById("loginCaptcha").value = "";
    showApp(data.username, data.insecure_username);
    if (data.insecure_username) {
      navigate("security");
    } else {
      navigate(location.pathname.startsWith("/tv") ? "sourcehub" : "overview");
    }
  } catch (err) {
    errEl.textContent = "网络请求失败：" + err.message;
  } finally {
    btn.disabled = false;
  }
});

/* ==================== 8. 云鲸扫地机器人 ==================== */
function renderVacuumView(cfg, liveStatus = null) {
  state.narwal = cfg || {};
  const st = liveStatus || cfg.last_status || {};
  const titleEl = document.getElementById("vacTitle");
  const metaEl = document.getElementById("vacMeta");
  const badgeEl = document.getElementById("vacStateBadge");
  const statusBox = document.getElementById("vacStatusBox");
  const unbindBtn = document.getElementById("vacUnbindBtn");
  const roomGrid = document.getElementById("vacRoomGrid");
  const consBox = document.getElementById("vacConsumablesBox");

  if (!cfg || !cfg.configured) {
    titleEl.textContent = "🤖 云鲸扫地机器人";
    metaEl.textContent = "尚未绑定云鲸 App 账号";
    badgeEl.className = "pill";
    badgeEl.textContent = "未绑定";
    unbindBtn.style.display = "none";
    statusBox.innerHTML = `<p class="muted sm">请在下方输入云鲸 App 手机号和密码完成绑定，支持云鲸 J3（Freo / YJCC012）及后续机型。</p>`;
    roomGrid.innerHTML = `<span class="muted sm">绑定设备并同步地图后，这里会显示你家的全部房间按钮。</span>`;
    return;
  }

  titleEl.textContent = `🤖 ${cfg.robot_name || cfg.model_label || "云鲸扫地机"}`;
  metaEl.textContent = `账号 ${cfg.phone_masked || "-"} · 型号 ${cfg.model_label || cfg.product_id || "-"} · 固件 ${cfg.firmware_version || "-"}`;
  unbindBtn.style.display = "inline-flex";
  badgeEl.className = "pill ok";
  badgeEl.textContent = st.battery != null ? `${st.state_text || "在线"} · ${st.battery}%` : (st.state_text || "已绑定");

  const dockText = st.docked === true ? "在基站内" : (st.docked === false ? "在基站外" : "未知");
  const noteHtml = st.mqtt_note ? `<div class="muted xs mt-10">提示：${esc(st.mqtt_note)}</div>` : "";
  statusBox.innerHTML = `
    <div class="list-row">
      <div>
        <div style="font-weight:600;font-size:15px">${esc(st.state_text || "已绑定，点击右上角「刷新实时状态」读取实时电量")}</div>
        <div class="muted xs mt-10">实时电量：${st.battery != null ? `${st.battery}%` : "待刷新"} · 基站位置：${dockText} · 地图 ID：${cfg.map_id || 1}</div>
        ${noteHtml}
      </div>
      <span class="pill accent">语音口令：让云鲸扫地 / 去扫客厅 / 回基站</span>
    </div>
  `;

  const rooms = cfg.rooms || [];
  if (rooms.length === 0) {
    roomGrid.innerHTML = `<span class="muted sm">暂未获取到房间列表，请点击右上角「同步房间地图」。</span>`;
  } else {
    roomGrid.innerHTML = rooms.map((r) => {
      const sel = state.selectedVacRooms.has(r.name);
      return `<button class="btn ${sel ? "primary" : "ghost"} sm" onclick="toggleVacuumRoom(${esc(JSON.stringify(r.name))})">${sel ? "✓ " : ""}${esc(r.name)}</button>`;
    }).join("");
  }

  if (Array.isArray(st.consumables) && st.consumables.length > 0) {
    consBox.innerHTML = st.consumables.map((c) => `
      <div class="list-row">
        <div>
          <div style="font-weight:600">${esc(c.name)}</div>
          <div class="muted xs">${c.remaining_hours ? `预计剩余约 ${c.remaining_hours} 小时` : (esc(c.subtitle) || "")}</div>
        </div>
        <span class="pill ${c.remaining_percent <= 15 ? "down" : "ok"}">${c.remaining_percent}%</span>
      </div>
    `).join("");
  }
}

function toggleVacuumRoom(name) {
  if (state.selectedVacRooms.has(name)) state.selectedVacRooms.delete(name);
  else state.selectedVacRooms.add(name);
  renderVacuumView(state.narwal);
}

async function loadVacuumPage() {
  const cfg = await api("/api/narwal/config");
  if (!cfg.ok) return;
  renderVacuumView(cfg);
  if (cfg.configured) {
    refreshVacuumLive(true);
  }
}

async function refreshVacuumLive(includeConsumables = true) {
  try {
    const res = await api(`/api/narwal/status?consumables=${includeConsumables ? "1" : "0"}`);
    if (res.ok) {
      renderVacuumView(res, res.status || null);
      toast("云鲸实时状态已更新");
    } else if (res.message) {
      toast(res.message);
    }
  } catch (err) {
    toast("刷新状态失败：" + err.message);
  }
}

async function saveNarwalConfig() {
  const phone = document.getElementById("vacPhone").value.trim();
  const password = document.getElementById("vacPass").value;
  const msgEl = document.getElementById("vacBindMsg");
  const btn = document.getElementById("vacBindBtn");
  if (!phone) {
    msgEl.textContent = "请先填写云鲸 App 注册手机号";
    return;
  }
  btn.disabled = true;
  msgEl.textContent = "正在登录云鲸云端并发现机器人，请稍候...";
  try {
    const res = await api("/api/narwal/config", {
      method: "PUT",
      body: { phone, password, area_code: "86", country_code: "CN" },
    });
    if (!res.ok) {
      msgEl.textContent = res.message || "绑定失败";
      toast(res.message || "绑定失败");
      return;
    }
    document.getElementById("vacPass").value = "";
    msgEl.textContent = res.message || "绑定成功";
    toast(res.message || "绑定成功");
    renderVacuumView(res, res.last_status || null);
  } catch (err) {
    msgEl.textContent = "绑定异常：" + err.message;
  } finally {
    btn.disabled = false;
  }
}

async function clearNarwalConfig() {
  if (!confirm("确认解除云鲸扫地机账号绑定吗？")) return;
  const res = await api("/api/narwal/config", { method: "DELETE" });
  if (res.ok) {
    state.selectedVacRooms.clear();
    toast(res.message || "已解绑");
    renderVacuumView(res);
  }
}

async function runVacuumAction(action, extra = {}) {
  try {
    toast("正在发送云鲸指令...");
    const res = await api("/api/narwal/action", {
      method: "POST",
      body: Object.assign({ action }, extra),
    });
    toast(res.message || (res.ok ? "执行成功" : "执行失败"));
    if (res.ok && action === "refresh_rooms") {
      await loadVacuumPage();
    }
  } catch (err) {
    toast("执行失败：" + err.message);
  }
}

async function startSelectedRoomsClean() {
  const rooms = Array.from(state.selectedVacRooms);
  if (rooms.length === 0) {
    toast("请先点击选择至少一个房间");
    return;
  }
  const mode = document.getElementById("vacRoomMode").value || "smart";
  await runVacuumAction("start_clean", { rooms, mode });
}

document.getElementById("logoutBtn").addEventListener("click", async () => {
  try { await api("/api/auth/logout", { method: "POST" }); } catch (_) {}
  showLogin();
});

document.getElementById("globalRefreshBtn").addEventListener("click", () => loadCurrentPage());
document.getElementById("menuToggleBtn").addEventListener("click", () => {
  document.getElementById("sidebar").classList.toggle("open");
});

document.getElementById("navMenu").addEventListener("click", (e) => {
  const btn = e.target.closest(".nav-item");
  if (btn && btn.dataset.page) navigate(btn.dataset.page);
});

document.getElementById("hubSubTabs").addEventListener("click", (e) => {
  const btn = e.target.closest(".sub-tab");
  if (!btn) return;
  const sub = btn.dataset.sub;
  document.querySelectorAll(".sub-tab").forEach((b) => b.classList.toggle("active", b.dataset.sub === sub));
  document.querySelectorAll(".sub-panel").forEach((p) => p.classList.toggle("active", p.id === "hub-sub-" + sub));
});

(async function boot() {
  localStorage.removeItem("hc_token");
  try {
    const me = await api("/api/auth/me");
    if (me && me.ok) {
      showApp(me.username, me.insecure_username);
      navigate(location.pathname.startsWith("/tv") ? "sourcehub" : "overview");
      return;
    }
  } catch (_) {}
  showLogin();
})();
