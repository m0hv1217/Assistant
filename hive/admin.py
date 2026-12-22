# -*- coding: utf-8 -*-
"""仅回环绑定的管理面：HTML 页面 + 固定 JSON API（供界面与集成测试驱动）。"""
from __future__ import annotations

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Optional, Tuple
from urllib.parse import parse_qs, urlsplit

from . import ops as ops_mod
from .identity import display_fingerprint
from .wire import HiveError, MAX_HTTP_BODY, error_envelope, json_bytes, now_ms

RE_REQ_CONFIRM = re.compile(r"^/api/pair/request/([^/]+)/confirm$")
RE_REQ_REJECT = re.compile(r"^/api/pair/request/([^/]+)/(?:reject|deny)$")
RE_OPS_EVENT_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


ADMIN_PAGE = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>蜂群 HiveLink · 管理</title>
<style>
:root { color-scheme: dark; --bg:#11151c; --card:#1a202a; --line:#2c3545; --text:#e7edf7; --muted:#8e9cb2; --accent:#4ea1ff; --ok:#42c98a; --warn:#f0b35b; --bad:#ef6b6b; }
* { box-sizing: border-box; }
body { margin:0; background:var(--bg); color:var(--text); font:14px/1.55 "Segoe UI", "Microsoft YaHei", sans-serif; }
header { padding:18px 24px; border-bottom:1px solid var(--line); display:flex; align-items:center; justify-content:space-between; gap:16px; background:#0d1117; }
header h1 { margin:0; font-size:18px; letter-spacing:.5px; }
header .sub { color:var(--muted); font-size:12px; }
main { max-width:1240px; margin:0 auto; padding:18px 20px 40px; display:grid; gap:16px; }
.grid2 { display:grid; grid-template-columns:1fr 1fr; gap:16px; }
@media (max-width: 900px) { .grid2 { grid-template-columns:1fr; } }
.card { background:var(--card); border:1px solid var(--line); border-radius:12px; padding:16px; }
.card h2 { margin:0 0 12px; font-size:15px; display:flex; align-items:center; gap:8px; }
.kv { display:grid; grid-template-columns:110px 1fr; gap:6px 12px; }
.kv .k { color:var(--muted); }
.mono { font-family:Consolas, "SFMono-Regular", monospace; }
.fp { font-size:20px; letter-spacing:2px; font-weight:600; color:#d7e7ff; }
.small { font-size:12px; color:var(--muted); word-break:break-all; }
.badge { display:inline-block; padding:2px 8px; border-radius:999px; font-size:12px; border:1px solid var(--line); }
.badge.ok { color:var(--ok); border-color:#256046; background:#12291f; }
.badge.warn { color:var(--warn); border-color:#6b4f22; background:#2a2112; }
.badge.bad { color:var(--bad); border-color:#6b2d2d; background:#2b1616; }
.badge.muted { color:var(--muted); }
button { background:#253142; color:var(--text); border:1px solid #3b4b62; border-radius:8px; padding:7px 12px; cursor:pointer; font:inherit; }
button:hover { border-color:var(--accent); }
button.primary { background:#1b5fa9; border-color:#3d8de0; }
button.danger { background:#5a2222; border-color:#8e3939; }
button.small { padding:3px 8px; font-size:12px; }
.mini { padding:3px 8px; font-size:12px; }
input { background:#0f141b; color:var(--text); border:1px solid #364357; border-radius:8px; padding:8px 10px; font:inherit; }
input:focus { outline:none; border-color:var(--accent); }
.row { display:flex; gap:8px; align-items:center; flex-wrap:wrap; }
.code { font:700 34px/1.1 Consolas, monospace; letter-spacing:8px; color:#9fd0ff; padding:8px 0; }
.item { border:1px solid var(--line); border-radius:10px; padding:10px; margin-top:8px; background:#151b24; }
.item .title { font-weight:600; margin-bottom:4px; }
.muted { color:var(--muted); }
.toast { position:fixed; right:18px; bottom:18px; max-width:420px; padding:10px 14px; border-radius:10px; background:#22304a; border:1px solid #3f5a82; box-shadow:0 8px 30px #0008; display:none; z-index:9; }
.toast.show { display:block; }
table { width:100%; border-collapse:collapse; }
th, td { text-align:left; padding:8px 7px; border-bottom:1px solid var(--line); vertical-align:top; }
th { color:var(--muted); font-weight:500; font-size:12px; }
.empty { color:var(--muted); padding:14px 2px; }
.nodes-table th:nth-child(1) { width:24%; }
.nodes-table th:nth-child(2) { width:34%; }
.nodes-table th:nth-child(3) { width:30%; }
.nodes-table th:nth-child(4) { width:12%; }
.pre { white-space:pre-wrap; word-break:break-word; }
.tag { display:inline-block; margin:2px 4px 2px 0; padding:1px 6px; border-radius:6px; background:#222c3b; color:#b9c8dc; font-size:12px; }
.modal-mask { position:fixed; inset:0; background:#000a; display:none; align-items:flex-start; justify-content:center; padding:40px 16px; overflow:auto; z-index:20; }
.modal-mask.show { display:flex; }
.modal { width:min(760px, 100%); background:var(--card); border:1px solid var(--line); border-radius:12px; padding:16px; box-shadow:0 16px 60px #000b; }
.modal h3 { margin:0 0 10px; font-size:16px; display:flex; justify-content:space-between; align-items:center; gap:10px; }
.modal .kv { margin-top:4px; }
.banner { padding:8px 10px; border-radius:8px; border:1px solid var(--line); background:#151b24; margin:10px 0; }
.banner.loading { color:var(--muted); }
.banner.ok { color:var(--ok); border-color:#256046; background:#12291f; }
.banner.bad { color:var(--bad); border-color:#6b2d2d; background:#2b1616; }
select { background:#0f141b; color:var(--text); border:1px solid #364357; border-radius:8px; padding:8px 10px; font:inherit; }
.thumb-wrap { width:96px; min-height:54px; }
.thumb { width:96px; height:54px; object-fit:cover; border-radius:6px; border:1px solid var(--line); background:#0f141b; display:block; }
.thumb-ph { display:inline-block; color:var(--muted); font-size:12px; }
</style>
</head>
<body>
<header>
  <div><h1>蜂群 HiveLink · 管理</h1><div class="sub">HiveLink v0.3 Assistant 节点 · 仅本机回环可访问</div></div>
  <div class="row"><span id="hdr-status" class="badge muted">加载中</span><button id="btn-refresh" class="small">刷新</button></div>
</header>
<main>
  <div class="grid2">
    <section class="card">
      <h2>本机身份</h2>
      <div class="kv">
        <div class="k">名字</div><div id="self-name" class="mono"></div>
        <div class="k">node_id</div><div id="self-id" class="mono small"></div>
        <div class="k">状态</div><div id="self-status"></div>
        <div class="k">指纹</div><div><div id="self-fp" class="fp mono"></div><div id="self-fp-full" class="small mono"></div></div>
        <div class="k">端口</div><div id="self-ports" class="mono small"></div>
        <div class="k">boot_id</div><div id="self-boot" class="mono small"></div>
      </div>
    </section>
    <section class="card">
      <h2>配对窗口 <span class="small">被配对端（B 侧）</span></h2>
      <div class="row"><button id="btn-open-pair" class="primary">打开配对窗口</button><button id="btn-close-pair" class="small">关闭窗口</button></div>
      <div id="pair-window" class="muted" style="margin-top:10px;">当前未打开配对窗口</div>
      <hr style="border:0;border-top:1px solid var(--line);margin:14px 0">
      <h2>添加设备 <span class="small">发起方（A 侧）</span></h2>
      <form id="form-pair-start" class="row">
        <input id="pair-address" placeholder="IP:pair_port（或发现到的裸 IP）" style="flex:1;min-width:210px" autocomplete="off">
        <input id="pair-code" placeholder="6 位码" maxlength="6" inputmode="numeric" style="width:105px" autocomplete="off">
        <button type="submit" class="primary">开始配对</button>
      </form>
      <div id="pair-hint" class="small" style="margin-top:8px;">从下方「发现设备」点「填入」可自动带入配对地址。</div>
    </section>
  </div>

  <section class="card">
    <h2>待确认 / 发起中的配对</h2>
    <div id="pairing-items" class="empty">没有待确认的配对请求</div>
  </section>

  <section class="card">
    <h2>发现设备 <span class="small">UDP hive-announce · 15 秒无广播即消失</span></h2>
    <div id="discovered"></div>
  </section>

  <section class="card">
    <h2>信任设备 <span class="small">信任只在本机决定，不自动传播</span></h2>
    <div id="trust"></div>
  </section>

  <section class="card">
    <h2>节点表 <span class="small">它自己说 ≠ 我这边观测；知道 ≠ 信任 ≠ 授权</span></h2>
    <table class="nodes-table">
      <thead><tr><th>节点</th><th>它自己说（签名声明）</th><th>我这边（本机观测）</th><th>操作</th></tr></thead>
      <tbody id="nodes"></tbody>
    </table>
  </section>

  <section class="card" id="ops-events">
    <h2>手机事件（v1） <span class="small">只读：事件清单 + 缩略图 + 原文件下载（每次下载请在手机上授权『取原文件』）</span></h2>
    <div class="row">
      <label for="ops-peer" class="small muted">设备</label>
      <select id="ops-peer"><option value="">加载中…</option></select>
      <button id="ops-refresh" class="small primary">刷新</button>
      <span class="small muted">失败原因保留到下次刷新</span>
    </div>
    <div id="ops-banner" class="banner loading">选择设备后点「刷新」查看事件</div>
    <div id="ops-dl-note" class="banner" style="display:none"></div>
    <table>
      <thead><tr><th>时间</th><th>类型</th><th>时长</th><th>大小</th><th>AI 摘要</th><th>缩略图</th><th>原文件</th></tr></thead>
      <tbody id="ops-table"><tr><td colspan="7" class="empty">尚未加载</td></tr></tbody>
    </table>
  </section>
</main>
<div id="cap-modal" class="modal-mask">
  <div class="modal" role="dialog" aria-modal="true" aria-labelledby="cap-modal-title">
    <h3><span id="cap-modal-title">能力详情</span><button id="cap-modal-close" class="small">关闭</button></h3>
    <div id="cap-modal-body" class="small muted">加载中…</div>
  </div>
</div>
<div id="toast" class="toast"></div>
<script>
(function () {
  let state = null;
  let toastTimer = null;
  let opsPeersReady = false;
  let opsRequestSeq = 0;
  const $ = (id) => document.getElementById(id);
  const esc = (v) => String(v == null ? "" : v).replace(/[&<>"']/g, (c) => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
  function toast(msg, bad) {
    const el = $("toast");
    el.textContent = msg;
    el.style.borderColor = bad ? "#8e3939" : "#3f5a82";
    el.classList.add("show");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.remove("show"), 4200);
  }
  function shortFp(fp) {
    if (!fp) return "—";
    let s = fp.startsWith("sha256:") ? fp.slice(7) : fp;
    s = s.slice(0, 16).toUpperCase().match(/.{1,4}/g);
    return s ? s.join("-") : "—";
  }
  function fmtTime(ms) {
    if (!ms) return "—";
    try { return new Date(ms).toLocaleString(); } catch (e) { return String(ms); }
  }
  function badge(text, cls) { return '<span class="badge ' + (cls || "muted") + '">' + esc(text) + "</span>"; }
  function statusBadge(s) {
    const ok = ["ready", "trusted", "up", "active", "available", "confirmed_peer"].includes(s);
    const bad = ["revoked", "down", "closed", "failed", "expired", "unavailable", "maintenance"].includes(s);
    return badge(s || "unknown", ok ? "ok" : (bad ? (s === "maintenance" ? "warn" : "bad") : "muted"));
  }
  async function api(path, method, body) {
    const opt = { method: method || "GET", headers: { "Accept": "application/json" } };
    if (body !== undefined) {
      opt.headers["Content-Type"] = "application/json";
      opt.body = JSON.stringify(body);
    }
    const resp = await fetch(path, opt);
    let data = null;
    try { data = await resp.json(); } catch (e) { data = null; }
    if (!resp.ok) {
      let em = "HTTP " + resp.status;
      if (data) {
        if (data.detail) em = data.detail;
        else if (typeof data.error === "string") em = data.error;
        else if (data.error && (data.error.message || data.error.code)) em = data.error.message || data.error.code;
      }
      throw new Error(em);
    }
    return data;
  }
  function renderSelf(s) {
    const me = s.self || {};
    $("self-name").textContent = me.name || "—";
    $("self-id").textContent = me.node_id || "—";
    $("self-status").innerHTML = statusBadge(me.node_status);
    $("hdr-status").outerHTML = '<span id="hdr-status" class="badge ' + (me.node_status === "ready" ? "ok" : "warn") + '">' + esc(me.node_status || "unknown") + "</span>";
    $("self-fp").textContent = me.key_fingerprint_display || shortFp(me.key_fingerprint);
    $("self-fp-full").textContent = me.key_fingerprint || "";
    $("self-ports").textContent = "main " + me.port + " · admin " + me.admin_port + " · discovery UDP " + me.discovery_port;
    $("self-boot").textContent = me.boot_id || "—";
  }
  function renderPairWindow(p) {
    const box = $("pair-window");
    if (!p.window_open) {
      box.innerHTML = '<span class="muted">当前未打开配对窗口</span>';
      return;
    }
    const left = Math.max(0, Math.ceil((p.expires_at - Date.now()) / 1000));
    box.innerHTML = '<div class="small muted">把下面 6 位码告诉另一台设备：</div>' +
      '<div class="code mono">' + esc(p.code || "------") + '</div>' +
      '<div class="row"><span>配对端口 <b class="mono">' + esc(p.pair_port) + '</b></span>' +
      '<span>剩余 <b id="pair-count">' + left + '</b> 秒</span></div>';
  }
  function pairItem(p, isPending) {
    const peer = p.peer || {};
    const role = isPending ? "待本机确认（B 侧）" : "我发起（A 侧）";
    const st = isPending ? "awaiting_confirm" : (p.state || "awaiting_confirm");
    let btns = "";
    if (isPending || st === "awaiting_confirm") {
      btns = '<button class="small primary pair-confirm" data-id="' + esc(p.pair_id) + '">确认</button> ' +
             '<button class="small danger pair-deny" data-id="' + esc(p.pair_id) + '">拒绝</button>';
    }
    return '<div class="item"><div class="title">' + esc(peer.name || "未知设备") + ' ' + statusBadge(st) +
      '</div><div class="small">' + role + ' · 指纹 <span class="mono">' + esc(shortFp(peer.key_fingerprint)) +
      '</span></div><div class="row" style="margin-top:6px"><span>SAS</span><b class="mono" style="font-size:18px;letter-spacing:2px">' +
      esc(p.sas || "—") + '</b>' + btns + '</div></div>';
  }
  function renderPairing(s) {
    const p = s.pairing || {};
    renderPairWindow(p);
    const items = [];
    (p.pending || []).forEach((x) => items.push(pairItem(x, true)));
    (p.outgoing || []).forEach((x) => items.push(pairItem(x, false)));
    $("pairing-items").innerHTML = items.length ? items.join("") : '<div class="empty">没有待确认的配对请求</div>';
  }
  function renderDiscovered(s) {
    const rows = s.discovered || [];
    if (!rows.length) { $("discovered").innerHTML = '<div class="empty">暂未发现其他 hive 节点（每 4 秒广播一次）</div>'; return; }
    $("discovered").innerHTML = '<table><thead><tr><th>名字 / node_id</th><th>地址</th><th>主端口</th><th>配对窗口</th><th>时间</th><th></th></tr></thead><tbody>' +
      rows.map((d) => {
        const target = d.pairing && d.pair_port ? d.address + ":" + d.pair_port : d.address;
        return '<tr><td><b>' + esc(d.name) + '</b><div class="small mono">' + esc(d.node_id) + '</div></td><td class="mono">' + esc(d.address) +
          '</td><td class="mono">' + esc(d.port) + '</td><td>' + (d.pairing ? badge("开 " + d.pair_port, "ok") : badge("关", "muted")) +
          '</td><td class="small">' + esc(fmtTime(d.last_heard_ms)) + '</td><td><button class="small fill-pair" data-addr="' + esc(target) + '">填入</button></td></tr>';
      }).join("") + '</tbody></table>';
  }
  function renderTrust(s) {
    const rows = s.trust || [];
    if (!rows.length) { $("trust").innerHTML = '<div class="empty">尚无信任设备。双方各自确认配对后才会出现。</div>'; return; }
    $("trust").innerHTML = '<table><thead><tr><th>设备</th><th>指纹</th><th>状态</th><th>配对时间</th><th></th></tr></thead><tbody>' +
      rows.map((r) => '<tr><td><b>' + esc(r.name || "—") + '</b><div class="small mono">' + esc(r.node_id) + '</div></td>' +
        '<td><span class="mono">' + esc(shortFp(r.key_fingerprint)) + '</span><div class="small mono">' + esc(r.key_fingerprint) + '</div></td>' +
        '<td>' + statusBadge(r.trust_status) + (r.revoked_at ? '<div class="small">' + esc(fmtTime(r.revoked_at)) + '</div>' : '') + '</td>' +
        '<td class="small">' + esc(fmtTime(r.paired_at)) + '</td>' +
        '<td>' + (r.trust_status === "trusted" ? '<button class="small danger revoke" data-id="' + esc(r.node_id) + '" data-name="' + esc(r.name || "") + '">撤销信任</button>' : "") + '</td></tr>').join("") +
      '</tbody></table>';
  }
  function renderNodes(s) {
    const rows = s.nodes || [];
    if (!rows.length) { $("nodes").innerHTML = '<tr><td colspan="4" class="empty">节点表为空</td></tr>'; return; }
    $("nodes").innerHTML = rows.map((n) => {
      const stmt = n.statement || {};
      const src = n.source || {};
      const addrs = (n.addrs || []).map((a) => '<span class="tag mono">' + esc(a) + '</span>').join("");
      const canCaps = !n.is_self && n.trust_status === "trusted" && src.kind === "direct";
      const capsBtn = canCaps
        ? '<button class="small cap-detail" data-node-id="' + esc(n.node_id) + '" data-node-name="' + esc(n.name || "") + '">能力详情</button>'
        : '<span class="muted">—</span>';
      return '<tr><td><b>' + esc(n.name || "—") + '</b>' + (n.is_self ? ' ' + badge("本机", "ok") : '') +
        '<div class="small mono">' + esc(n.node_id) + '</div>' + addrs + '</td>' +
        '<td><div>' + statusBadge(n.node_status || "unknown") + ' <span class="small">签名 ' + esc(n.signature_valid === true ? "有效" : (n.signature_valid === false ? "无效" : "未验证")) +
        ' · 身份 ' + esc(n.identity_verified ? "与信任一致" : "未验证") + ' · 信任 ' + esc(n.trust_status || "unknown") + '</span></div>' +
        '<div class="small">声明名字：' + esc(stmt.name || n.name || "—") + ' · counter ' + esc(stmt.counter != null ? stmt.counter : "—") +
        ' · 自述 ' + esc(stmt.node_status || "—") +
        (n.caps_revision != null ? ' · caps rev ' + esc(n.caps_revision) : '') +
        (n.caps_conflict ? ' · <span style="color:var(--bad)">能力表冲突</span>' : '') +
        (n.conflict ? ' · <span style="color:var(--bad)">counter conflict</span>' : '') + '</div>' +
        '<div class="small">local_expiry ' + esc(fmtTime(n.local_expiry)) + '</div></td>' +
        '<td><div>链路 ' + statusBadge(n.link_status || "unknown") + ' · 会话 ' + statusBadge(n.session_status || "none") + '</div>' +
        '<div class="small">来源 ' + esc(src.kind || "—") + (src.hops != null ? " · hops " + src.hops : "") +
        ' · 最后认证/看到 ' + esc(fmtTime(n.last_seen_at || n.last_auth_ms)) + '</div></td>' +
        '<td>' + capsBtn + '</td></tr>';
    }).join("");
  }
  function setOpsBanner(text, cls) {
    const el = $("ops-banner");
    el.textContent = text;
    el.className = "banner" + (cls ? " " + cls : "");
  }
  function setOpsDownloadNote(text, cls) {
    const el = $("ops-dl-note");
    if (!el) return;
    if (!text) { el.textContent = ""; el.className = "banner"; el.style.display = "none"; return; }
    el.textContent = text;
    el.className = "banner" + (cls ? " " + cls : "");
    el.style.display = "block";
  }
  function triggerOpsDownload(peer, id) {
    let f = $("ops-dl-frame");
    if (!f) {
      f = document.createElement("iframe");
      f.id = "ops-dl-frame";
      f.style.display = "none";
      document.body.appendChild(f);
    }
    f.src = "/api/ops/file?peer=" + encodeURIComponent(peer) + "&id=" + encodeURIComponent(id);
  }
  async function startOpsDownload(peer, id) {
    if (!peer || !id) { setOpsDownloadNote("事件编号不合法/不是已信任设备", "bad"); return; }
    setOpsDownloadNote("正在检查权限…", "loading");
    try {
      const r = await api("/api/ops/file/check?peer=" + encodeURIComponent(peer) + "&id=" + encodeURIComponent(id));
      if (!r || r.ok !== true) {
        setOpsDownloadNote((r && (r.detail || r.error)) || "下载前检查失败", "bad");
        return;
      }
      const ct = String(r.content_type || "");
      const ext = ct === "video/mp4" ? "mp4" : (ct === "audio/mp4" ? "m4a" : "");
      if (!ext) {
        setOpsDownloadNote("对方返回了不支持的文件类型：" + (ct || "空"), "bad");
        return;
      }
      const size = Number(r.size);
      setOpsDownloadNote("已开始下载：event-" + id + "." + ext + "（" + fmtDownloadSize(size) + "）", "ok");
      triggerOpsDownload(peer, id);
    } catch (e) {
      setOpsDownloadNote("下载前检查失败：" + (e.message || String(e)), "bad");
    }
  }
  function opsPeerRows(s) {
    const me = (s.self || {}).node_id;
    const seen = {};
    const out = [];
    const linkById = {};
    (s.nodes || []).forEach((n) => {
      if (n && n.node_id) linkById[n.node_id] = String(n.link_status || "unknown");
    });
    (s.trust || []).forEach((r) => {
      if (r && r.trust_status === "trusted" && r.node_id && r.node_id !== me && !seen[r.node_id]) {
        seen[r.node_id] = true;
        out.push({ id: r.node_id, name: r.name || String(r.node_id).slice(0, 8),
                   online: linkById[r.node_id] === "up" });
      }
    });
    return out;
  }
  function pickDefaultOpsPeer(rows, currentId) {
    if (!rows || !rows.length) return "";
    const cur = rows.find((r) => r.id === currentId);
    if (cur && cur.online === true) return cur.id;
    const online = rows.find((r) => r.online === true);
    return online ? online.id : rows[0].id;
  }
  function syncOpsDefaultPeer(s) {
    const sel = $("ops-peer");
    if (!sel || !s) return;
    const rows = opsPeerRows(s);
    if (!rows.length) return;
    const next = pickDefaultOpsPeer(rows, sel.value);
    if (next && next !== sel.value) sel.value = next;
  }
  function ensureOpsPeers(s) {
    if (opsPeersReady) return;
    const sel = $("ops-peer");
    const rows = opsPeerRows(s);
    sel.innerHTML = rows.length
      ? rows.map((r) => '<option value="' + esc(r.id) + '">' + esc(r.name) + ' · ' + esc(String(r.id).slice(0, 8)) + '</option>').join("")
      : '<option value="">没有已信任设备</option>';
    $("ops-refresh").disabled = rows.length === 0;
    if (rows.length) {
      sel.value = pickDefaultOpsPeer(rows, "");
      setOpsBanner("已选择设备，点「刷新」查看事件", "loading");
    }
    opsPeersReady = true;
  }
  function fmtDuration(ms) {
    if (ms == null || !isFinite(ms) || ms <= 0) return "—";
    const s = ms / 1000;
    if (s < 60) return s.toFixed(1) + " 秒";
    const m = Math.floor(s / 60);
    return m + " 分 " + Math.round(s % 60) + " 秒";
  }
  function fmtBytes(n) {
    if (n == null || !isFinite(n) || n < 0) return "—";
    if (n < 1024) return n + " B";
    if (n < 1024 * 1024) return (n / 1024).toFixed(1) + " KB";
    if (n < 1024 * 1024 * 1024) return (n / 1048576).toFixed(1) + " MB";
    return (n / 1073741824).toFixed(2) + " GB";
  }
  function fmtDownloadSize(n) {
    if (n == null || !isFinite(n) || n < 0) return "?";
    return n >= 1024 ? fmtBytes(n) : n + " 字节";
  }
  function aiSummaryHtml(item) {
    const parts = [];
    if (item.faceCount != null) parts.push('<span class="tag">人脸 ' + esc(item.faceCount) + '</span>');
    if (item.personCount != null) parts.push('<span class="tag">人数 ' + esc(item.personCount) + '</span>');
    if (item.faceName) parts.push('<span class="tag">脸名 ' + esc(item.faceName) + '</span>');
    if (item.speakerName) parts.push('<span class="tag">声名 ' + esc(item.speakerName) + '</span>');
    if (item.aiLabel) parts.push('<span class="tag">标签 ' + esc(item.aiLabel) + '</span>');
    return parts.length ? parts.join("") : '<span class="muted">—</span>';
  }
  function thumbHtml(peer, item) {
    if (!item || item.hasThumb !== true) return '<span class="thumb-ph">无缩略图</span>';
    const src = "/api/ops/thumb?peer=" + encodeURIComponent(peer) + "&id=" + encodeURIComponent(item.id || "");
    return `<div class="thumb-wrap"><img class="thumb" loading="lazy" src="${esc(src)}" alt="缩略图" onerror="this.onerror=null;this.style.display='none';this.removeAttribute('src');if(this.nextElementSibling)this.nextElementSibling.style.display='inline'"><span class="thumb-ph" style="display:none">无缩略图 / 无权限</span></div>`;
  }
  async function loadOpsEvents() {
    if (state) syncOpsDefaultPeer(state);
    const peer = $("ops-peer").value;
    if (!peer) { setOpsBanner("没有已信任设备，请先配对/信任一台设备", "bad"); return; }
    const seq = ++opsRequestSeq;
    setOpsBanner("加载中…", "loading");
    $("ops-refresh").disabled = true;
    try {
      const r = await api("/api/ops/events?peer=" + encodeURIComponent(peer) + "&limit=20");
      if (seq !== opsRequestSeq) return;
      if (!r || r.ok === false) {
        setOpsBanner((r && (r.detail || r.error)) || "加载失败", "bad");
        $("ops-table").innerHTML = '<tr><td colspan="7" class="empty">加载失败</td></tr>';
        return;
      }
      const items = Array.isArray(r.items) ? r.items : [];
      if (!items.length) {
        $("ops-table").innerHTML = '<tr><td colspan="7" class="empty">没有事件</td></tr>';
        setOpsBanner("没有事件", "ok");
        return;
      }
      $("ops-table").innerHTML = items.map((it) => {
        const kind = it.kind === "video" ? "视频" : (it.kind === "audio" ? "音频" : (it.kind || "—"));
        const kindCls = it.kind === "video" ? "ok" : "muted";
        return '<tr><td class="small">' + esc(fmtTime(it.createdAtMs)) + '</td>' +
          '<td>' + badge(kind, kindCls) + '</td>' +
          '<td class="small">' + esc(fmtDuration(it.durationMs)) + '</td>' +
          '<td class="small">' + esc(fmtBytes(it.sizeBytes)) + '</td>' +
          '<td>' + aiSummaryHtml(it) + '</td>' +
          '<td>' + thumbHtml(peer, it) + '</td>' +
          '<td><button class="mini dl-file" data-dl-peer="' + esc(peer) + '" data-dl-id="' + esc(it.id || "") + '">下载原文件</button></td></tr>';
      }).join("");
      setOpsBanner("共 " + (r.count != null ? r.count : items.length) + " 条事件", "ok");
    } catch (e) {
      if (seq !== opsRequestSeq) return;
      setOpsBanner("刷新失败：" + (e.message || String(e)), "bad");
      $("ops-table").innerHTML = '<tr><td colspan="7" class="empty">加载失败</td></tr>';
    } finally {
      if (seq === opsRequestSeq) $("ops-refresh").disabled = false;
    }
  }
  function capModalOpen(nodeId, nodeName) {
    $("cap-modal-title").textContent = "能力详情" + (nodeName ? " · " + nodeName : "");
    $("cap-modal-body").innerHTML = '<div class="muted">加载中…</div>';
    $("cap-modal").classList.add("show");
    loadCapDetail(nodeId);
  }
  function capModalClose() { $("cap-modal").classList.remove("show"); }
  async function loadCapDetail(nodeId) {
    try {
      const r = await api("/api/peer/caps?peer=" + encodeURIComponent(nodeId));
      if (!r || r.ok === false) {
        $("cap-modal-body").innerHTML = '<div class="banner bad">' + esc((r && (r.detail || r.error)) || "取不到能力详情") + '</div>';
        return;
      }
      $("cap-modal-body").innerHTML = renderCapDetail(r);
    } catch (e) {
      $("cap-modal-body").innerHTML = '<div class="banner bad">' + esc("取不到能力详情：" + (e.message || String(e))) + '</div>';
    }
  }
  function renderCapDetail(r) {
    const node = r.node || {};
    const caps = (r.caps && typeof r.caps === "object") ? r.caps : {};
    const checks = r.checks || {};
    const reasons = Array.isArray(checks.reasons) ? checks.reasons : [];
    const services = (caps.services && typeof caps.services === "object") ? caps.services : {};
    const limits = (caps.limits && typeof caps.limits === "object") ? caps.limits : {};
    const fpShort = node.key_fingerprint_display || shortFp(node.key_fingerprint);
    const src = node.source || {};
    let verifyHtml = "";
    if (r.verified === true) {
      verifyHtml = badge("通过", "ok") + ' <span class="small">摘要自洽 通过 · 与已接受声明一致</span>';
    } else if (r.verified === false) {
      verifyHtml = badge("不一致", "bad") + ' <span class="small">' + esc(reasons.length ? reasons.join("；") : "能力表与已接受声明不一致") + '</span>';
    } else {
      verifyHtml = badge("尚未收到签名声明，暂无法核对", "warn") +
        ' <span class="small">（摘要自洽 ' + (checks.self_digest_ok === true ? "通过" : "不通过") + '）</span>';
      if (reasons.length) verifyHtml += '<div class="small muted">' + esc(reasons.join("；")) + '</div>';
    }
    const svcRows = Object.keys(services).map((k) => {
      const s = services[k];
      const st = (s && typeof s === "object") ? s.state : s;
      const ok = st === "available";
      const reason = (s && typeof s === "object" && (s.reason || s.detail)) || st || "未知";
      let extra = "";
      if (s && typeof s === "object") {
        const ex = [];
        if (s.surface) ex.push("surface=" + s.surface);
        if (s.loopback_only === true) ex.push("仅回环");
        if (ex.length) extra = ' <span class="small muted">' + esc(ex.join(" · ")) + '</span>';
      }
      return '<div class="item"><div class="title mono">' + esc(k) + ' ' +
        (ok ? badge("可用", "ok") : badge("不可用", "bad") + ' <span class="small">（' + esc(reason) + '）</span>') + extra + '</div></div>';
    }).join("") || '<div class="empty">能力表没有服务项</div>';
    const limitRows = Object.keys(limits).map((k) => '<span class="tag mono">' + esc(k) + ' = ' + esc(limits[k]) + '</span>').join("") || '<span class="muted">—</span>';
    const rev = node.caps_revision != null ? node.caps_revision : (caps.caps_revision != null ? caps.caps_revision : "—");
    return '<div class="kv">' +
      '<div class="k">名字</div><div>' + esc(node.name || "—") + '</div>' +
      '<div class="k">短指纹</div><div class="mono">' + esc(fpShort || "—") + '</div>' +
      '<div class="k">它自己说的状态<div class="small">（它自己说）</div></div><div>' + statusBadge(node.node_status || "unknown") + '</div>' +
      '<div class="k">我这边看到的链路<div class="small">（我这边）</div></div><div>链路 ' + statusBadge(node.link_status || "unknown") + ' · 会话 ' + statusBadge(node.session_status || "none") + '</div>' +
      '<div class="k">caps_revision</div><div>' + esc(rev) + ' <span class="small muted">来源 ' + esc(src.kind || "—") + (src.hops != null ? ' · hops ' + esc(src.hops) : '') + '</span></div>' +
      '<div class="k">摘要核对</div><div>' + verifyHtml + '</div>' +
      '<div class="k">caps_digest</div><div class="small mono">' + esc(r.caps_digest || caps.caps_digest || "—") + '</div>' +
      '</div>' +
      '<div style="margin-top:12px"><h2>逐项服务</h2>' + svcRows + '</div>' +
      '<div style="margin-top:12px"><h2>limits</h2><div class="row">' + limitRows + '</div></div>';
  }
  function render() {
    if (!state) return;
    renderSelf(state);
    renderPairing(state);
    renderDiscovered(state);
    renderTrust(state);
    renderNodes(state);
  }
  async function refresh(showErr) {
    try {
      const s = await api("/api/state");
      state = s;
      render();
      ensureOpsPeers(s);
    } catch (e) {
      if (showErr) toast("刷新失败：" + e.message, true);
    }
  }
  document.addEventListener("click", async (ev) => {
    const t = ev.target;
    if (!(t instanceof Element)) return;
    const capBtn = t.closest(".cap-detail");
    if (capBtn) {
      capModalOpen(capBtn.getAttribute("data-node-id") || "", capBtn.getAttribute("data-node-name") || "");
      return;
    }
    const dlBtn = t.closest(".dl-file");
    if (dlBtn) {
      await startOpsDownload(dlBtn.getAttribute("data-dl-peer") || "", dlBtn.getAttribute("data-dl-id") || "");
      return;
    }
    if (t.id === "cap-modal-close" || t.id === "cap-modal") { capModalClose(); return; }
    try {
      if (t.id === "btn-refresh") { await refresh(true); return; }
      if (t.id === "btn-open-pair") {
        const r = await api("/api/pair/open", "POST", {});
        toast("配对窗口已打开，码 " + r.code + "，端口 " + r.pair_port);
        await refresh(true); return;
      }
      if (t.id === "btn-close-pair") {
        await api("/api/pair/close", "POST", {});
        toast("配对窗口已关闭");
        await refresh(true); return;
      }
      if (t.classList.contains("fill-pair")) {
        $("pair-address").value = t.getAttribute("data-addr") || "";
        $("pair-code").focus();
        toast("已填入地址，请输入屏幕上的 6 位码");
        return;
      }
      if (t.classList.contains("pair-confirm")) {
        const id = t.getAttribute("data-id");
        const r = await api("/api/pair/confirm", "POST", { pair_id: id });
        toast(r.state === "trusted" ? "配对成功，信任已写入" : (r.state === "confirmed_peer" ? "已确认，等待对端提交确认签名" : "已确认，等待双方完成"));
        await refresh(true); return;
      }
      if (t.classList.contains("pair-deny")) {
        const id = t.getAttribute("data-id");
        await api("/api/pair/deny", "POST", { pair_id: id });
        toast("已拒绝并取消本次配对");
        await refresh(true); return;
      }
      if (t.classList.contains("revoke")) {
        const id = t.getAttribute("data-id");
        const name = t.getAttribute("data-name") || id;
        if (!confirm("确定撤销对「" + name + "」的信任？撤销后旧会话会立即断开，必须重新配对。")) return;
        const r = await api("/api/trust/revoke", "POST", { node_id: id });
        toast(r.notified ? "已撤销信任，并已通知对端" : "已本地撤销信任（对端通知未送达，不影响本地生效）");
        await refresh(true); return;
      }
    } catch (e) {
      toast(e.message || String(e), true);
      await refresh(false);
    }
  });
  $("form-pair-start").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const address = $("pair-address").value.trim();
    const code = $("pair-code").value.trim();
    if (!address || !code) { toast("请填写地址与 6 位配对码", true); return; }
    try {
      const r = await api("/api/pair/start", "POST", { address: address, code: code });
      toast("已发起配对：SAS " + r.sas + "，请核对后点确认");
      $("pair-code").value = "";
      await refresh(true);
    } catch (e) {
      toast("发起配对失败：" + e.message, true);
    }
  });
  $("ops-peer").addEventListener("change", () => { loadOpsEvents(); });
  $("ops-refresh").addEventListener("click", () => { setOpsDownloadNote("", ""); loadOpsEvents(); });
  setInterval(() => {
    if (!state || !state.pairing || !state.pairing.window_open) return;
    const el = $("pair-count");
    if (el) {
      const left = Math.max(0, Math.ceil((state.pairing.expires_at - Date.now()) / 1000));
      el.textContent = String(left);
      if (left <= 0) refresh(false);
    }
  }, 500);
  refresh(true);
  setInterval(() => refresh(false), 1600);
})();
</script>
</body>
</html>
"""


def _ops_detail(code: str, op: str = "") -> str:
    if code == "forbidden":
        if op == "events.thumb":
            what = "看缩略图"
        elif op == "events.file":
            what = "取原文件（events.file）"
        else:
            what = "看事件清单"
        return f"对方还没给你开权限：让对方在『蜂群网络 → 信任列表 → 授权』里打开『{what}』"
    return {
        "unreachable": "对方不在线或没响应",
        "rate_limited": "请求太频繁，稍后再试",
        "not_found": "对方说没有这条数据",
        "internal": "对方处理出错",
        "bad_request": "请求参数不对",
    }.get(code, "对方处理出错")


def _ops_file_detail(code: str, message: str = "") -> str:
    """events.file 路由的 detail：bad_request 优先用 MU 原文（如「文件超过 200 MB 上限」）。"""
    if code == "bad_request" and isinstance(message, str) and message.strip():
        return message.strip()
    return _ops_detail(code, "events.file")


def _ops_http_status(code: str) -> int:
    return {
        "forbidden": 403,
        "not_found": 404,
        "rate_limited": 429,
        "bad_request": 400,
        "internal": 502,
        "unreachable": 502,
    }.get(code, 502)


def _pump_download(fetch_chunk: Any, write_headers: Any, write_bytes: Any,
                   first_chunk: Dict[str, Any]) -> Tuple[bool, str, int]:
    """流式转发 events.file 分块（纯逻辑，可单测）。

    返回 (ok, error_code, written)：
    - 首块校验失败（尚未写响应头）→ (False, "internal", 0)
    - 响应头/正文写出时客户端断开 → (False, "client_closed", 已写字节)
    - 后续块 OpsError → (False, exc.code, 已写字节)
    - 后续块 0 进展 / 头不符 / 越过大小 / 块数超限 → (False, "internal", 已写字节)
    - 全部写完 → (True, "", 已写总字节)
    """
    try:
        size = int(first_chunk["size"])
        ctype = str(first_chunk["content_type"])
        first_data = first_chunk["data"]
        off0 = int(first_chunk["offset"])
        len0 = int(first_chunk["length"])
    except Exception:
        return False, "internal", 0
    if (ctype not in ops_mod.FILE_CONTENT_TYPES
            or not (1 <= size <= ops_mod.FILE_MAX_BYTES)
            or off0 != 0 or not isinstance(first_data, (bytes, bytearray))
            or len0 != len(first_data)
            or not (1 <= len0 <= ops_mod.FILE_CHUNK_MAX)
            or len0 > size):
        return False, "internal", 0

    try:
        write_headers(first_chunk)
    except (BrokenPipeError, ConnectionResetError, OSError):
        return False, "client_closed", 0
    written = 0
    try:
        write_bytes(bytes(first_data))
    except (BrokenPipeError, ConnectionResetError, OSError):
        return False, "client_closed", 0
    written = len0
    offset = len0
    blocks = 1
    max_blocks = (size + ops_mod.FILE_CHUNK_MAX - 1) // ops_mod.FILE_CHUNK_MAX + 1
    while offset < size:
        if blocks >= max_blocks:
            return False, "internal", written
        req_len = min(ops_mod.FILE_CHUNK_MAX, size - offset)
        try:
            chunk = fetch_chunk(offset, req_len)
        except ops_mod.OpsError as exc:
            return False, exc.code, written
        except Exception:
            return False, "internal", written
        if not isinstance(chunk, dict):
            return False, "internal", written
        try:
            c_ctype = str(chunk["content_type"])
            c_size = int(chunk["size"])
            c_off = int(chunk["offset"])
            c_len = int(chunk["length"])
            c_data = chunk["data"]
        except Exception:
            return False, "internal", written
        if (c_ctype != ctype or c_size != size or c_off != offset
                or not isinstance(c_data, (bytes, bytearray))
                or c_len != len(c_data)
                or not (1 <= c_len <= ops_mod.FILE_CHUNK_MAX)
                or c_len > req_len or offset + c_len > size):
            return False, "internal", written
        try:
            write_bytes(bytes(c_data))
        except (BrokenPipeError, ConnectionResetError, OSError):
            return False, "client_closed", written
        written += c_len
        offset += c_len
        blocks += 1
    return True, "", written


class _AdminHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        svc = getattr(self.server, "service", None)
        if svc:
            try:
                status = args[1] if len(args) > 1 else ""
                svc.log(f"[hive-admin] {self.command} {urlsplit(self.path).path} {status}")
            except Exception:
                pass

    def _send(self, status: int, data: bytes, content_type: str,
              cache_control: str = "no-store") -> None:
        will_close = bool(getattr(self, "close_connection", False) or
                          (self.headers.get("Connection") or "").lower() == "close")
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", cache_control)
            self.send_header("Connection", "close" if will_close else "keep-alive")
            self.end_headers()
            self.wfile.write(data)
            self.wfile.flush()
            if will_close:
                self.close_connection = True
        except Exception as exc:
            svc = getattr(self.server, "service", None)
            if svc is not None:
                try:
                    svc.log(f"[hive-admin] 响应写出失败: {type(exc).__name__}")
                except Exception:
                    pass
            self.close_connection = True

    def _send_json(self, status: int, obj: Dict[str, Any]) -> None:
        self._send(status, json_bytes(obj), "application/json; charset=utf-8")

    def _send_error(self, exc: HiveError) -> None:
        self._send_json(exc.status, {"error": {"code": exc.code, "message": exc.message,
                                               "retryable": exc.retryable}})

    def _read_json(self) -> Dict[str, Any]:
        hdr = self.headers.get("Content-Length")
        if hdr is None:
            length = 0
        else:
            try:
                length = int(hdr)
            except ValueError as exc:
                raise HiveError("bad_request", "非法 Content-Length") from exc
        if length < 0 or length > MAX_HTTP_BODY:
            raise HiveError("bad_request", "请求体过大")
        raw = self.rfile.read(length) if length else b""
        if len(raw) != length:
            raise HiveError("bad_request", "请求体不完整")
        if not raw:
            return {}
        try:
            obj = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise HiveError("bad_request", "请求体不是合法 UTF-8 JSON") from exc
        if not isinstance(obj, dict):
            raise HiveError("bad_request", "JSON body 必须是对象")
        return obj

    def _require_str(self, body: Dict[str, Any], key: str) -> str:
        v = body.get(key)
        if not isinstance(v, str) or not v.strip():
            raise HiveError("bad_request", f"缺少 {key}")
        return v.strip()

    def _is_loopback(self) -> bool:
        addr = getattr(self, "client_address", None)
        return bool(addr) and addr[0] == "127.0.0.1"

    def _log_admin(self, svc: Any, msg: str) -> None:
        try:
            svc.log(msg)
        except Exception:
            pass

    def _ops_peer_ok(self, svc: Any, peer: str) -> bool:
        if not peer:
            return False
        self_id = getattr(getattr(svc, "identity", None), "node_id", None)
        if self_id and peer == self_id:
            return False
        try:
            return bool(svc.trust_store.is_trusted(peer))
        except Exception:
            return False

    def _handle_ops_events(self, svc: Any) -> None:
        qs = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
        peer = (qs.get("peer") or [""])[0].strip()
        if not peer or not svc.trust_store.is_trusted(peer):
            self._send_json(400, {"ok": False, "error": "bad_request", "detail": "不是已信任设备"})
            return
        limit = 20
        if "limit" in qs:
            raw_limit = (qs.get("limit") or [""])[0].strip()
            if not re.fullmatch(r"[0-9]+", raw_limit or ""):
                self._send_json(400, {"ok": False, "error": "bad_request",
                                      "detail": "limit 必须是 1–50 的整数"})
                return
            limit_val = int(raw_limit)
            if limit_val < 1 or limit_val > 50:
                self._send_json(400, {"ok": False, "error": "bad_request",
                                      "detail": "limit 必须是 1–50 的整数"})
                return
            limit = limit_val
        try:
            result = ops_mod.ops_call(svc, peer, "events.list", {"limit": limit})
            if not isinstance(result, dict) or not isinstance(result.get("items"), list):
                raise ops_mod.OpsError("internal", "对方回复看不懂", 0)
            items = result["items"]
            count = result.get("count")
            if isinstance(count, bool) or not isinstance(count, int):
                count = len(items)
            self._send_json(200, {"ok": True, "items": items, "count": count})
        except ops_mod.OpsError as exc:
            self._send_json(200, {"ok": False, "error": exc.code,
                                  "detail": _ops_detail(exc.code, "events.list")})
        except Exception as exc:
            self._log_admin(svc, f"[hive-admin] ops events 异常 {type(exc).__name__}")
            self._send_json(200, {"ok": False, "error": "internal",
                                  "detail": _ops_detail("internal", "events.list")})

    def _handle_ops_thumb(self, svc: Any) -> None:
        qs = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
        peer = (qs.get("peer") or [""])[0].strip()
        if not peer or not svc.trust_store.is_trusted(peer):
            self._send_json(400, {"ok": False, "error": "bad_request", "detail": "不是已信任设备"})
            return
        event_id = (qs.get("id") or [""])[0].strip()
        if not event_id:
            self._send_json(400, {"ok": False, "error": "bad_request", "detail": "缺少事件 id"})
            return
        try:
            data = ops_mod.ops_thumb(svc, peer, event_id)
        except ops_mod.OpsError as exc:
            self._send_json(_ops_http_status(exc.code),
                            {"ok": False, "error": exc.code,
                             "detail": _ops_detail(exc.code, "events.thumb")})
            return
        except Exception as exc:
            self._log_admin(svc, f"[hive-admin] ops thumb 异常 {type(exc).__name__}")
            self._send_json(502, {"ok": False, "error": "internal",
                                  "detail": _ops_detail("internal", "events.thumb")})
            return
        self._send(200, bytes(data), "image/jpeg", cache_control="no-store")

    def _handle_ops_file_check(self, svc: Any) -> None:
        qs = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
        peer = (qs.get("peer") or [""])[0].strip()
        event_id = (qs.get("id") or [""])[0].strip()
        if not self._ops_peer_ok(svc, peer) or not RE_OPS_EVENT_ID.fullmatch(event_id):
            ops_mod._write_audit(svc, peer, "events.file", False, "bad_request", 0)
            self._send_json(200, {"ok": False, "error": "bad_request",
                                  "detail": "事件编号不合法/不是已信任设备"})
            return
        try:
            chunk = ops_mod.ops_file_chunk(svc, peer, event_id, 0, 1)
            ops_mod._write_audit(svc, peer, "events.file", True, "", 1)
            self._send_json(200, {"ok": True, "size": int(chunk["size"]),
                                  "content_type": str(chunk["content_type"])})
        except ops_mod.OpsError as exc:
            ops_mod._write_audit(svc, peer, "events.file", False, exc.code, 0)
            self._send_json(200, {"ok": False, "error": exc.code,
                                  "detail": _ops_file_detail(exc.code, exc.message)})
        except Exception as exc:
            self._log_admin(svc, f"[hive-admin] ops file check 异常 {type(exc).__name__}")
            ops_mod._write_audit(svc, peer, "events.file", False, "internal", 0)
            self._send_json(200, {"ok": False, "error": "internal",
                                  "detail": _ops_detail("internal", "events.file")})

    def _handle_ops_file(self, svc: Any) -> None:
        qs = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
        peer = (qs.get("peer") or [""])[0].strip()
        event_id = (qs.get("id") or [""])[0].strip()
        if not self._ops_peer_ok(svc, peer):
            ops_mod._write_audit(svc, peer, "events.file", False, "bad_request", 0)
            self._send_json(400, {"ok": False, "error": "bad_request", "detail": "不是已信任设备"})
            return
        if not RE_OPS_EVENT_ID.fullmatch(event_id):
            ops_mod._write_audit(svc, peer, "events.file", False, "bad_request", 0)
            self._send_json(400, {"ok": False, "error": "bad_request", "detail": "事件编号不合法"})
            return
        try:
            first = ops_mod.ops_file_chunk(svc, peer, event_id, 0, ops_mod.FILE_CHUNK_MAX)
        except ops_mod.OpsError as exc:
            ops_mod._write_audit(svc, peer, "events.file", False, exc.code, 0)
            self._send_json(_ops_http_status(exc.code),
                            {"ok": False, "error": exc.code,
                             "detail": _ops_file_detail(exc.code, exc.message)})
            return
        except Exception as exc:
            self._log_admin(svc, f"[hive-admin] ops file 首块异常 {type(exc).__name__}")
            ops_mod._write_audit(svc, peer, "events.file", False, "internal", 0)
            self._send_json(502, {"ok": False, "error": "internal",
                                  "detail": _ops_detail("internal", "events.file")})
            return

        sent = {"headers": False}

        def _write_headers(ch: Dict[str, Any]) -> None:
            ctype = str(ch.get("content_type") or "")
            ext = "mp4" if ctype == "video/mp4" else "m4a"
            sent["headers"] = True
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Disposition",
                             f'attachment; filename="event-{event_id}.{ext}"')
            self.send_header("Content-Length", str(int(ch["size"])))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()

        def _write_bytes(data: bytes) -> None:
            self.wfile.write(data)
            self.wfile.flush()

        def _fetch(off: int, length: int) -> Dict[str, Any]:
            return ops_mod.ops_file_chunk(svc, peer, event_id, off, length)

        ok, err_code, written = _pump_download(_fetch, _write_headers, _write_bytes, first)
        ops_mod._write_audit(svc, peer, "events.file", ok, err_code, written)
        self.close_connection = True
        if ok or sent["headers"]:
            return
        self._send_json(_ops_http_status(err_code),
                        {"ok": False, "error": err_code,
                         "detail": _ops_detail(err_code, "events.file")})

    def _handle_peer_caps(self, svc: Any) -> None:
        qs = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
        peer = (qs.get("peer") or [""])[0].strip()
        if not peer or not svc.trust_store.is_trusted(peer):
            self._send_json(400, {"ok": False, "error": "bad_request", "detail": "不是已信任设备"})
            return
        try:
            detail = ops_mod.peer_caps_detail(svc, peer)
        except ops_mod.OpsError as exc:
            detail_text = "对方不在线或没响应" if exc.code == "unreachable" else (exc.message or _ops_detail(exc.code))
            self._send_json(200, {"ok": False, "error": exc.code, "detail": detail_text})
            return
        except Exception as exc:
            self._log_admin(svc, f"[hive-admin] peer caps 异常 {type(exc).__name__}")
            self._send_json(200, {"ok": False, "error": "unreachable", "detail": "对方不在线或没响应"})
            return
        self._send_json(200, {
            "ok": True,
            "caps": detail.get("caps"),
            "caps_digest": detail.get("caps_digest"),
            "verified": detail.get("verified"),
            "checks": detail.get("checks"),
            "node": detail.get("node"),
        })

    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        loop_paths = ("/api/ops/events", "/api/ops/thumb", "/api/peer/caps",
                      "/api/ops/file/check", "/api/ops/file")
        if path in loop_paths and not self._is_loopback():
            self._send_json(403, {"ok": False, "error": "forbidden", "detail": "只允许本机访问"})
            return
        svc = self.server.service
        if path in ("/", "/api/page"):
            data = ADMIN_PAGE.encode("utf-8")
            self._send(200, data, "text/html; charset=utf-8")
            return
        if path == "/api/state":
            try:
                self._send_json(200, svc.get_admin_state())
            except HiveError as exc:
                self._send_error(exc)
            except Exception:
                self._send_error(HiveError("internal", "获取状态失败"))
            return
        if path == "/api/health":
            self._send_json(200, {"ok": True, "ts": now_ms(), "node_status": svc.node_status})
            return
        if path == "/api/ops/events":
            self._handle_ops_events(svc)
            return
        if path == "/api/ops/thumb":
            self._handle_ops_thumb(svc)
            return
        if path == "/api/ops/file/check":
            self._handle_ops_file_check(svc)
            return
        if path == "/api/ops/file":
            self._handle_ops_file(svc)
            return
        if path == "/api/peer/caps":
            self._handle_peer_caps(svc)
            return
        self._send_error(HiveError("not_found", "管理面接口不存在"))

    def do_POST(self) -> None:
        path = urlsplit(self.path).path
        svc = self.server.service
        try:
            body = self._read_json()
            if path in ("/api/pair/open", "/api/pair/window/open"):
                result = svc.open_pair_window(body.get("ttl_s"))
                self._send_json(200, result)
                return
            if path in ("/api/pair/close", "/api/pair/window/close"):
                result = svc.close_pair_window()
                self._send_json(200, result)
                return
            if path == "/api/pair/start":
                address = self._require_str(body, "address")
                code = body.get("code")
                if code is None:
                    raise HiveError("bad_request", "缺少 code")
                result = svc.pair_start(address, code)
                self._send_json(200, result)
                return
            if path == "/api/pair/confirm":
                result = svc.pair_confirm(self._require_str(body, "pair_id"))
                self._send_json(200, result)
                return
            m = RE_REQ_CONFIRM.match(path)
            if m:
                pair_id = body.get("pair_id") or m.group(1)
                result = svc.pair_confirm(str(pair_id))
                self._send_json(200, result)
                return
            if path == "/api/pair/deny":
                result = svc.pair_deny(self._require_str(body, "pair_id"))
                self._send_json(200, result)
                return
            m = RE_REQ_REJECT.match(path)
            if m:
                pair_id = body.get("pair_id") or m.group(1)
                result = svc.pair_deny(str(pair_id))
                self._send_json(200, result)
                return
            if path == "/api/trust/revoke":
                result = svc.revoke_trust(self._require_str(body, "node_id"))
                self._send_json(200, result)
                return
            self._send_error(HiveError("not_found", "管理面接口不存在"))
        except HiveError as exc:
            self._send_error(exc)
        except Exception as exc:
            svc.log(f"[hive-admin] 处理异常 {type(exc).__name__}")
            self._send_error(HiveError("internal", "管理面内部错误"))


class AdminServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address, service: Any):
        self.service = service
        super().__init__(server_address, _AdminHandler)

    def handle_error(self, request, client_address) -> None:
        return


def start_admin_server(service: Any, port: int) -> Any:
    """只绑 127.0.0.1；返回 (server, thread, actual_port)。"""
    srv = AdminServer(("127.0.0.1", int(port)), service)
    actual_port = int(srv.server_address[1])
    th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.2},
                          name="hive-admin-http", daemon=True)
    th.start()
    return srv, th, actual_port