/* ShadoWRT 旁路由控制台 — 功能实现
 * 外观与交互完全基于上游 HyperGlass 设计系统（styles.css + theme-init.js），
 * 不携带任何自定义组件样式；外壳与视口算法对齐社区插件市场 / WebDAV 文件桥。
 */
(function () {
'use strict';

const doc = document;
const byId = id => doc.getElementById(id);
const client = window.XiaomiPluginClient;
const VERSION = '1.0.5';
const API_BASE = window.__MICRO_APP_PUBLIC_PATH__ || document.baseURI;

let toastTimer = null, busy = false;
let statusData = null, configData = null, auditData = [];
let auditPage = 1, pollTimer = null, configLoaded = false;
const AUDIT_SIZE = 8;

/* ---------- 上游外壳通道与桌面视口高度算法 ---------- */

function detectChannel() {
  const path = (window.location && window.location.pathname) || '';
  const proto = ((window.location && window.location.protocol) || '').toLowerCase();
  const base = (doc.querySelector('meta[name="plugin-base-path"]') || {}).content || '';
  if (window.__MICRO_APP_ENVIRONMENT__ || window.__MICRO_APP_PUBLIC_PATH__ ||
      proto === 'file:' || /^\/[A-Za-z]:\/plugin\//.test(path) || /^\/[A-Za-z]:\/plugin\//.test(base)) {
    return 'desktop_micro_app';
  }
  if (/(\/plugin\/[^/]+\/pluginhub)(?:\/|$)/.test(path) ||
      /^\/plugin\/u?\d+\/xmhub[a-z0-9]+(?:\/|$)/.test(path) || base.startsWith('/plugin/')) {
    return 'mobile_app_webview';
  }
  return 'lan_browser';
}

function channelLabel(mode) {
  if (mode === 'desktop_micro_app') return '小米桌面客户端';
  if (mode === 'mobile_app_webview') return '小米手机端';
  return '局域网直连';
}

function parentOf(node) {
  return node.assignedSlot || node.parentElement || (node.getRootNode && node.getRootNode().host) || null;
}

function installViewport(shell, mode) {
  const apply = () => {
    if (mode !== 'desktop_micro_app') {
      shell.style.removeProperty('--hg-desktop-viewport-height');
      return;
    }
    const ancestors = [];
    for (let n = parentOf(shell); n; n = parentOf(n)) ancestors.push(n);
    const vv = window.visualViewport;
    const rect = shell.getBoundingClientRect();
    const top = (vv && vv.offsetTop) || 0;
    let bottom = top + ((vv && vv.height) || window.innerHeight);
    for (const node of ancestors) {
      const cs = window.getComputedStyle(node);
      if (cs.overflowY === 'visible' || !node.offsetHeight) continue;
      const r = node.getBoundingClientRect();
      const scale = r.height / node.offsetHeight;
      bottom = Math.min(bottom, r.top + (node.clientTop + node.clientHeight) * scale);
    }
    const scale = shell.offsetHeight ? rect.height / shell.offsetHeight : 1;
    const height = Math.max(0, Math.floor((bottom - Math.max(top, rect.top)) / (scale || 1)));
    shell.style.setProperty('--hg-desktop-viewport-height', height + 'px');
  };
  let frame = 0;
  const schedule = () => {
    if (frame) return;
    frame = window.requestAnimationFrame(() => { frame = 0; apply(); });
  };
  apply();
  if (window.ResizeObserver) {
    const ro = new ResizeObserver(schedule);
    let n = parentOf(shell);
    for (let guard = 0; n && guard < 12; n = parentOf(n), guard++) {
      ro.observe(n);
      n.addEventListener('scroll', schedule, { passive: true });
    }
    ro.observe(shell);
  }
  window.addEventListener('resize', schedule);
  if (window.visualViewport) {
    window.visualViewport.addEventListener('resize', schedule);
    window.visualViewport.addEventListener('scroll', schedule);
  }
  window.setInterval(schedule, 800);
}

function initShell() {
  const shell = byId('shadowrtAppShell');
  if (!shell) return;
  const mode = detectChannel();
  shell.setAttribute('data-host-channel', mode);
  const port = byId('shadowrtScrollport');
  if (mode !== 'desktop_micro_app' && port) {
    const anchor = byId('toastHost') || null;
    while (port.firstChild) shell.insertBefore(port.firstChild, anchor);
    port.remove();
  }
  installViewport(shell, mode);
  const strip = byId('stripChannel');
  if (strip) strip.textContent = '通道：' + channelLabel(mode);
}

/* ---------- 通用工具 ---------- */

function timer(callback, delay) {
  return client ? client.setTimer(callback, delay) : setTimeout(callback, delay);
}
function clearTimer(handle) {
  if (client) client.clearTimer(handle); else clearTimeout(handle);
}
function esc(text) {
  return String(text == null ? '' : text).replace(/[&<>"']/g, c => (
    {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function icon(name, size) {
  const paths = {
    check: '<polyline points="20 6 9 17 4 12"></polyline>',
    alert: '<path d="M10.29 3.86L1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"></path><line x1="12" y1="9" x2="12" y2="13"></line><line x1="12" y1="17" x2="12.01" y2="17"></line>',
    clock: '<circle cx="12" cy="12" r="10"></circle><polyline points="12 6 12 12 16 14"></polyline>',
    link: '<path d="M10 13a5 5 0 0 0 7.54.54l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71"></path><path d="M14 11a5 5 0 0 0-7.54-.54l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71"></path>',
    copy: '<rect x="9" y="9" width="13" height="13" rx="2" ry="2"></rect><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"></path>',
    edit: '<path d="M17 3a2.828 2.828 0 1 1 4 4L7.5 20.5 2 22l1.5-5.5L17 3z"></path>',
    download: '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"></path><polyline points="7 10 12 15 17 10"></polyline><line x1="12" y1="15" x2="12" y2="3"></line>',
    trash: '<polyline points="3 6 5 6 21 6"></polyline><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"></path>',
  };
  return '<svg width="' + (size || 15) + '" height="' + (size || 15) +
    '" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
    (paths[name] || paths.clock) + '</svg>';
}
function pill(text, tone) {
  const cls = tone === 'ok' ? 'hg-pill-ok'
    : tone === 'warn' ? 'hg-pill-warn'
    : tone === 'danger' ? 'hg-pill-danger'
    : tone === 'system' ? 'hg-pill-system' : 'hg-pill-neutral';
  return '<span class="hg-dm-status-pill ' + cls + '">' + esc(text) + '</span>';
}
function infoRow(label, value) {
  return '<div class="hg-plugin-info-row"><span>' + esc(label) + '</span><span>' + value + '</span></div>';
}
function showError(message, target) {
  const box = byId(target || 'error');
  if (!box) return;
  if (message) { box.textContent = message; box.hidden = false; }
  else { box.textContent = ''; box.hidden = true; }
}
function showPending(message) {
  const box = byId('pending');
  if (!box) return;
  if (message) { box.textContent = message; box.hidden = false; }
  else { box.textContent = ''; box.hidden = true; }
}
function notify(message, error) {
  clearTimer(toastTimer);
  const host = byId('toastHost');
  const toast = byId('toast');
  toast.querySelector('.hg-toast-text').textContent = message;
  toast.className = 'hg-toast-banner ' + (error ? 'hg-modal-warn-box is-entering' : 'hg-modal-info-box is-entering');
  host.hidden = false;
  toastTimer = timer(() => { host.hidden = true; }, error ? 12000 : 6000);
}

async function api(action, data) {
  const controller = new AbortController();
  const guard = timer(() => controller.abort(), 60000);
  try {
    const options = { method: 'POST', credentials: 'include', cache: 'no-store',
      headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data || {}),
      signal: controller.signal };
    const response = await fetch(new URL('api/' + action, API_BASE), options);
    const raw = await response.text();
    let result;
    try { result = JSON.parse(raw); }
    catch (_) { throw new Error(raw.trim().startsWith('<')
      ? '接口返回了网页，请重新打开插件刷新客户端授权。'
      : '设备返回的数据格式异常，请稍后刷新。'); }
    if (!response.ok || !result.ok) throw new Error(result.error || '操作失败');
    return result;
  } finally { clearTimer(guard); }
}

/* ---------- 渲染 ---------- */

function renderOverview() {
  const st = statusData;
  if (!st) return;
  const hostOk = !!(st.host && st.host.healthy);
  const running = !!st.running;
  const dhcpOff = !st.dhcpServer;
  const guardOk = st.guard === 'active';

  byId('stripHost').textContent = '宿主网络：' + (hostOk ? '正常' : '异常');
  byId('stripState').textContent = '分身状态：' + (running ? (st.installed ? '运行中' : '启动中') : '未运行');

  let pillText = '读取中', pillTone = 'neutral';
  if (st.busy) { pillText = '任务进行中'; pillTone = 'warn'; }
  else if (!hostOk) { pillText = '宿主异常'; pillTone = 'danger'; }
  else if (!dhcpOff) { pillText = '已触发地址下发保护'; pillTone = 'danger'; }
  else if (running && st.installed) { pillText = '运行中'; pillTone = 'ok'; }
  else if (running) { pillText = '启动中'; pillTone = 'warn'; }
  else { pillText = '未运行'; pillTone = 'neutral'; }
  byId('ovPill').className = 'hg-dm-status-pill ' + (
    pillTone === 'ok' ? 'hg-pill-ok' : pillTone === 'warn' ? 'hg-pill-warn'
    : pillTone === 'danger' ? 'hg-pill-danger' : 'hg-pill-neutral');
  byId('ovPill').textContent = pillText;

  byId('ovMetrics').innerHTML = [
    infoRow('NAS 自身联网', hostOk ? pill('正常', 'ok') : pill('异常，正在自动还原', 'danger')),
    infoRow('NAS 地址与网关', '<span class="hg-tabular-nums">' +
      esc(st.host ? (st.host.ip + ' · 网关 ' + st.host.gateway) : '—') + '</span>'),
    infoRow('分身运行状态', running ? pill(st.installed ? '运行中' : '启动中', st.installed ? 'ok' : 'warn')
      : pill('未运行', 'neutral')),
    infoRow('地址下发保护', dhcpOff ? pill('已关闭（仅主路由分配地址）', 'ok')
      : pill('检测到下发，已触发自动还原', 'danger')),
    infoRow('网络看护', guardOk ? pill('已开启', 'ok') : pill('未开启', 'warn')),
    infoRow('镜像状态', pill((st.image && st.image.official) ? '官方原版已就绪'
      : (st.image && st.image.public) ? '公开镜像已就绪' : '尚未获取',
      (st.image && (st.image.official || st.image.public)) ? 'ok' : 'neutral')),
  ].join('');

  const ct = st.container || {};
  const url = ct.luciUrl || '';
  const ipText = url ? url.replace(/^https?:\/\//, '').replace(/\/$/, '') : '';
  const linkHtml = (url && ct.luciReachable)
    ? '<a href="' + esc(url) + '" target="_blank" rel="noopener noreferrer" style="color:inherit;text-decoration:underline">' +
      esc(ipText) + '</a>'
    : '<span class="hg-tabular-nums">' + esc(ipText || '未获取地址') + '</span>';
  const actions = [
    '<div class="hg-wb-actions">',
    pill(running ? '运行中' : '已停止', running ? 'ok' : 'neutral'),
    '<button type="button" class="hg-btn hg-btn-glass hg-btn-sm" data-edit-instance title="编辑分身设置">' + icon('edit', 14) + ' 编辑</button>',
    '</div>',
  ].join('');
  const extras = [
    (url && ct.luciReachable)
      ? '<a class="hg-btn hg-btn-glass hg-btn-sm" href="' + esc(url) + '" target="_blank" rel="noopener noreferrer">打开管理页面</a>' : '',
    ct.ip ? '<button type="button" class="hg-btn hg-btn-glass hg-btn-sm" data-copy="' + esc(url) + '" title="复制地址">' + icon('copy', 14) + '</button>' : '',
  ].filter(Boolean).join(' ');
  byId('shInstanceRows').innerHTML =
    '<div class="hg-plugin-info-row">' +
      '<div class="hg-plugin-head-meta">' +
        '<strong>' + esc(ct.name || 'shadowrt1') + '</strong>' +
        '<div class="hg-plugin-kicker">' +
          '地址：' + linkHtml +
          (ct.mac ? ' · 独立标识：' + esc(ct.mac) : '') +
          (extras ? ' ' + extras : '') +
          (ct.luciUrl && !ct.luciReachable && running ? '（页面尚未就绪，稍后刷新）' : '') +
        '</div>' +
      '</div>' + actions +
    '</div>';

  if (st.busy && st.progress && st.progress.message) {
    showPending(st.progress.message);
  } else {
    showPending('');
  }
  const err = byId('error');
  if (!err.hidden && st.busy === false) showError('');
  renderImages();
  renderAudit();
}

function renderImages() {
  const st = statusData;
  if (!st) return;
  const infos = st.images || {};
  const busy = !!st.busy;
  const prog = st.progress || {};
  const items = [
    { key: 'official', title: '官方原版（默认）', desc: '原厂系统，没有预装额外插件' },
    { key: 'public', title: '公开镜像（快速）', desc: '第三方一键拉取镜像，含预置插件' },
  ];
  byId('imageRows').innerHTML = items.map(item => {
    const info = infos[item.key] || {};
    const ready = !!info.ready;
    const status = ready ? pill('已就绪', 'ok') : pill('未下载', 'neutral');
    const meta = ready
      ? esc(info.sizeMB ? info.sizeMB + ' MB' : '') +
        (info.created ? ' · ' + esc(info.created.replace('T', ' ')) : '') +
        (info.backupMB ? ' · 机械盘备份 ' + esc(info.backupMB) + ' MB' : '')
      : esc(item.desc) + (info.backupMB ? ' · 机械盘备份 ' + esc(info.backupMB) + ' MB' : '');
    const btns = ready
      ? '<button type="button" class="hg-btn hg-btn-glass hg-btn-sm" data-image-backup="' + item.key + '"' +
        (busy ? ' disabled' : '') + '>' + icon('download', 14) + ' 备份到机械盘</button>' +
        '<button type="button" class="hg-btn hg-btn-glass hg-btn-sm" data-image-delete="' + item.key + '"' +
        (busy ? ' disabled' : '') + '>' + icon('trash', 14) + ' 删除</button>'
      : '<button type="button" class="hg-btn hg-btn-glass hg-btn-sm" data-image-download="' + item.key + '"' +
        (busy ? ' disabled' : '') + '>' + icon('download', 14) + ' 下载</button>';
    return infoRow(item.title + ' · ' + meta,
      '<div class="hg-wb-actions">' + status + btns + '</div>');
  }).join('');

  const box = byId('imageProgress');
  const show = busy && prog.task === 'prepare_image';
  box.hidden = !show;
  if (show) {
    const pct = Math.max(0, Math.min(100, Number(prog.percent) || 0));
    byId('imgProgressLabel').textContent = prog.message || '准备中…';
    byId('imgProgressText').textContent = pct + '%';
    byId('imgProgressFill').style.width = pct + '%';
    byId('imgProgressCaption').textContent =
      '下载或导入可能耗时数分钟，可离开本页稍后回来查看。';
  }
}

function renderAudit() {
  const total = auditData.length;
  const pages = Math.max(1, Math.ceil(total / AUDIT_SIZE));
  if (auditPage > pages) auditPage = pages;
  const slice = auditData.slice((auditPage - 1) * AUDIT_SIZE, auditPage * AUDIT_SIZE);
  const rows = slice.length ? slice.map(item =>
    infoRow(item.time + ' · ' + item.action,
      esc(item.detail) + ' ' + pill(item.result || '成功',
        item.result === '失败' ? 'danger' : 'ok'))
  ) : ['<p class="hg-field-hint">暂无操作记录</p>'];
  let pager = '';
  if (pages > 1) {
    pager = '<div class="hg-wb-toolbar"><span class="hg-field-hint">第 ' + auditPage + ' / ' + pages + ' 页</span>' +
      '<div class="hg-wb-actions">' +
      '<button type="button" class="hg-btn hg-btn-glass hg-btn-sm" data-audit-page="' + (auditPage - 1) + '"' +
      (auditPage <= 1 ? ' disabled' : '') + '>上一页</button>' +
      '<button type="button" class="hg-btn hg-btn-glass hg-btn-sm" data-audit-page="' + (auditPage + 1) + '"' +
      (auditPage >= pages ? ' disabled' : '') + '>下一页</button>' +
      '</div></div>';
  }
  byId('auditRows').innerHTML = rows.join('') + pager;
}

function renderConfig() {
  const cfg = (configData && configData.config) || {};
  byId('cfgIpMode').value = cfg.ipMode || 'static';
  byId('cfgIp').value = cfg.ip || '10.20.3.11';
  byId('cfgGateway').value = cfg.gateway || '10.20.0.1';
  byId('cfgDns').value = cfg.dns || '10.20.0.1';
  byId('cfgImageMode').value = cfg.imageMode || 'official';
  byId('staticIpWrap').hidden = byId('cfgIpMode').value !== 'static';
  byId('pwdHint').textContent = configData && configData.config && configData.config.passwordSet
    ? '已设置分身后台密码；留空则沿用原密码，填写新密码会覆盖。'
    : '只用于登录分身后台，至少 8 位；首次安装必填，保存后不会在页面回显。';
  byId('cfgPassword').value = '';
  const st = statusData;
  byId('cfgPill').textContent = st && st.installed ? '已安装' : '未安装';
  byId('cfgPill').className = 'hg-dm-status-pill ' + (st && st.installed ? 'hg-pill-ok' : 'hg-pill-neutral');
}

function renderCapabilities() {
  const cap = window.__shadowrtCaps;
  if (!cap) return;
  const imageText = cap.imageMode === 'public' ? '公开镜像（一键快速）' : '官方原版（默认）';
  byId('capResult').innerHTML = [
    infoRow('NAS 网口', '<span class="hg-tabular-nums">' + esc(cap.nic || '—') + '</span>'),
    infoRow('NAS 当前地址', '<span class="hg-tabular-nums">' + esc(cap.hostIp || '—') + '</span>'),
    infoRow('容器运行环境', cap.docker ? pill('已就绪', 'ok') : pill('未就绪', 'danger')),
    infoRow('内核桥接支持', cap.bridge ? pill('支持', 'ok') : pill('不支持', 'danger')),
    infoRow('安装前网络快照', cap.baseline ? pill('已保存', 'ok') : pill('安装时自动保存', 'neutral')),
    infoRow('默认镜像来源', esc(imageText)),
    infoRow('分身数据目录', '<span class="hg-tabular-nums">' + esc(cap.dataDir || '—') + '</span>'),
    infoRow('系统版本', '<span class="hg-tabular-nums">' + esc(cap.kernel || '—') + '</span>'),
  ].join('') + (cap.instances || []).map(inst =>
    infoRow('历史分身数据 · ' + esc(inst.dataDir),
      (inst.current ? pill('当前实例', 'ok') :
        '<button type="button" class="hg-btn hg-btn-glass hg-btn-sm" data-adopt="' +
        esc(inst.dataDir) + '">接管并载入配置</button>') +
      (inst.hasImageBackup ? ' ' + pill('含离线镜像', 'ok') : '') +
      (inst.hasConfig ? ' ' + pill('含历史配置', 'ok') : ''))
  ).join('');
}

async function loadCleanupPreview() {
  const box = byId('cleanupPreview');
  if (!box) return;
  try {
    const data = await api('cleanup_preview');
    const containers = data.containers || [];
    const images = data.images || [];
    const rows = [
      infoRow('将删除的相关容器', containers.length
        ? containers.map(c => esc(c.name) + '（' + esc(c.reason) + '）').join('；')
        : '<span class="hg-field-hint">未发现相关容器</span>'),
      infoRow('将删除的相关镜像', images.length
        ? '<span class="hg-tabular-nums">' + images.map(esc).join('；') + '</span>'
        : '<span class="hg-field-hint">未发现相关镜像</span>'),
      infoRow('将保留的机械盘数据', '<span class="hg-tabular-nums">' +
        esc(data.dataDir || '—') + '</span>'),
    ];
    box.innerHTML = rows.join('');
    byId('uninstallPill').textContent = containers.length || images.length
      ? '发现 ' + containers.length + ' 个容器 · ' + images.length + ' 个镜像' : '无可清理资源';
  } catch (exc) {
    box.innerHTML = '<p class="hg-field-hint">' + esc(exc.message || '识别失败，请刷新重试') + '</p>';
  }
}

/* ---------- 事件与轮询 ---------- */

function setBusy(flag) {
  busy = flag;
  ['btnSaveConfig', 'btnPrepare', 'btnInstall', 'btnUninstall',
   'btnStart', 'btnStop', 'btnRestart', 'btnRollback', 'btnCleanup',
   'editSaveOnly', 'editSaveRestart'].forEach(id => {
    const el = byId(id);
    if (el) el.disabled = flag;
  });
}

async function runAction(action, data, message) {
  if (busy) return;
  try {
    showError('');
    if (message) showPending(message);
    setBusy(true);
    const res = await api(action, data || {});
    if (res && res.message) notify(res.message);
    await refreshAll();
  } catch (exc) {
    showError(exc.message || '操作失败');
    notify(exc.message || '操作失败', true);
  } finally {
    setBusy(false);
    await refreshAll();
  }
}

function switchPage(page) {
  doc.querySelectorAll('[data-page]').forEach(btn => {
    const active = btn.getAttribute('data-page') === page;
    btn.classList.toggle('is-active', active);
    if (active) btn.setAttribute('aria-current', 'page');
    else btn.removeAttribute('aria-current');
  });
  doc.querySelectorAll('.page').forEach(section => {
    const active = section.id === 'page-' + page;
    section.classList.toggle('is-active', active);
    section.hidden = !active;
  });
  if (window.scrollTo) window.scrollTo(0, 0);
  const port = byId('shadowrtScrollport');
  if (port) port.scrollTop = 0;
  if (page === 'uninstall') loadCleanupPreview();
}

function closeInstanceEditor() {
  byId('instanceEditor').hidden = true;
}

function openInstanceEditor() {
  const cfg = (configData && configData.config) || {};
  byId('editIpMode').value = cfg.ipMode || 'static';
  byId('editIp').value = cfg.ip || '10.20.3.11';
  byId('editGateway').value = cfg.gateway || '10.20.0.1';
  byId('editDns').value = cfg.dns || '10.20.0.1';
  byId('editImageMode').value = cfg.imageMode || 'official';
  byId('editStaticIpWrap').hidden = byId('editIpMode').value !== 'static';
  byId('editPassword').value = '';
  byId('instanceEditor').hidden = false;
}

function collectInstancePayload() {
  const payload = {
    ipMode: byId('editIpMode').value,
    ip: byId('editIp').value.trim(),
    gateway: byId('editGateway').value.trim(),
    dns: byId('editDns').value.trim(),
    imageMode: byId('editImageMode').value,
  };
  const pwd = byId('editPassword').value;
  if (pwd) payload.password = pwd;
  return payload;
}

async function refreshAll() {
  try {
    const [st, cfg, aud] = await Promise.all([
      api('status'), api('get_config'), api('audit')]);
    statusData = st;
    configData = cfg;
    auditData = (aud && aud.entries) || [];
    renderOverview();
    if (!configLoaded) {
      renderConfig();
      configLoaded = true;
    } else {
      byId('cfgPill').textContent = st.installed ? '已安装' : '未安装';
      byId('cfgPill').className = 'hg-dm-status-pill ' + (st.installed ? 'hg-pill-ok' : 'hg-pill-neutral');
    }
    if (st.busy !== undefined) {
      if (pollTimer) clearTimer(pollTimer);
      pollTimer = timer(refreshAll, st.busy ? 2000 : 6000);
    }
  } catch (exc) {
    showError(exc.message || '读取状态失败');
    if (pollTimer) clearTimer(pollTimer);
    pollTimer = timer(refreshAll, 8000);
  }
}

function bindEvents() {
  doc.addEventListener('click', async ev => {
    const tab = ev.target.closest('[data-page]');
    if (tab) { switchPage(tab.getAttribute('data-page')); return; }
    const pager = ev.target.closest('[data-audit-page]');
    if (pager && !pager.disabled) {
      auditPage = parseInt(pager.getAttribute('data-audit-page'), 10) || 1;
      renderAudit();
      return;
    }
    const copy = ev.target.closest('[data-copy]');
    if (copy) {
      const text = copy.getAttribute('data-copy') || '';
      try {
        if (navigator.clipboard && navigator.clipboard.writeText) {
          await navigator.clipboard.writeText(text);
        } else {
          const ta = doc.createElement('textarea');
          ta.value = text; doc.body.appendChild(ta); ta.select();
          doc.execCommand('copy'); ta.remove();
        }
        notify('已复制分身地址：' + text);
      } catch (_) { notify('复制失败，请长按地址手动复制', true); }
      return;
    }
    if (ev.target.closest('[data-edit-instance]')) { openInstanceEditor(); return; }
    if (ev.target.closest('[data-instance-close]')) { closeInstanceEditor(); return; }
    const adopt = ev.target.closest('[data-adopt]');
    if (adopt && !adopt.disabled) {
      const dir = adopt.getAttribute('data-adopt') || '';
      if (window.confirm('确认接管历史分身数据？\n' + dir + '\n当前配置将被该历史实例的配置替换。')) {
        runAction('adopt_instance', { dataDir: dir }, '正在载入历史分身配置…').then(() => {
          configLoaded = false;
          api('capabilities').then(cap => {
            window.__shadowrtCaps = cap;
            renderCapabilities();
          }).catch(() => {});
        });
      }
      return;
    }
    const bk = ev.target.closest('[data-image-backup]');
    if (bk && !bk.disabled) {
      runAction('backup_image', { imageMode: bk.getAttribute('data-image-backup') },
                '正在把镜像备份到机械盘，约需 1–2 分钟…');
      return;
    }
    const dl = ev.target.closest('[data-image-download]');
    if (dl && !dl.disabled) {
      runAction('prepare_image', { imageMode: dl.getAttribute('data-image-download') },
                '已开始下载，进度见下方进度条…');
      return;
    }
    const del = ev.target.closest('[data-image-delete]');
    if (del && !del.disabled) {
      const mode = del.getAttribute('data-image-delete');
      const name = mode === 'public' ? '公开镜像' : '官方原版镜像';
      if (window.confirm('确认删除「' + name + '」？不会删除分身配置和硬盘数据。')) {
        runAction('delete_image', { imageMode: mode }, '正在删除镜像…');
      }
    }
  });

  byId('refresh').addEventListener('click', () => refreshAll());
  byId('btnRefreshImages').addEventListener('click', () => refreshAll());
  byId('loadAudit').addEventListener('click', async () => {
    try { const r = await api('audit'); auditData = r.entries || []; renderAudit(); }
    catch (exc) { showError(exc.message); }
  });
  byId('cfgIpMode').addEventListener('change', () => {
    byId('staticIpWrap').hidden = byId('cfgIpMode').value !== 'static';
  });
  byId('editIpMode').addEventListener('change', () => {
    byId('editStaticIpWrap').hidden = byId('editIpMode').value !== 'static';
  });

  byId('btnSaveConfig').addEventListener('click', () => {
    const payload = {
      ipMode: byId('cfgIpMode').value,
      ip: byId('cfgIp').value.trim(),
      gateway: byId('cfgGateway').value.trim(),
      dns: byId('cfgDns').value.trim(),
      imageMode: byId('cfgImageMode').value,
    };
    const pwd = byId('cfgPassword').value;
    if (pwd) payload.password = pwd;
    runAction('save_config', payload, '正在保存配置…').then(() => {
      byId('cfgPassword').value = '';
    });
  });
  byId('btnPrepare').addEventListener('click', () =>
    runAction('prepare_image', {}, '正在准备镜像…'));
  byId('btnInstall').addEventListener('click', () =>
    runAction('install', {}, '正在安装并启动分身，请耐心等待…'));
  byId('btnUninstall').addEventListener('click', () =>
    runAction('uninstall', {}, '正在卸载并还原宿主网络…'));
  byId('btnStart').addEventListener('click', () =>
    runAction('start', {}, '正在启动分身…'));
  byId('btnStop').addEventListener('click', () =>
    runAction('stop', {}, '正在停止分身并还原宿主网络…'));
  byId('btnRestart').addEventListener('click', () =>
    runAction('restart', {}, '正在重启分身…'));
  byId('btnRollback').addEventListener('click', () =>
    runAction('rollback', {}, '正在恢复宿主网络…'));
  byId('btnCleanup').addEventListener('click', () => {
    if (!window.confirm('确认执行一键清理？\n将还原宿主网络，并删除所有使用 ShadoWRT 镜像的容器与镜像、清理插件状态与兜底单元；机械盘分身数据会保留。')) return;
    runAction('cleanup', {}, '正在执行一键清理，请耐心等待…');
  });

  byId('editSaveOnly').addEventListener('click', async () => {
    if (busy) return;
    await runAction('save_config', collectInstancePayload(), '正在保存分身设置…');
    closeInstanceEditor();
    byId('editPassword').value = '';
  });
  byId('editSaveRestart').addEventListener('click', async () => {
    if (busy) return;
    try {
      showError('');
      setBusy(true);
      const payload = collectInstancePayload();
      await api('save_config', payload);
      await api('restart');
      closeInstanceEditor();
      byId('editPassword').value = '';
      notify('设置已保存，正在按新配置重启分身…');
      await refreshAll();
    } catch (exc) {
      showError(exc.message || '保存并重启失败');
      notify(exc.message || '保存并重启失败', true);
    } finally {
      setBusy(false);
      await refreshAll();
    }
  });
}

async function boot() {
  initShell();
  bindEvents();
  try {
    window.__shadowrtCaps = await api('capabilities');
    renderCapabilities();
  } catch (_) { /* 状态刷新会再提示 */ }
  await refreshAll();
}

if (doc.readyState === 'loading') doc.addEventListener('DOMContentLoaded', boot);
else boot();
})();
