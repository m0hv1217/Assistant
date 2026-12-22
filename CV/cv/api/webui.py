"""简易 Web UI —— 主页面（原始画面）+ 独立 YOLO 可视化窗口"""
from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import HTMLResponse


router = APIRouter()


# ============================================================
# 主页面：原始摄像头画面 + 事件流 + YOLO 启动按钮
# ============================================================

MAIN_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<title>CV 服务监控</title>
<style>
  * { box-sizing: border-box; }
  body {
    font-family: -apple-system, "Segoe UI", "Microsoft YaHei", sans-serif;
    margin: 0; padding: 20px;
    background: #f8f9fb; color: #1f2937;
  }
  h1 { font-size: 20px; margin: 0 0 4px; }
  .subtitle { color: #9ca3af; font-size: 13px; margin-bottom: 16px; }
  .status-bar { display: flex; gap: 12px; flex-wrap: wrap; margin-bottom: 12px; }
  .stat {
    background: #fff; border: 1px solid #e5e7eb;
    border-radius: 8px; padding: 8px 14px;
    font-size: 13px; color: #6b7280;
  }
  .stat-num { color: #3b82f6; font-weight: 600; margin-left: 4px; }
  .dot {
    display: inline-block; width: 8px; height: 8px; border-radius: 50%;
    background: #d1d5db; margin-right: 6px; vertical-align: middle;
  }
  .dot.live { background: #10b981; box-shadow: 0 0 6px #10b981aa; }

  /* ---- 工具条 ---- */
  .toolbar {
    display: flex; gap: 10px; align-items: center;
    background: #fff; border: 1px solid #e5e7eb;
    border-radius: 10px; padding: 10px 14px;
    margin-bottom: 16px;
  }
  .toolbar button {
    padding: 7px 14px; border: none; border-radius: 6px;
    font-size: 13px; font-weight: 600; cursor: pointer;
    transition: background 0.15s;
  }
  #btnYoloStart { background: #3b82f6; color: #fff; }
  #btnYoloStart:hover:not(:disabled) { background: #2563eb; }
  #btnYoloStop { background: #ef4444; color: #fff; }
  #btnYoloStop:hover:not(:disabled) { background: #dc2626; }
  .toolbar button:disabled { background: #e5e7eb; color: #9ca3af; cursor: not-allowed; }
  #yoloStatus { font-size: 12px; color: #9ca3af; margin-left: auto; }

  .grid {
    display: grid; grid-template-columns: 1fr 460px; gap: 16px;
    height: calc(100vh - 260px);
  }
  .panel {
    background: #fff; border-radius: 12px; padding: 16px;
    border: 1px solid #e5e7eb; display: flex; flex-direction: column;
    overflow: hidden;
  }
  .panel h2 {
    font-size: 13px; font-weight: 600; margin: 0 0 12px;
    color: #4b5563; display: flex; justify-content: space-between;
  }
  .panel h2 .badge {
    font-size: 11px; color: #3b82f6;
    background: #eff6ff; padding: 2px 8px; border-radius: 10px;
  }

  #log {
    flex: 1; overflow-y: auto; font-size: 12px;
    font-family: "SF Mono", Consolas, monospace;
    background: #fafbfc; border-radius: 8px; padding: 10px;
  }
  #log::-webkit-scrollbar { width: 6px; }
  #log::-webkit-scrollbar-thumb { background: #e5e7eb; border-radius: 3px; }

  .event {
    padding: 6px 8px; margin-bottom: 4px; border-radius: 4px;
    border-left: 3px solid #e5e7eb; color: #4b5563;
  }
  .event.has-face { border-left-color: #10b981; background: #f0fdf4; }
  .event.has-known { border-left-color: #3b82f6; background: #eff6ff; }
  .event .time { color: #9ca3af; margin-right: 6px; }
  .event .tag { font-weight: 600; color: #1f2937; }

  #snapshot {
    width: 100%; border-radius: 8px;
    background: #111; border: 1px solid #f1f3f5;
    display: block;
  }
  .snap-meta { font-size: 11px; color: #9ca3af; margin-top: 8px; text-align: center; }

  #__toast {
    position: fixed; bottom: 24px; right: 24px;
    background: #111827; color: #fff;
    padding: 10px 16px; border-radius: 8px;
    font-size: 13px; z-index: 1000;
    opacity: 0; transition: opacity 0.2s;
    pointer-events: none;
    box-shadow: 0 10px 25px rgba(0,0,0,0.15);
    max-width: 400px;
  }
</style>
</head>
<body>
  <h1> CV 服务监控</h1>
  <div class="subtitle">Local Computer Vision Service</div>

  <div class="status-bar">
    <div class="stat">
      <span id="dot" class="dot"></span>
      <span id="conn">连接中...</span>
    </div>
    <div class="stat">事件<span class="stat-num" id="statEvents">0</span></div>
    <div class="stat">人脸<span class="stat-num" id="statFaces">0</span></div>
    <div class="stat">已注册<span class="stat-num" id="statDb">-</span></div>
  </div>

  <div class="toolbar">
    <button id="btnYoloStart">启动 YOLO 检测</button>
    <button id="btnYoloStop" disabled>停止 YOLO</button>
    <span id="yoloStatus">未启动</span>
  </div>

  <div class="grid">
    <div class="panel">
      <h2>实时事件流 <span class="badge" id="streamStatus">等待</span></h2>
      <div id="log"></div>
    </div>
    <div class="panel">
      <h2>摄像头原始画面</h2>
      <img id="snapshot" src="/snapshot" alt="snapshot"
           onerror="this.style.opacity=0.3">
      <div class="snap-meta" id="snapMeta">每 1 秒刷新</div>
    </div>
  </div>

<script>
(function() {
  const $ = id => document.getElementById(id);
  const log = $('log');

  let nEvents = 0, nFaces = 0;
  let autoScroll = true;
  let yoloWindow = null;

  log.addEventListener('scroll', () => {
    autoScroll = (log.scrollHeight - log.scrollTop - log.clientHeight) < 30;
  });

  function showToast(msg) {
    let t = $('__toast');
    if (!t) {
      t = document.createElement('div');
      t.id = '__toast';
      document.body.appendChild(t);
    }
    t.textContent = msg;
    t.style.opacity = '1';
    clearTimeout(t._timer);
    t._timer = setTimeout(() => { t.style.opacity = '0'; }, 3000);
  }

  function addEvent(ev) {
    const line = document.createElement('div');
    line.className = 'event';
    if (ev.faces && ev.faces.length > 0) {
      line.classList.add('has-face');
      if (ev.faces.some(f => f.is_known)) line.classList.add('has-known');
    }
    const t = (ev.timestamp || '').split(' ').pop();
    let detail = '';
    if (ev.faces && ev.faces.length > 0) {
      detail = ev.faces.map(f => {
        const name = f.is_known ? f.name : '陌生人';
        return name + '(' + f.similarity.toFixed(2) + ')';
      }).join(' ');
    } else {
      detail = '空';
    }
    line.innerHTML = '<span class="time">' + t + '</span>' +
                     '<span class="tag">#' + ev.frame_id + '</span> ' + detail;
    log.appendChild(line);
    while (log.children.length > 500) log.removeChild(log.firstChild);
    if (autoScroll) log.scrollTop = log.scrollHeight;
  }

  function connect() {
    const es = new EventSource('/events');
    es.onmessage = (e) => {
      try {
        const ev = JSON.parse(e.data);
        if (ev.type === 'hello') {
          $('dot').classList.add('live');
          $('conn').textContent = '已连接';
          $('streamStatus').textContent = '实时';
          return;
        }
        if (ev.type === 'frame') {
          nEvents++;
          nFaces += (ev.faces || []).length;
          $('statEvents').textContent = nEvents;
          $('statFaces').textContent = nFaces;
          addEvent(ev);
        }
      } catch (err) {}
    };
    es.onerror = () => {
      $('dot').classList.remove('live');
      $('conn').textContent = '连接断开，重试中...';
      $('streamStatus').textContent = '断开';
    };
  }

  function refreshSnapshot() {
    const img = $('snapshot');
    const newImg = new Image();
    newImg.onload = () => {
      img.src = newImg.src;
      $('snapMeta').textContent = '刷新: ' + new Date().toLocaleTimeString();
    };
    newImg.src = '/snapshot?_=' + Date.now();
  }

  async function refreshStats() {
    try {
      const r = await fetch('/stats');
      const d = await r.json();
      $('statDb').textContent = d.registered_persons;
    } catch(e) {}
  }

  // ============================================================
  // YOLO 启停
  // ============================================================
  //
  // 状态语义（来自 /yolo/status）：
  //   yolo_person = true   → YOLO 人体检测（svc.yolo）已加载
  //   annotator   = true   → 标注器（姿态/物体/人脸）已加载
  //
  // 三态显示：
  //   都 true         → "运行中（人体 + 可视化）"      绿色
  //   仅 yolo_person  → "人体就绪（可视化失败）"        黄色警告
  //   仅 annotator    → "可视化就绪（人体失败）"        黄色警告
  //   都 false        → "未启动"                        灰色
  //
  // 打开 /yolo-view 的条件：
  //   只看 annotator —— 因为窗口里的 4 张卡片（姿态/骨架/物体/人脸）
  //   全部由 annotator 产出，与 yolo_person 无关。
  // ============================================================

  async function refreshYoloStatus() {
    try {
      const r = await fetch('/yolo/status');
      const d = await r.json();
      const hasPerson = !!d.yolo_person;
      const hasAnnot = !!d.annotator;
      const running = hasPerson || hasAnnot;

      $('btnYoloStart').disabled = running;
      $('btnYoloStop').disabled  = !running;

      const st = $('yoloStatus');
      if (hasPerson && hasAnnot) {
        st.textContent = '运行中（人体 + 可视化）';
        st.style.color = '#10b981';
      } else if (hasAnnot) {
        st.textContent = '可视化就绪（人体检测失败）';
        st.style.color = '#f59e0b';
      } else if (hasPerson) {
        st.textContent = '人体检测就绪（可视化失败）';
        st.style.color = '#f59e0b';
      } else {
        st.textContent = '未启动';
        st.style.color = '#9ca3af';
      }
    } catch(e) {}
  }

  async function startYolo() {
    // 弹窗拦截规避：先同步打开一个空白窗口
    const w = window.open(
      'about:blank', 'yolo_view',
      'width=1300,height=880,scrollbars=yes,resizable=yes'
    );
    if (!w) {
      showToast('弹窗被拦截，请允许本站弹出窗口');
      return;
    }
    w.document.write(
      '<!DOCTYPE html><html><body style="font-family:sans-serif;'
      + 'padding:40px;background:#111827;color:#e5e7eb;">'
      + '<h2>正在启动 YOLO，请稍候...</h2>'
      + '<p style="color:#9ca3af">首次加载模型约需 5-15 秒</p>'
      + '</body></html>'
    );

    $('btnYoloStart').disabled = true;
    $('yoloStatus').textContent = '启动中...';
    $('yoloStatus').style.color = '#6b7280';

    try {
      const r = await fetch('/yolo/start', {method: 'POST'});
      const d = await r.json();
      const hasPerson = !!d.yolo_person;
      const hasAnnot = !!d.annotator;

      // ---------- 核心判断：只看 annotator ----------
      if (hasAnnot) {
        // 可视化可用 → 打开窗口
        w.location.href = '/yolo-view';
        yoloWindow = w;
        if (hasPerson) {
          showToast('YOLO 已启动（人体 + 可视化）');
        } else {
          showToast('可视化已启动，但人体检测失败');
        }
      } else if (hasPerson) {
        // annotator 挂，但人体检测起来了 → 不开窗口，明确告诉用户
        w.close();
        showToast('人体检测已启用，但可视化 annotator 失败（详见日志）');
      } else {
        // 都挂
        w.close();
        showToast('YOLO 启动失败：' + JSON.stringify(d));
      }
    } catch(e) {
      w.close();
      showToast('YOLO 启动异常：' + (e.message || e));
    }

    refreshYoloStatus();
  }

  async function stopYolo() {
    $('btnYoloStop').disabled = true;
    try {
      await fetch('/yolo/stop', {method: 'POST'});
      // 弹窗会自动检测到状态变化并关闭
      yoloWindow = null;
      showToast('YOLO 已停止');
    } catch(e) {
      showToast('停止失败');
    }
    refreshYoloStatus();
  }

  $('btnYoloStart').addEventListener('click', startYolo);
  $('btnYoloStop').addEventListener('click', stopYolo);

  // ---------- 启动 ----------
  connect();
  setInterval(refreshSnapshot, 1000);
  setInterval(refreshStats, 3000);
  setInterval(refreshYoloStatus, 3000);
  refreshStats();
  refreshYoloStatus();
})();
</script>
</body>
</html>
"""


# ============================================================
# 独立 YOLO 可视化窗口
# ============================================================
#
# 注意：
#   - 手部骨架（MediaPipe Hands）已从卡片列表中移除
#   - 原因：MediaPipe 依赖 TensorFlow，TF 需要 protobuf 4.x；
#           当前环境 protobuf 3.20.3（被 onnx 系列锁住，不能升）
#   - 手部检测将另开独立环境专门做
# ============================================================

YOLO_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<title>YOLO 检测结果</title>
<style>
  * { box-sizing: border-box; }
  body {
    font-family: -apple-system, "Segoe UI", "Microsoft YaHei", sans-serif;
    margin: 0; padding: 16px;
    background: #111827; color: #e5e7eb;
  }
  h1 {
    font-size: 15px; margin: 0 0 12px;
    display: flex; align-items: center; gap: 12px;
  }
  .badge {
    font-size: 11px; color: #10b981;
    background: #064e3b; padding: 2px 8px; border-radius: 10px;
  }
  .controls {
    display: flex; gap: 10px; align-items: center;
    background: #1f2937; border-radius: 8px;
    padding: 8px 12px; margin-bottom: 14px;
    font-size: 12px;
  }
  .controls label { display: flex; align-items: center; gap: 5px; cursor: pointer; }
  .controls button {
    padding: 5px 12px; border: none; border-radius: 5px;
    font-size: 12px; cursor: pointer;
    background: #374151; color: #e5e7eb;
  }
  .controls button:hover { background: #4b5563; }
  .controls button.danger { background: #b91c1c; color: #fff; }
  .controls button.danger:hover { background: #991b1b; }
  .controls .spacer { flex: 1; }
  .controls .status { color: #9ca3af; }

  .grid {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(420px, 1fr));
    gap: 14px;
  }
  .card {
    background: #1f2937; border-radius: 10px;
    padding: 10px; display: flex; flex-direction: column;
  }
  .card h3 {
    font-size: 12px; font-weight: 600; margin: 0 0 8px;
    color: #9ca3af; display: flex; justify-content: space-between;
    align-items: center;
  }
  .card h3 .hint { font-weight: 400; color: #6b7280; font-size: 11px; }
  .card img {
    width: 100%; border-radius: 6px; display: block;
    background: #0b1220; min-height: 180px; object-fit: contain;
  }
  .card .actions {
    display: flex; gap: 6px; margin-top: 8px;
  }
  .card .actions button {
    flex: 1; padding: 5px 10px; border: none; border-radius: 5px;
    font-size: 11px; cursor: pointer;
    background: #2563eb; color: #fff;
  }
  .card .actions button:hover { background: #1d4ed8; }
  .card .actions button.secondary {
    flex: 0 0 auto; background: #374151;
  }
  .card .actions button.secondary:hover { background: #4b5563; }
</style>
</head>
<body>
  <h1>
    YOLO 检测结果
    <span class="badge" id="yoloBadge">运行中</span>
  </h1>

  <div class="controls">
    <label>
      <input type="checkbox" id="autoRefresh" checked>
      自动刷新（1 秒）
    </label>
    <button onclick="refreshAll()">立即刷新</button>
    <div class="spacer"></div>
    <span class="status" id="lastUpdate">—</span>
    <button class="danger" onclick="stopYolo()">停止 YOLO</button>
  </div>

  <div class="grid" id="grid"></div>

<script>
(function() {
  const $ = id => document.getElementById(id);

  // 4 张卡片 —— 手部骨架已移除（MediaPipe 兼容问题，另开环境处理）
  const CARDS = [
    { route: '/snapshot/pose',     key: 'pose',     title: '姿态叠加图（彩色骨架）',      filename: 'pose_overlay.jpg' },
    { route: '/snapshot/skeleton', key: 'skeleton', title: '纯骨架图（ControlNet 参考）',  filename: 'skeleton.jpg' },
    { route: '/snapshot/objects',  key: 'objects',  title: '物体检测（COCO 80 类）',       filename: 'objects.jpg' },
    { route: '/snapshot/faces',    key: 'faces',    title: '人脸检测（框 + 属性）',        filename: 'faces.jpg' },
  ];

  // 构造卡片
  function buildCards() {
    const grid = $('grid');
    grid.innerHTML = '';
    for (const c of CARDS) {
      const card = document.createElement('div');
      card.className = 'card';
      card.id = 'card-' + c.key;
      card.innerHTML = `
        <h3>
          ${c.title}
          <span class="hint" id="hint-${c.key}">—</span>
        </h3>
        <img id="img-${c.key}" alt="${c.title}">
        <div class="actions">
          <button data-dl="${c.route}" data-fn="${c.filename}">下载图片</button>
          <button class="secondary" data-open="${c.route}">新窗口打开</button>
        </div>
      `;
      grid.appendChild(card);
    }

    grid.querySelectorAll('button[data-dl]').forEach(btn => {
      btn.addEventListener('click', () => {
        downloadImage(btn.dataset.dl, btn.dataset.fn);
      });
    });
    grid.querySelectorAll('button[data-open]').forEach(btn => {
      btn.addEventListener('click', () => {
        window.open(btn.dataset.open + '?_=' + Date.now(), '_blank');
      });
    });
  }

  async function downloadImage(route, filename) {
    try {
      const r = await fetch(route + '?_=' + Date.now());
      if (!r.ok) {
        alert('图片尚未就绪');
        return;
      }
      const blob = await r.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
    } catch(e) {
      alert('下载失败：' + e);
    }
  }

  function refreshOne(route, key) {
    const img = document.getElementById('img-' + key);
    const hint = document.getElementById('hint-' + key);
    if (!img) return;
    const url = route + '?_=' + Date.now();
    const tmp = new Image();
    tmp.onload = () => {
      img.src = url;
      img.style.opacity = 1;
      if (hint) hint.textContent = new Date().toLocaleTimeString();
    };
    tmp.onerror = () => {
      img.style.opacity = 0.35;
      if (hint) hint.textContent = '未就绪';
    };
    tmp.src = url;
  }

  function refreshAll() {
    for (const c of CARDS) refreshOne(c.route, c.key);
    $('lastUpdate').textContent = '更新: ' + new Date().toLocaleTimeString();
  }

  async function checkStatus() {
    try {
      const r = await fetch('/yolo/status');
      const d = await r.json();
      const running = d.yolo_person || d.annotator;
      $('yoloBadge').textContent = running ? '运行中' : '已停止';
      $('yoloBadge').style.color = running ? '#10b981' : '#ef4444';
      $('yoloBadge').style.background = running ? '#064e3b' : '#7f1d1d';
      if (!running) {
        setTimeout(() => window.close(), 800);
      }
    } catch(e) {}
  }

  async function stopYolo() {
    try { await fetch('/yolo/stop', {method: 'POST'}); } catch(e) {}
    setTimeout(() => window.close(), 300);
  }

  let timer = null;
  function startTimer() {
    if (timer) clearInterval(timer);
    timer = setInterval(refreshAll, 1000);
  }
  function stopTimer() {
    if (timer) { clearInterval(timer); timer = null; }
  }

  $('autoRefresh').addEventListener('change', e => {
    if (e.target.checked) startTimer(); else stopTimer();
  });

  // 暴露给 inline onclick
  window.refreshAll = refreshAll;
  window.stopYolo = stopYolo;

  buildCards();
  refreshAll();
  checkStatus();
  setInterval(checkStatus, 3000);
  startTimer();
})();
</script>
</body>
</html>
"""


# ============================================================
# 路由
# ============================================================

@router.get("/", response_class=HTMLResponse, include_in_schema=False)
def webui():
    """主页面：原始摄像头画面 + 事件流 + YOLO 启动按钮"""
    return MAIN_HTML


@router.get("/yolo-view", response_class=HTMLResponse, include_in_schema=False)
def yolo_view():
    """独立 YOLO 可视化窗口（由主页面『启动 YOLO』按钮弹出）"""
    return YOLO_HTML