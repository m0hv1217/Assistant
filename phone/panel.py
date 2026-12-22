
PANEL_HTML = r"""
<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>手机网关 · 家里那边</title>
<style>
  :root{
    --bg:#0f1216; --card:#171c22; --line:#2a323c; --text:#e7edf3;
    --muted:#93a1b1; --ok:#3ddc97; --warn:#f3c969; --bad:#ff7b72; --accent:#7cc4ff;
  }
  *{box-sizing:border-box}
  body{margin:0;background:var(--bg);color:var(--text);
       font:14px/1.55 "Microsoft YaHei","PingFang SC",system-ui,sans-serif}
  header{padding:22px 24px 10px}
  h1{margin:0 0 4px;font-size:20px;letter-spacing:.5px}
  .sub{color:var(--muted);font-size:12px}
  .wrap{max-width:1180px;margin:0 auto;padding:0 18px 30px}
  .grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:12px}
  .card{background:var(--card);border:1px solid var(--line);border-radius:12px;
        padding:14px 16px;margin-top:12px;box-shadow:0 8px 24px rgba(0,0,0,.18)}
  .card h2{margin:0 0 8px;font-size:13px;color:var(--muted);font-weight:600;
           letter-spacing:.4px;text-transform:uppercase}
  .big{font-size:18px;font-weight:600}
  .row{display:flex;justify-content:space-between;gap:12px;padding:3px 0;
       border-bottom:1px dashed rgba(255,255,255,.05)}
  .row:last-child{border-bottom:0}
  .k{color:var(--muted)}
  .badge{display:inline-block;padding:2px 9px;border-radius:999px;font-size:12px;
         border:1px solid var(--line)}
  .badge.ok{color:var(--ok);border-color:rgba(61,220,151,.4);background:rgba(61,220,151,.08)}
  .badge.bad{color:var(--bad);border-color:rgba(255,123,114,.4);background:rgba(255,123,114,.08)}
  .warn{background:rgba(243,201,105,.10);border:1px solid rgba(243,201,105,.45);
        color:var(--warn);border-radius:10px;padding:10px 12px;margin-top:12px;line-height:1.6}
  .hidden{display:none}
  table{width:100%;border-collapse:collapse;font-size:13px}
  th,td{text-align:left;padding:6px 8px;border-bottom:1px solid rgba(255,255,255,.06);
        vertical-align:top}
  th{color:var(--muted);font-weight:500;white-space:nowrap}
  td.time{white-space:nowrap;color:var(--muted);font-variant-numeric:tabular-nums}
  .pill{font-size:12px;padding:1px 7px;border-radius:6px;background:rgba(124,196,255,.12);
        color:var(--accent);white-space:nowrap}
  .muted{color:var(--muted)}
  .err{color:var(--bad)}
  button{background:#223041;color:var(--text);border:1px solid var(--line);
         border-radius:9px;padding:8px 14px;cursor:pointer;font-size:13px}
  button:hover{border-color:var(--accent)}
  .mode-btns{display:flex;gap:8px;flex-wrap:wrap;margin-top:10px}
  .mode-btns button.active{background:rgba(124,196,255,.16);border-color:var(--accent);color:var(--accent)}
  .badge.skip{color:var(--warn);border-color:rgba(243,201,105,.4);background:rgba(243,201,105,.08)}
  footer{color:#687686;font-size:12px;margin-top:18px;line-height:1.8}
  code{background:#11161c;border:1px solid var(--line);padding:1px 5px;border-radius:5px}
</style>
</head>
<body>
<header>
  <div class="wrap" style="padding:0">
    <h1>手机网关 · 家里那边</h1>
    <div class="sub">目-MU 只读接入：识别结论进对话背景，实时画面进视觉抓帧。每 3 秒自动刷新。</div>
  </div>
</header>
<div class="wrap">
  <div id="warn" class="warn hidden"></div>

  <div class="grid">
    <div class="card"><h2>手机节点</h2><div id="node"><span class="muted">读取中…</span></div></div>
    <div class="card"><h2>能力摘要</h2><div id="caps"><span class="muted">读取中…</span></div></div>
    <div class="card"><h2>白名单</h2><div id="wl"><span class="muted">读取中…</span></div></div>
    <div class="card"><h2>计数</h2><div id="counters"><span class="muted">读取中…</span></div></div>
  </div>

  <div class="card"><h2>此刻结论</h2><div id="ai"><span class="muted">手机还没给出结论。</span></div></div>

  <div class="card" id="stranger-card">
    <h2>陌生人提醒</h2>
    <div id="strangerInfo"><span class="muted">读取中…</span></div>
    <div class="mode-btns">
      <button type="button" data-mode="off">关</button>
      <button type="button" data-mode="notify">只提醒</button>
      <button type="button" data-mode="speak">语音播报</button>
    </div>
    <div id="strangerMsg" class="muted" style="margin-top:6px"></div>
    <div class="muted" style="margin-top:12px;font-size:12px">
      最近 20 条提醒记录（内存态：重启网关后面板清空，历史看
      <code>data/phone/stranger_alerts.jsonl</code>；<code>data/phone</code> 不可写时在 <code>phone_data/</code>）。
    </div>
    <table>
      <thead><tr><th style="width:100px">时间</th><th style="width:96px">结果</th>
      <th style="width:38%">触发摘要</th><th>文案 / 说明</th></tr></thead>
      <tbody id="strangerRecent"><tr><td colspan="4" class="muted">暂无记录。</td></tr></tbody>
    </table>
  </div>

  <div class="card">
    <h2>最近 20 条</h2>
    <table>
      <thead><tr><th style="width:92px">时间</th><th style="width:58px">类型</th>
      <th>结论</th><th style="width:34%">文件</th></tr></thead>
      <tbody id="recent"><tr><td colspan="4" class="muted">读取中…</td></tr></tbody>
    </table>
  </div>

  <div class="card"><h2>手机那边的一句话背景</h2><div id="brief" class="muted">还没有可用的识别结论。</div></div>

  <div class="card">
    <button id="reload">重新读取配置</button>
    <span id="reloadMsg" class="muted" style="margin-left:10px"></span>
  </div>

  <footer>
    数据落在 <code>data/phone/events.jsonl</code>；配置在 <code>config/phone.json</code>。<br>
    这轮只接「看见/知道那边发生了什么」：声音（C 线）还没接；陌生人主动播报（D 线）默认关，可在上方「陌生人提醒」区块切换。
  </footer>
</div>
<script>
const $ = (id) => document.getElementById(id);

function esc(v){ return v === null || v === undefined ? '' : String(v); }

function fmtTime(ms){
  if(!ms) return '-';
  const d = new Date(Number(ms));
  if(isNaN(d.getTime())) return '-';
  const p = (n) => String(n).padStart(2, '0');
  return p(d.getMonth()+1) + '-' + p(d.getDate()) + ' ' + p(d.getHours()) + ':' + p(d.getMinutes()) + ':' + p(d.getSeconds());
}

function kindText(kind){ return String(kind || 'video') === 'audio' ? '录音' : '录像'; }

function conclusion(item){
  const face = item.faceName || '';
  const speaker = item.speakerName || '';
  const kind = String(item.kind || 'video');
  if(kind === 'audio'){
    if(!speaker) return '（没有声纹结论）';
    if(speaker === '不认识的人') return '有声音但没听出是谁';
    return '有声音，认出了 ' + speaker;
  }
  if(face){
    if(face === '不认识的人') return '有人来过（没认出是谁）';
    return '有人来过（认出：' + face + '）';
  }
  if(Number(item.faceCount || 0) > 0) return '有脸但没认出来';
  if(Number(item.personCount || 0) > 0) return '有人来过（没看清脸）';
  if(item.faceCount === 0 && item.personCount === 0) return '画面里没有人';
  return '（没有可用结论）';
}

function row(label, value){
  const div = document.createElement('div');
  div.className = 'row';
  const k = document.createElement('span'); k.className = 'k'; k.textContent = label;
  const v = document.createElement('span'); v.textContent = value;
  div.appendChild(k); div.appendChild(v);
  return div;
}

function renderNode(node){
  const box = $('node'); box.innerHTML = '';
  const online = !!node.online;
  const badge = document.createElement('span');
  badge.className = 'badge ' + (online ? 'ok' : 'bad');
  badge.textContent = online ? '在线' : '离线';
  const line = document.createElement('div');
  line.className = 'big';
  line.textContent = node.name || '目-MU 手机';
  line.appendChild(document.createTextNode(' '));
  line.appendChild(badge);
  box.appendChild(line);
  box.appendChild(row('地址', (node.host || '未发现') + (node.port ? ':' + node.port : '')));
  if(node.hello_age_sec !== null && node.hello_age_sec !== undefined){
    box.appendChild(row('最近握手', Number(node.hello_age_sec).toFixed(1) + ' 秒前'));
  }
}

const PROVIDES = {
  video:'画面', audio:'声音', personCount:'人数', faceCount:'人脸数',
  faceName:'认人', speakerPrint:'声纹', speakerName:'认声纹'
};
const MODELS = { yolo:'人体检测', face:'人脸模型', voiceprint:'声纹模型' };

function renderCaps(node){
  const box = $('caps'); box.innerHTML = '';
  const caps = node.caps || {};
  const ai = caps.ai || {};
  if(!Object.keys(caps).length){ box.innerHTML = '<span class="muted">还没握手，能力未知。</span>'; return; }
  const provides = Array.isArray(ai.provides) ? ai.provides.map(x => PROVIDES[x] || x) : [];
  box.appendChild(row('采集模式', esc(ai.captureMode || '未知')));
  box.appendChild(row('AI 开关', ai.aiEnabled === false ? '关' : '开'));
  box.appendChild(row('能提供', provides.length ? provides.join('、') : '（未声明）'));
  const models = ai.models || {};
  const modelParts = Object.keys(MODELS).map(k => MODELS[k] + ':' + (models[k] ? '有' : '无'));
  box.appendChild(row('模型', modelParts.join('  ')));
  const wl = ai.whitelist || {};
  box.appendChild(row('手机白名单', '人脸 ' + Number(wl.faces || 0) + ' / 声纹 ' + Number(wl.voices || 0)));
}

function renderWhitelist(wl){
  const box = $('wl'); box.innerHTML = '';
  box.appendChild(row('人脸', Number(wl.faces || 0) + ' 人'));
  box.appendChild(row('声纹', Number(wl.voices || 0) + ' 人'));
  box.appendChild(row('说明', '来自 data/phone/*_whitelist.json'));
}

function renderCounters(c){
  const box = $('counters'); box.innerHTML = '';
  box.appendChild(row('手机推送', Number(c.received_pushed || 0) + ' 条'));
  box.appendChild(row('主动拉取', Number(c.pulled || 0) + ' 条'));
  box.appendChild(row('重复丢弃', Number(c.duplicates || 0) + ' 条'));
}

function renderAi(ai){
  const box = $('ai');
  if(!ai){ box.innerHTML = '<span class="muted">手机还没给出结论。</span>'; return; }
  box.innerHTML = '';
  if(ai.summary){ box.appendChild(row('摘要', ai.summary)); }
  if(ai.captureMode !== undefined) box.appendChild(row('采集模式', esc(ai.captureMode)));
  if(ai.aiEnabled !== undefined) box.appendChild(row('AI', ai.aiEnabled ? '开' : '关'));
  if(ai.personCount !== undefined) box.appendChild(row('人数', ai.personCount === null ? '没有检测能力' : String(ai.personCount)));
  if(ai.faceCount !== undefined) box.appendChild(row('人脸数', ai.faceCount === null ? '没有检测能力' : String(ai.faceCount)));
  if(ai.faceName !== undefined) box.appendChild(row('认出的人脸', ai.faceName || '（没有结论）'));
  if(ai.speakerName !== undefined) box.appendChild(row('认出的声音', ai.speakerName || '（没有结论）'));
  if(ai.updatedAt){ box.appendChild(row('手机更新时间', fmtTime(ai.updatedAt))); }
}

function renderRecent(items){
  const tbody = $('recent');
  tbody.innerHTML = '';
  if(!items || !items.length){
    const tr = document.createElement('tr');
    const td = document.createElement('td'); td.colSpan = 4; td.className = 'muted';
    td.textContent = '还没有记录。手机上录一条（或电脑端 POST 一条）就会出现。';
    tr.appendChild(td); tbody.appendChild(tr); return;
  }
  for(const item of items){
    const tr = document.createElement('tr');
    const td1 = document.createElement('td'); td1.className = 'time'; td1.textContent = fmtTime(item.time);
    const td2 = document.createElement('td');
    const pill = document.createElement('span'); pill.className = 'pill'; pill.textContent = kindText(item.kind);
    td2.appendChild(pill);
    const td3 = document.createElement('td'); td3.textContent = conclusion(item);
    const td4 = document.createElement('td'); td4.className = 'muted'; td4.textContent = item.fileName || '-';
    tr.appendChild(td1); tr.appendChild(td2); tr.appendChild(td3); tr.appendChild(td4);
    tbody.appendChild(tr);
  }
}

function strangerModeLabel(m){
  if(m === "speak") return "语音播报";
  if(m === "notify") return "只提醒";
  return "关";
}
function strangerResultLabel(r){
  const map = {
    handed_to_tts:"已交给语音", notified:"已提醒",
    skipped_cooldown:"冷却跳过", skipped_quiet:"安静时段跳过",
    skipped_busy:"播报中跳过", failed:"失败"
  };
  return map[r] || String(r || "-");
}
function strangerReasonLabel(r){
  const map = {
    face_name_missing:"有人脸但没名字",
    face_name_unknown:"陌生人脸",
    voice_unknown:"陌生人声音"
  };
  return map[r] || String(r || "-");
}
function fmtEpochSec(ts){
  if(ts === null || ts === undefined || ts === "") return "-";
  const d = new Date(Number(ts) * 1000);
  if(isNaN(d.getTime())) return "-";
  const p = (n) => String(n).padStart(2, "0");
  return p(d.getMonth()+1) + "-" + p(d.getDate()) + " " + p(d.getHours()) + ":" + p(d.getMinutes()) + ":" + p(d.getSeconds());
}
function triggerSummary(t){
  t = t || {};
  const fc = (t.faceCount === null || t.faceCount === undefined) ? "-" : t.faceCount;
  const fn = t.faceName || "（空）";
  const sn = t.speakerName || "（空）";
  const pc = (t.personCount === null || t.personCount === undefined) ? "-" : t.personCount;
  return "faceCount=" + fc + " · faceName=" + fn + " · speakerName=" + sn + " · personCount=" + pc;
}
function renderStranger(s){
  s = s || {};
  const box = $("strangerInfo");
  box.innerHTML = "";
  const mode = s.mode || "off";
  box.appendChild(row("当前模式", strangerModeLabel(mode)));
  const cd = (s.cooldown !== undefined && s.cooldown !== null) ? s.cooldown : s.cooldown_sec;
  box.appendChild(row("冷却", (cd === undefined || cd === null ? "-" : cd) + " 秒"));
  const q = s.quiet || {};
  let qtext = "关";
  if(q.enabled){
    qtext = (q.start || "?") + "–" + (q.end || "?") + (q.now ? "（现在静音中）" : "");
  }
  box.appendChild(row("安静时段", qtext));
  box.appendChild(row("陌生声音也触发", s.stranger_voice ? "开" : "关"));
  box.appendChild(row("地点", s.place || "-"));
  box.appendChild(row("Controller", s.controller_url || "-"));
  document.querySelectorAll("#stranger-card .mode-btns button").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.mode === mode);
  });
  const tbody = $("strangerRecent");
  tbody.innerHTML = "";
  const alerts = Array.isArray(s.recent_alerts) ? s.recent_alerts.slice().reverse() : [];
  if(!alerts.length){
    const tr = document.createElement("tr");
    const td = document.createElement("td");
    td.colSpan = 4; td.className = "muted";
    td.textContent = "暂无记录（默认关；切到「只提醒」或「语音播报」后，新入库的陌生人记录会出现在这里）。";
    tr.appendChild(td); tbody.appendChild(tr); return;
  }
  for(const a of alerts){
    const tr = document.createElement("tr");
    const td1 = document.createElement("td"); td1.className = "time"; td1.textContent = fmtEpochSec(a.ts);
    const td2 = document.createElement("td");
    const badge = document.createElement("span");
    const res = String(a.result || "");
    badge.className = "badge " + (res === "failed" ? "bad" : (res.indexOf("skipped") === 0 ? "skip" : "ok"));
    badge.textContent = strangerResultLabel(res);
    td2.appendChild(badge);
    const td3 = document.createElement("td");
    td3.textContent = strangerReasonLabel(a.reason) + " · " + triggerSummary(a.trigger);
    const td4 = document.createElement("td");
    td4.textContent = (a.text || "") + (a.detail ? "（" + a.detail + "）" : "");
    tr.appendChild(td1); tr.appendChild(td2); tr.appendChild(td3); tr.appendChild(td4);
    tbody.appendChild(tr);
  }
}
async function setStrangerMode(mode){
  const msg = $("strangerMsg");
  msg.textContent = "切换中…";
  msg.className = "muted";
  try{
    const r = await fetch("/stranger", {
      method:"POST",
      headers:{"Content-Type":"application/json; charset=utf-8"},
      body: JSON.stringify({mode:mode})
    });
    const data = await r.json();
    if(!r.ok || !data.ok){
      msg.textContent = "切换失败：" + (data.error || ("HTTP " + r.status));
      msg.className = "err";
      return;
    }
    msg.textContent = "已切到「" + strangerModeLabel(mode) + "」";
    await refresh();
  }catch(e){
    msg.textContent = "切换失败：" + e;
    msg.className = "err";
  }
}

function setWarn(s){
  const box = $('warn');
  let text = '';
  let bad = false;
  if(s.needs_code){ text = s.hint || '配对码还没填。'; }
  else if(s.last_error){ text = '最近一次错误：' + s.last_error; bad = true; }
  if(!text){ box.classList.add('hidden'); box.textContent = ''; return; }
  box.classList.remove('hidden');
  box.textContent = text;
  box.style.color = bad ? 'var(--bad)' : 'var(--warn)';
  box.style.borderColor = bad ? 'rgba(255,123,114,.45)' : 'rgba(243,201,105,.45)';
}

async function refresh(){
  try{
    const r = await fetch('/state', {cache:'no-store'});
    const s = await r.json();
    setWarn(s);
    renderNode(s.node || {});
    renderCaps(s.node || {});
    renderWhitelist(s.whitelist || {});
    renderCounters(s.counters || {});
    renderAi(s.ai);
    renderRecent(s.recent || []);
    renderStranger(s.stranger || {});
  }catch(e){
    const box = $('warn'); box.classList.remove('hidden');
    box.textContent = '连不上网关自己的面板接口：' + e;
  }
  try{
    const r = await fetch('/brief', {cache:'no-store'});
    const b = await r.json();
    $('brief').textContent = b.text || '还没有可用的识别结论。';
  }catch(e){
    $('brief').textContent = '取背景失败：' + e;
  }
}

async function reloadConfig(){
  const msg = $('reloadMsg');
  msg.textContent = '读取中…';
  try{
    const r = await fetch('/reload', {method:'POST'});
    const data = await r.json();
    msg.textContent = data.message || (data.ok ? '已读取' : '读取失败');
    if(data.restart_required) msg.className = 'err'; else msg.className = 'muted';
    await refresh();
  }catch(e){
    msg.textContent = '读取失败：' + e;
    msg.className = 'err';
  }
}

document.querySelectorAll("#stranger-card .mode-btns button").forEach((btn) => {
  btn.addEventListener("click", () => setStrangerMode(btn.dataset.mode));
});
$('reload').addEventListener('click', reloadConfig);
refresh();
setInterval(refresh, 3000);
</script>
</body>
</html>
"""
