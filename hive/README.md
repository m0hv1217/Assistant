# 蜂群 HiveLink v0 · Assistant 端底座（子批 A + C1）

本目录是 Assistant（电脑端 Python）的 **HiveLink v0 最小双节点实验底座**，独立进程、独立端口、独立数据目录，**不改**旧 `phone` 网关、`Controller`、`ASR`、`CV`、`TTS`、`start_all.py`、`stop_all.py` 与旧 `/api/v1/*`。

设计依据：`docs/设计-蜂群节点协议HiveLink-v0.3-20261216.md`（含 §9.1 2026-12-17 勘误：签名载荷固定 11 个字段）。

## 本批能力（v0）

- 身份：UUIDv4 `node_id`、每次进程启动换新的 `boot_id`、EC P-256 密钥、20 年自签 X.509 v3 证书、`key_version=1`、`key_fingerprint="sha256:"+SHA-256(SPKI DER)`。
- 能力表：`caps_schema_version=1`、`caps_revision>=1`、至少 `ui.display=available`、`limits`、自指可复算的 `caps_digest`；支持对端能力表版本合并（§5.1，四项绑定校验，见下）。
- 发现：UDP `hive-announce` 广播（默认每 4 秒）、15 秒候选过期、忽略自己/非 `hive-announce`/畸形包。
- 配对：6 位码窗口（默认 120 秒）、5 次错锁 60 秒、每 IP 每分钟 10 次尝试；临时 TLS 1.3 单向配对端口只挂 `/hive/v0/pair/*`；双方各自确认；SAS；`sig_a`/`sig_b` 互验；原子写信任；`pair_id` 与配对码一次性。
- 正常通信：仅 TLS 1.3 双向（mTLS + SPKI 指纹固定）；`whoami / ping / caps / table / table/sync / bye / revoke`；HTTP/1.1 keep-alive；维护按 `node_id` 的活动连接表。
- 声明/节点表：11 字段 JCS+ECDSA 签名声明、`table/sync` 交换、counter 合并/冲突/回滚保护、本机 TTL、链路状态、`signature_valid / identity_verified / trust_status` 三字段分离；节点表行记录对端 `caps_revision / caps_schema_version / caps_digest / caps_conflict`。
- 中继掉线：直连邻居 `link_status` 变 `suspect/down`（含 `bye`、撤销）时，经它看的 relayed 行立刻 `node_status=unknown`、`link_status=unknown`。
- 停服：`stop_network()/Ctrl+C` 先对每个已信任直连邻居尽力 `POST /hive/v0/bye`（短超时、失败忽略），再关监听。
- 撤销：先尽力通知对端 → 本地标 `revoked` 并写审计 → 关闭所有旧会话 → 重建 TLS 信任表；对端收到后对称撤销。
- 管理面：只绑 `127.0.0.1` 的 HTML 管理页 + 固定 JSON API。
- 跨设备可见性 v1（只读）：作为 ops 客户端经 mTLS 调对端 `/hive/v0/ops`（`events.list` / `events.thumb` / `events.file`）；管理页含「能力详情」弹层与「手机事件（v1）」区块（缩略图显示/占位、原文件下载按钮、中文原因常驻）；本机仍**不**提供 `/hive/v0/ops` 服务端（404）。
- v0 首版**不做**（历史范围；MU/Kotlin 端与真机联调已在后续批次完成）：2 跳完整节点表界面、`/ops` 服务端（Assistant 的 `/hive/v0/ops` 仍返回 404；v1 只做客户端）、密钥轮换（404）、BLE/mDNS/跨网段/互联网穿透、`start_all/stop_all` 接入。

## 启动 / 停止

```powershell
$py = "<PYTHON_EXE>"
Set-Location "<ASSISTANT_ROOT>"
& $py hive\run_hive.py
```

默认监听：

| 用途 | 地址 | 说明 |
|---|---|---|
| HTTPS mTLS 主端口 | `0.0.0.0:8940` | `/hive/v0/*`，仅 TLS 1.3，必须已信任客户端证书 |
| 管理页 / JSON API | `127.0.0.1:8941` | **只绑回环**；`http://127.0.0.1:8941/` |
| UDP 发现 | `0.0.0.0:8931` | 与手机网关同端口共存（两边都设 `SO_REUSEADDR`，互相忽略 `mu-announce` / `hive-announce`） |
| 配对临时端口 | 系统分配，或 `--pair-port N` | 仅在配对窗口打开期间监听，窗口关闭/过期即关闭并停止 TLS 监听 |

参数：

```text
--port 8940              HTTPS 主端口
--admin-port 8941        回环管理页端口
--discovery-port 8931    UDP 发现端口（多实例测试时两个实例必须用同一个端口）
--pair-port 0            配对临时端口，0=系统分配
--data-dir DIR           数据目录（默认 data/hive；不可写时回退 hive_data/）
--name NAME              节点显示名（≤32 字符，持久到 identity.json）
--caps-revision N        仅测试用：覆盖本机能力表 caps_revision（默认 1，必须 >=1；
                         正常部署不要使用，仅用于造 revision 变化验证合并）
```

停止：按 `Ctrl+C`。退出流程会对每个已信任直连邻居尽力发送 `bye`（短超时，失败忽略），随后关闭监听。本批**没有**接入 `start_all.py`/`stop_all.py`，`stop_all.py` 不会停 hive 进程。

### 双击入口（启动 / 停止蜂群.bat）

- 根目录 `启动蜂群.bat`（GBK + CRLF，风格同 `启动手机网关.bat`）：用 snn_env 的 python 跑 `hive\run_hive.py`，窗口里给出管理页 `http://127.0.0.1:8941/`；退出后执行 `echo 蜂群已退出。按任意键关闭窗口。` + `pause >nul`，所以**启动窗口会停在「按任意键关闭」**。
- 根目录 `停止蜂群.bat`：只匹配 `python.exe` / `pythonw.exe` 且命令行含 `hive\run_hive.py`（或 `/` 版）的进程并结束，不误杀其它 Python；没有进程时提示「蜂群没在跑」。
- **停止是硬杀、不发 `bye`**：对端收不到告别，要等 90 秒无流量判 `suspect`、180 秒判 `down`；想优雅停服请用 `Ctrl+C`。
- **`data/hive` 是电脑端真实身份**（首次启动生成，不要随意删）；手机/平板第一次连入时，要在管理页 `http://<电脑IP>:8941/` 各配对一次。

## 数据目录

默认 `data/hive/`；如果 `data/hive` 无法创建/写入，自动回退工程根 `hive_data/`，并打印中文提示：

```text
[hive] data/hive 不可写（...），已回退到 hive_data/
```

文件：

```text
identity.json          长期公开身份字段（node_id/proto/name/key_version/created_at/
                       identity_public_key/key_fingerprint/key_storage）
identity_key.pem       身份私钥（EC P-256 PKCS#8，0600；Windows 只有只读位）
identity_cert.pem      自签 X.509 v3 证书（可用同一密钥重签，SPKI 指纹不变）
counter.json           持久递增 counter；counter.json.bak 为备份副本
trust/<node_id>.json   对端信任记录（trusted/revoked、证书 PEM、地址线索等）
nodes.json             本机节点表视图（含 caps_revision/caps_conflict/已校验对端 caps 摘要）
audit.log              配对/撤销/counter 回滚等审计（JSON 行）
```

- `boot_id` 每次进程启动重新随机生成，**不落盘**；`identity.json` 只保存长期身份字段。运行时 `whoami`、管理状态、发现广播都会带当前 `boot_id`。
- 代码保留 `os.chmod(key_path, 0o600)`；POSIX 生效，Windows 只支持只读位（无实际 0600 效果，已在代码注释说明）。
- 数据目录不通过任何 HTTP 路径对外暴露；hive 不提供静态文件服务。

## 指纹显示规则

- 完整值：`key_fingerprint = "sha256:" + 64 位小写 hex(SHA-256(DER SubjectPublicKeyInfo))`（**不是**整张证书哈希）。
- 界面显示：取 `sha256:` 后的**前 16 位 hex**，大写后按 4 位一组，例：`FAA4-70E0-1A46-B2D8`；完整指纹以等宽小字显示在下方。
- 管理 API `self.key_fingerprint` 是完整值，`self.key_fingerprint_display` 是上述短显示。

## 管理 JSON API（供 QA / 集成测试驱动）

所有管理 API 只监听 `127.0.0.1`，返回普通 JSON（不是 `/hive/v0` 的协议信封）。

### `GET /api/state`

```json
{
  "self": {
    "node_id": "…", "name": "…", "key_version": 1,
    "key_fingerprint": "sha256:…",
    "key_fingerprint_display": "FAA4-70E0-1A46-B2D8",
    "node_status": "ready", "boot_id": "…",
    "proto": "hive/0.1", "port": 8940, "admin_port": 8941,
    "discovery_port": 8931, "created_at": 0, "key_storage": "software_file"
  },
  "discovered": [
    {"node_id": "…", "name": "…", "address": "192.168.1.20",
     "port": 8950, "pairing": false, "pair_port": null, "last_heard_ms": 0}
  ],
  "trust": [
    {"node_id": "…", "name": "…", "key_fingerprint": "sha256:…",
     "trust_status": "trusted", "paired_at": 0, "key_version": 1, "revoked_at": null}
  ],
  "nodes": [ /* 节点表行：含 self + 对端；三字段分离、statement、source、link_status，
                 caps_revision（来自已接受声明）、caps_conflict、caps_schema_version、caps_digest、
                 caps_verified_revision / caps_verified_digest / caps_verified_schema_version（GET /caps 四项校验通过后） */ ],
  "pairing": {
    "window_open": false, "code": null, "pair_port": null, "expires_at": null,
    "pending": [
      {"pair_id": "…", "peer": {"node_id": "…", "name": "…", "key_fingerprint": "…"},
       "sas": "49A0-1CB0", "role": "target"}
    ],
    "outgoing": [
      {"pair_id": "…", "peer": {"node_id": "…", "name": "…", "key_fingerprint": "…"},
       "sas": "49A0-1CB0", "state": "awaiting_confirm"}
    ]
  }
}
```

### 配对与信任

| 方法 | 路径 | 请求 body | 成功响应 |
|---|---|---|---|
| POST | `/api/pair/open`（别名 `/api/pair/window/open`） | `{"ttl_s": 120}`（可省，最大 clamp 120） | `{"code":"123456","pair_port":54321,"expires_at":…}` |
| POST | `/api/pair/close`（别名 `/api/pair/window/close`） | `{}` | `{"closed":true}` |
| POST | `/api/pair/start` | `{"address":"IP:pair_port 或发现到的裸 IP","code":"123456"}` | `{"pair_id":"…","peer":{"node_id":"…","name":"…","key_fingerprint":"…"},"sas":"49A0-1CB0","state":"awaiting_confirm"}` |
| POST | `/api/pair/confirm`（别名 `/api/pair/request/<pair_id>/confirm`） | `{"pair_id":"…"}` | A 侧完成后 `{"state":"trusted",…}`；B 侧 `{"state":"confirmed_peer",…}`；B 尚未确认时 A 侧返回 `{"state":"awaiting_confirm",…}`（后台会自动重试，也可再次 confirm） |
| POST | `/api/pair/deny`（别名 `/api/pair/request/<pair_id>/reject`） | `{"pair_id":"…"}` | `{"denied":true}` |
| POST | `/api/trust/revoke` | `{"node_id":"…"}` | `{"revoked":true,"node_id":"…","notified":true|false}` |

`pair/start` 的 `address` 支持：`IP:pair_port`、`IP`（从发现列表自动找唯一配对窗口）、发现列表里的主端口（自动改用该节点广播的 `pair_port`）、`http(s)://host:port`、`hive-pair://host:port/<node_id>`。

### 页面

- `GET /` 或 `GET /api/page`：中文管理页（本机身份/指纹 4-4、发现列表、配对窗口码与倒计时、发起/确认/拒绝、信任列表与撤销、节点表「它自己说」vs「我这边」两列）。
- `GET /api/health`：`{"ok":true,"ts":…,"node_status":"ready"}`（冒烟辅助）。

## `/hive/v0/*` 正常端口协议

所有请求/响应为轻信封：

```json
{"proto":"hive/0.1","message_id":"<uuid>","created_at":1797400000000,"body":{…}}
```

错误为用户 `{"proto":"hive/0.1","message_id":"…","created_at":…,"error":{"code":"forbidden","message":"…","retryable":false}}`。
兼容接受裸 body（不带信封）的请求；正常响应始终带信封。身份只从 TLS 对端证书（SPKI → 信任记录）取得，绝不从 body 取。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/hive/v0/whoami` | 自身身份 + `node_status` + `status`（Assistant 无电池：`battery:null`、`temperature_c:null`、真实 `storage_free_bytes`、`busy:false`） |
| GET | `/hive/v0/ping` | 心跳，`{"ok":true,"ts":…}` |
| GET | `/hive/v0/caps` | 能力表 + `caps_digest` |
| GET | `/hive/v0/table` | `{nodes:[…],seen:{…},updated_at:…}` |
| POST | `/hive/v0/table/sync` | 请求 `{since, statements}`；响应 `{statements, seen}`（`message_id` 幂等缓存） |
| POST | `/hive/v0/bye` | 告别；对端把该直连 `link_status` 置 `down` 后关闭连接 |
| POST | `/hive/v0/revoke` | 撤销通知，body `{"target_node_id":"<收件人自己>"}`；收到后对称撤销「发送者」的信任 |
| POST | `/hive/v0/ops` / `/hive/v0/key/rotate` | 本机作为服务端不提供，返回 `404 not_found`（v0；v1 只做 ops **客户端**调用对端，见下节） |
| — | `/hive/v0/pair*` 在主端口 | 返回 `404`（配对接口只在临时配对端口） |

### 配对端口协议（仅窗口内）

- TLS 1.3 单向（服务端出示自身证书，不要求客户端证书）；只接受 `POST /hive/v0/pair/begin|accept|cancel`，其它路径/方法 404/403；窗口关闭或到期立即关闭监听。
- `pair/begin` 请求 body：`{code, proto, node_id, name, identity_public_key, nonce_a, key_fingerprint?, key_version?, identity_certificate?, main_port?}`。
  响应 body：`{pair_id, expires_in:120, expires_at, nonce_b, peer:{node_id,name,identity_public_key,identity_certificate,key_fingerprint,key_version,main_port}, a:{…}, b:{…}}`（同时保留 §7.2 与 §10.3 的字段口径）。
- `pair/accept` 请求 body：`{pair_id, sig_a, confirmed:true}`；响应 body：`{accepted:true, sig_b}`。
- `pair/cancel` 请求 body：`{pair_id}`；响应 body：`{cancelled:true}`。
- **实现补充**：为让 Python 标准库 `SSLContext` 能用「对端证书 PEM」做信任锚，双方在配对时额外交换 `identity_certificate`（自己身份证书的 PEM）和 `main_port`（正常主端口）。`identity_certificate` 的 SPKI 必须与 `identity_public_key` 一致；不交换也不影响 SAS/签名验证，但后续 mTLS 需要本地信任记录里有该对端证书。
- ctx（JCS）= `{proto,pair_id,a_node_id,b_node_id,a_key_fingerprint,b_key_fingerprint,nonce_a,nonce_b}`；SAS = SHA-256(JCS(ctx)) 前 8 hex 大写 4-4；`sig_a/sig_b` = ECDSA(`b"hivelink-pair-confirm-v0\n"+JCS(ctx)`) DER base64。
- 双方各自确认才写信任（B 在验到 `sig_a` 且已确认时原子写信任后返回 `sig_b`；A 验 `sig_b` 通过后写信任）；码错/过期/取消/重放/只一方确认均不写信任。

## 签名声明与节点表要点

- 签名载荷 = `b"hivelink-node-statement-v0\n" + JCS(11 个签名字段)`；11 字段见 `hive/__init__.py` 的 `SIGNED_STATEMENT_FIELDS`。外层 `identity_public_key`、`signature_alg="ecdsa-p256-sha256"`、`signature` 不参与签名；运行时额外携带非签名 `key_fingerprint`，验签前校验 `key_fingerprint == sha256(SPKI)` 自洽。
- 已信任节点的声明必须用本地信任记录里的公钥验签；未知节点只能用声明自带公钥验签并标 `signature_valid=true / identity_verified=false / trust_status=unknown`，不会自动写信任。
- counter：`counter.json` 持久递增、先 fsync 落盘再签名；合并按 `(origin_node_id, counter)` 更大胜出；同 counter 同内容忽略；同 counter 异内容标 `conflict` 且不选边；旧 counter 丢弃。
- 回滚保护：`table/sync` 响应带 `seen:{node_id:max_counter}`；若 `seen[自己] > 本机 counter` → 停止签名、`node_status=maintenance`、写审计并打日志。（服务端也接受请求体里附带的 `seen` 做同样的保护，便于测试。）
- TTL：`local_expiry = received_at + min(expires_at - issued_at, 300000)`；到期后节点行 `node_status=unknown`（不再当在线证据）。已过期声明在入表前即被拒收。
- 链路观测：30 秒心跳/同步流量；90 秒无已认证流量 → `suspect`；180 秒 → `down`；`bye` → `down`；收到任何已认证请求 → `up`。

## 能力表版本合并（v0.3 §5.1）

声明入表时记录该 origin 的 `caps_revision / caps_digest / caps_schema_version`（已接受声明），并按下表合并：

| 收到声明 | 处理 |
|---|---|
| revision 更大（含首次收到） | 记录声明并标「待取 caps」；后台线程只对**已信任直连邻居**走 mTLS `GET /hive/v0/caps`，失败按 2/5/10/30 秒退避重试，不阻塞 `table/sync`，也不丢声明 |
| revision 更小 | 能力表部分丢弃，不覆盖已接受值；声明本身仍按 counter 规则入表 |
| 同 revision 同 digest | 忽略重复（不重新取回） |
| 同 revision 异 digest | 置 `caps_conflict=true`，告警、不选边，保留已接受能力表 |

取回全文后必须同时通过四项绑定校验，才写入 `peer_caps[origin]={revision,digest,schema_version}` 并清除 `caps_conflict`：

1. 对取回体重算 `caps_digest` == 取回体自带 `caps_digest`；
2. 取回 `caps_digest` == 该 origin 已接受声明里的 `caps_digest`；
3. 取回 `caps_revision` == 已接受声明里的 `caps_revision`；
4. 取回 `caps_schema_version` == 已接受声明里的 `caps_schema_version`。

任一项不符：不更新旧值、置 `caps_conflict=true`、写审计 `caps_conflict` 并记日志；未来合法更高 revision 取回校验通过后可清除冲突。
网络失败/端点不可达：保留旧值，写审计 `caps_fetch_failed`，退避重试，不崩溃。
`/api/state` 的 `nodes` 每行带 `caps_revision` 与 `caps_conflict`；管理页节点表在冲突时显示「能力表冲突」。
审计事件：`caps_pending`、`caps_updated`、`caps_conflict`、`caps_ignored_old_revision`、`caps_fetch_failed`、`relay_down`。

## 中继掉线与停服 bye

- `NodeTable.mark_relay_down(peer_id)`：把所有 `source.kind=relayed` 且 `source.via` 含该 peer 的行置 `node_status=unknown`、`link_status=unknown`。
- 调用时机：`record_link_down`（`bye`、收到 `revoke`、本地撤销）以及 `effective_rows` 观察到直连邻居 90 秒 `suspect` / 180 秒 `down` 时。
- `stop_network()`：先停同步/能力表后台线程，再对每个已信任直连邻居用 1 秒短超时尽力 `POST /hive/v0/bye`（失败忽略并记日志），最后关闭配对、发现、主端口与连接。
- `bye` 后的迟到请求保护：收到邻居 `POST /hive/v0/bye` 后，本机记录 `link_down_at` 并进入 5 秒保护窗（`NodeTable.BYE_UP_GUARD_MS`）。窗内该邻居迟到/在途的已认证请求（whoami、table/sync 等）及带它的中继声明仍可处理/合并，但不会把直连行从 `down/closed` 翻回 `up/active`，经它看的 relayed 行保持 `unknown`；出站同步响应在窗内直接丢弃。保护窗过期后，新的已认证流量可恢复 `up`。
- **中继恢复重算**：直连邻居由非 `up` 回到 `up` 且 bye 保护窗已过时，`NodeTable.restore_relays_for(peer_id)` 遍历 `source.kind=relayed` 且 `source.via` 含该邻居的行；若 `statement` 存在且 `local_expiry` 未过，按 `statement.node_status` 恢复 `node_status`（`link_status/session_status` 对 relayed 仍 `unknown/none`）。**只救 TTL 内仍有效的声明**，已过 TTL 的仍 `unknown`；不动 `accepted_counter / conflict / last_seen_at / last_auth_ms / seen_map`，`merge_envelope` 的 `duplicate` 语义不变；保护窗内不重算。

## v1：`/hive/v0/ops`（只读：能力详情 + 事件清单/缩略图 + 原文件下载）

Assistant 在这个版本里是 **ops 客户端 + 管理页**：本机主端口仍**不**实现 `/hive/v0/ops`（`POST /hive/v0/ops` 返回 `404 not_found`），只在已信任直连设备上通过 mTLS 调用对端（手机 MU 2.8/10）的 `/hive/v0/ops`，并在管理页展示能力详情、事件清单/缩略图与事件原文件下载。协议字面量以 MU M1 报告与计划 v2 为准。

> 2026-12-20 补（MU 2.13 / 15）：`/hive/v0/ops` 新增两个媒体 op `mic.chunk`（16 kHz 单声道 s16le PCM 分块）与 `camera.snapshot`（JPEG），由助手 `attach/wireless.py` 的 `WirelessManager` 在无线接入时使用（同一 Wi‑Fi、mTLS；手机端按设备授权、默认关）。助手本机仍不实现 `/hive/v0/ops` 服务端。

### 授权与单向性

- 请求：`POST /hive/v0/ops`（mTLS 主端口，TLS 1.3 双向），裸 JSON `{"op":"events.list|events.thumb|events.file","args":{…}}`（对端也接受轻信封包同一 body）。
- 对端按信任记录的 `allowed_ops` 授权：默认空（全关）；**逐请求复读**——缩小立即生效，扩大对下一个请求生效。与设计 §8.2「会话期间能力定格」的取舍：本块只是只读清单/缩略图/原文件，撤销必须立即生效；代价是每次请求多读一次内存信任记录，不是重新握手。
- **单向授权**：手机在「蜂群网络 → 信任列表 → 授权」里给电脑打开开关，只表示「手机允许电脑看手机的事件/下载原文件」；电脑没有 ops 服务端，手机不能反向读电脑事件，也不存在「电脑给手机开权限」。
- 只读；只在局域网 mTLS 下可用；不使用旧 `/api/v1` 通道，不提供事件路径/文件名/URI。

### 三个 op

| op | 需要的 allowed_ops | args | 成功响应 |
|---|---|---|---|
| `events.list` | `events.list` | `limit` 整数 1–50（缺省 20；非 int/越界 → 400）；`before_ms` 可选整数（严格 `createdAtMs < before_ms`）；未知字段忽略；`args` 必须是对象 | 轻信封 `{proto,message_id,created_at,body:{ok:true,op:"events.list",result:{items:[…],count}}}` |
| `events.thumb` | `events.thumb` | `id` 非空字符串 | HTTP 200 + `Content-Type: image/jpeg` + 原始 JPEG 字节、无信封；未知 id/音频 → 404 `not_found`（message「无缩略图」） |
| `events.file` | `events.file` | `id` 非空字符串；`offset` 非 bool 整数 ≥0（缺省 0）；`length` 非 bool 整数 1..4194304（缺省 4194304）；未知字段忽略 | HTTP 200 + `Content-Type: video/mp4|audio/mp4` + 二进制分块、无信封；响应头 `X-File-Size / X-Offset / X-Length` |

`events.list` 的 `items` 按 `createdAtMs` 倒序、被 `limit` 截断，每项固定 12 键：`id, createdAtMs, kind, durationMs, sizeBytes, trigger, faceCount, faceName, speakerName, personCount, aiLabel, hasThumb`（可选字段可为 `null`；不含 `uri`/`fileName`/路径）。`kind` 规则写死：`videoWidth>0 && videoHeight>0 → "video"`，否则 `"audio"`（`photo` 预留给未来，当前不产生）；`hasThumb = (kind == "video")`。`events.thumb` 走手机 `HiveThumbs.renderThumb` + `cacheDir/thumbs`，不依赖 ShareServer 开着。

### events.file（原文件下载）

- 协议：`POST /hive/v0/ops` `{"op":"events.file","args":{"id":"<事件 id>","offset":0,"length":4194304}}`。
- 数值：单文件上限 **209715200 B（200 MiB）**；块上限 **4194304 B（4 MiB）**；缺省 `length=4194304`（4 MiB）。判定顺序：未知 op 400 → `args` 非对象 400（早于 403/429）→ 授权 403（「缺少授权：events.file」）→ 限速 429 → 参数 400 → 404「无对应事件文件」→ 400「文件超过 200 MB 上限」/「offset 超出文件大小」→ 读取失败 500「读取文件失败」→ 200。
- 成功响应：**HTTP 200 二进制无信封**，`Content-Type` 只可能是 `video/mp4`（kind=video，或 `fileName` 以 `.mp4` 结尾兜底）或 `audio/mp4`；响应头 `X-File-Size: <文件总字节>`、`X-Offset: <本次 offset>`、`X-Length: <本次返回字节数>`（1..4194304，尾块可短）。
- 读取来源：`storage.sizeOf(uri)` 为主（回退 `ContentResolver` 的 `OpenableColumns.SIZE`、`openAssetFileDescriptor.length`、`EventRecord.sizeBytes`）；只读 `content://`，`offset` 用循环 skip+read 丢弃定位，不整文件进内存；`size<=0` 或无记录/uri → 404。
- 错误码：400 `bad_request`、403 `forbidden`、404 `not_found`、429 `rate_limited`、500 `internal`（错误均为 JSON 信封）。
- 限速（每 peer、滑动 60 秒、按 op 独立）：`events.list` 30、`events.thumb` 300、`events.file` **120 次/60 秒**。容量：一次 200 MiB 下载 = 50 块（4 MiB/块）+ 1 次 check = 51 次 < 120；2 个 200 MiB 并行 = 102 < 120 仍可；3 个并行 = 150+ → 会 429。
- 审计：
  - 手机 `files/hive/audit.jsonl`：`event:"ops"`，`op:"events.file"`，成功 `count`=本次返回字节数；**每块一条**（200 MiB = 50 条）。手机「访问记录」只显示最近 20 条，一次下载会占满——这是已接受的取舍（不引入 download_id 聚合）。
  - 电脑 `hive_data\audit.log`（或 `data/hive/audit.log`）：`event:"ops_call"`，`op:"events.file"`；**check 每次 1 条（成功 count=1 / 失败 count=0）**；**整单下载 1 条**（成功 `count`=已写总字节；失败 `ok:false, error`=错误码或 `client_closed`，`count`=已写字节）。`ops.ops_file_chunk()` 本身不写审计。
- PC 流程（`/api/ops/file/check` → `/api/ops/file`）：
  1. 页面点「下载原文件」先 `GET /api/ops/file/check?peer=&id=`：恒 HTTP 200 JSON；成功 `{ok:true,size,content_type}`，失败 `{ok:false,error,detail}`（`forbidden` 指到『取原文件（events.file）』；`bad_request` 优先用 MU 中文原文，如「文件超过 200 MB 上限」）。
  2. 成功提示「已开始下载：event-<id>.<ext>（<size> 字节）」（`video/mp4→mp4`、`audio/mp4→m4a`），用隐藏 iframe 触发 `GET /api/ops/file?peer=&id=`（不用 `location.href`，避免错误 JSON 把管理页导航走）；提示放在独立元素 `#ops-dl-note`，不被 1.6 秒 refresh / 列表刷新清掉，只在下次点下载或刷新按钮时覆盖。
  3. `/api/ops/file` 先本地校验 `id` 白名单 `^[A-Za-z0-9_-]{1,64}$`（不合法 400）与 peer 已信任非本机（400）；取首块（4 MiB）失败按 `_ops_http_status` 返回 JSON（400/403/404/429/502）且不写下载头。首块成功才写响应头：`Content-Type`（只接受两种白名单）、`Content-Disposition: attachment; filename="event-<id>.<ext>"`、`Content-Length: <X-File-Size>`、`X-Content-Type-Options: nosniff`、`Cache-Control: no-store`、`Connection: close`；随后写首块并逐块循环（每块校验 `X-Offset/X-Length/X-File-Size/content-type`，0 进展/不符/块数超限/`OpsError` 立即中止）。
  4. 已写响应头后任何失败只 `close_connection=True` 断连、不再写 JSON；客户端断开（`BrokenPipeError`/`ConnectionResetError`）即停并记 `client_closed`。整单结束写 1 条 PC 审计。**不缓存、不落盘**；关闭手机端开关后下一次请求（或下一个块）立即 403。
  5. 每块都新建一条 mTLS 连接（一次 200 MiB 下载约 50 次握手）——已评估可接受；如未来优化为复用连接，仍须逐块复读授权。
- 错误码与管理状态映射：`forbidden→403`、`not_found→404`、`rate_limited→429`、`bad_request→400`、`internal/unreachable→502`。
- 安全边界与已知取舍：`id` 白名单、`Content-Type` 白名单、`Content-Disposition` 文件名由白名单 id 与固定扩展名拼成；管理面五个 ops GET 路由全部只回环（非 `127.0.0.1` → 403）；回环 GET 可能被本机恶意页面诱导触发下载（读不到内容，但会消耗流量/审计/手机限速）——属现有回环 GET 同类取舍。

### 错误码、限速、审计

- 错误一律 JSON 信封 `{proto,message_id,created_at,error:{code,message,retryable}}`，HTTP 状态与 code：400 `bad_request`、403 `forbidden`（缺 `allowed_ops` 时 message 写明缺哪个 op）、404 `not_found`、429 `rate_limited`、500 `internal`。
- 管理页把错误码翻成中文人话：`forbidden` →「对方还没给你开权限：让对方在『蜂群网络 → 信任列表 → 授权』里打开『看事件清单』/『看缩略图』/『取原文件（events.file）』」；`unreachable` →「对方不在线或没响应」；`rate_limited` →「请求太频繁，稍后再试」；`not_found` →「对方说没有这条数据」；`internal` →「对方处理出错」；`bad_request` →「请求参数不对」（file 路由优先用 MU 原文）。
- 限速（每 peer、滑动 60 秒窗口、三个 op **分开计数**）：`events.list` 30 次/60 秒、`events.thumb` 300 次/60 秒、`events.file` 120 次/60 秒；超限返回 429 `rate_limited`，429 本身不计入窗口。

### 能力详情（`/api/peer/caps` 的数据来源）

1. 管理服务校验 `peer` 已信任后，经 mTLS 先 `GET /hive/v0/whoami` 并核对 `node_id == peer`（防串线），再 `GET /hive/v0/caps`。
2. 用 `caps.compute_caps_digest` 重算取回体的 `caps_digest`，再与节点表里该 origin 的**已接受签名声明**（`caps_digest / caps_revision / caps_schema_version`）比对：
   - `verified:true`：摘要自洽且与声明一致；
   - `verified:false`：不一致，`checks.reasons` 逐条列出（摘要自洽失败 / digest / revision / schema）；
   - **节点还没有已接受声明时 `verified:null`**，界面显示「尚未收到签名声明，暂无法核对（摘要自洽 通过/不通过）」，**不算「不一致」**。
3. 页面同时显示：名字、短指纹、**它自己说的状态**（签名声明 `statement.node_status`）、**我这边看到的链路**（本机观测 `link_status / session_status`）、`caps_revision`、摘要核对、逐项服务（`可用`｜`不可用（原因）`）与 `limits`。`peer_caps_detail()` 取不到（离线/超时/身份不符）抛 `OpsError`，管理接口仍回 HTTP 200 `{ok:false,error,detail}` 供页面就地显示。

### 管理页路由（全部只回环）

五个 ops GET 路由都做 `client_address[0] != "127.0.0.1"` → `403 {"ok":false,"error":"forbidden","detail":"只允许本机访问"}`：

| 路由 | 行为 |
|---|---|
| `GET /api/ops/events?peer=<node_id>&limit=<n>` | `peer` 必须是已信任节点（否则 400 `bad_request`「不是已信任设备」）；`limit` 缺省 20，非 int / <1 / >50 → 400「limit 必须是 1–50 的整数」；成功 `200 {ok:true,items,count}`；`OpsError` → **HTTP 200** `{ok:false,error,detail}`（中文映射见上） |
| `GET /api/ops/thumb?peer=<node_id>&id=<event_id>` | 成功 `200 image/jpeg` + `Cache-Control: no-store`（每次请求都向对方实时取，不做 PC 端缓存；撤权后立即 403，浏览器里已显示的旧图刷新后消失）；失败按 `403/404/429/400/502` + JSON `{ok:false,error,detail}`；`id` 空 → 400 |
| `GET /api/peer/caps?peer=<node_id>` | 已信任校验后恒 HTTP 200：`{ok:true,caps,caps_digest,verified,checks,node}` 或 `{ok:false,error,detail}`（离线/超时 `detail:"对方不在线或没响应"`） |
| `GET /api/ops/file/check?peer=<node_id>&id=<event_id>` | 校验 peer 已信任非本机 + `id` 匹 `^[A-Za-z0-9_-]{1,64}$`（不合法 → 200 `{ok:false,error:"bad_request",detail:"事件编号不合法/不是已信任设备"}`，不调对端）；否则取 offset=0,length=1 分块；**恒 HTTP 200** `{ok:true,size,content_type}` 或 `{ok:false,error,detail}`；每次写 1 条 PC 审计（成功 count=1 / 失败 count=0） |
| `GET /api/ops/file?peer=<node_id>&id=<event_id>` | 同上校验（不合法 → 400 JSON）；首块失败按 `403/400/404/429/502` + JSON；首块成功 → 流式 200（见上「PC 流程」）；整单恰好 1 条 PC 审计 |

页面行为：节点表仅「已信任 + 直连（`source.kind=="direct"`）+ 非本机」行显示「能力详情」按钮（`data-node-id`，走现有 document click 委托）；「手机事件（v1）」区块**不参与每 1.6 秒周期重绘**，只在点「刷新」/切换设备时重建请求与 `<img>`；单图失败由 `onerror` 占位「无缩略图 / 无权限」；失败原因作为区块内常驻横幅保留到下次刷新；事件表格 7 列（时间、类型、时长、大小、AI 摘要、缩略图、原文件），每行「下载原文件」按钮（`data-dl-peer`/`data-dl-id`，document click 委托），下载提示使用独立元素 `#ops-dl-note` 与隐藏 iframe，不参与周期重绘、也不被 `loadOpsEvents` 清掉。

### 本批未做

断点续传 UI、进度条、批量打包下载、图片事件、逐次弹窗确认；名单可见不做；AI 读事件不做；蓝牙/跨网段/互联网穿透不做；`/key/rotate` 仍 404。

## 测试

```powershell
$py = "<PYTHON_EXE>"
Set-Location "<ASSISTANT_ROOT>"

& $py hive\selftest.py             # 末行 SELFTEST PASS=<n> FAIL=<m>
& $py hive\integration_test.py     # 末行 INTEGRATION PASS=<n> FAIL=<m>
& $py .dsh-dev\qa\r2\run_all_r2.py
& $py .dsh-dev\qa\r6\verify_round.py
& $py .dsh-dev\qa\r7\verify_todo.py
```

- `selftest.py`：JCS/附录 F 向量/篡改换域换公钥/证书与身份/counter/声明与节点表/seen 回滚/发现/配对限速与状态机/数据目录回退/TLS 配置；caps 合并四分支、四项校验、校验失败保留旧值+更高 revision 清冲突、中继掉线置 unknown（含 90/180 秒观测转态）、不回发来源、hops 边界、`--caps-revision` 等价服务入口、`stop_network` 发 bye 单测、中继恢复重算；**P3 events.file**：`request_raw_headers` 透传、`ops_file_chunk` 头/正文解析与错头/错误映射（不写审计）、`_pump_download` 多块拼装/中途 OpsError/0 长度/头不符/块数上限/客户端断开/首块非法、`/api/ops/file/check` 与 `/api/ops/file` 成功/失败/中途断连/校验/审计恰好 1 条、页面 7 列与下载按钮标记；共 116 项。临时文件只放 `.dsh-dev/hive-a/` 并清理。
- `integration_test.py`：起两个独立进程（B 以 `--caps-revision 2` 启动验证 A 自动 GET `/caps` 并更新对端 caps 视图），走通发现 → 配对（双方确认/重放/关窗）→ mTLS 互读 → table/sync 声明验签/异常拒收/未知节点/冲突/hops → 撤销（先通知、同连接二次请求失败、新握手失败、对称清理）→ 限速与窗口过期；新增 4 实例三节点两跳拓扑（B↔C、B↔A、C↔D）：A 的 C 行 relayed via B hops=1、D 行 hops=2、三字段分离、A 不信任/连不上 C，以及 B 发 bye 停服后 A 上经 B 的 relayed 行 ≤5 秒 `node_status=unknown`；随后同数据目录/同端口重启 B，验证第一条已认证流量起 ≤5 秒 A 上 C 行按原声明回 `ready` 且 C 的 `accepted_counter` / `statement.counter` 不变；结束后停进程并清理临时目录，日志留在 `.dsh-dev/hive-a/`；并用标准库 `http.client` 各 5 次验证 `/key/rotate`、`/ops`、`/bye`、`/revoke` 与配对端口 404/`pair/begin` 200 的 `Connection: close` 响应体完整，以及请求头/体隔 50ms 发送仍收到完整响应。

## 安全边界与已知取舍

- 正常端口与配对端口都强制 TLS 1.3；不降级到 TLS 1.2/明文。TLS 1.3 无客户端证书时握手可能不立即报错，但服务端取不到证书会直接断开（不会进入任何 `/hive/v0` 业务处理）。
- 主端口信任表变化（配对、撤销、收到 revoke）会重建 `SSLContext`；撤销后新连接握手失败；已建立连接在下一次请求会被再次核对信任并强制关闭。
- 广播/发现只是线索，不构成身份或信任；不得携带私钥、配对码、token（`make_announce` 只挑选白名单字段）。
- 配对码只存在内存，不写审计/日志/广播；管理页在回环接口显示配对码用于人工输入。
- 私钥文件只被 TLS/签名模块读取，不出现在 `identity.json`、`/api/state`、`/hive/v0/*` 响应、`audit.log`、stdout 或广播中。`hive` 不提供静态文件服务。
- 支持 0–2 跳声明转发（三实例两跳已由 `integration_test.py` 实测）：收到 `hops=2` 不再转发、`hops>2` 直接丢弃、不向来源回发；中继邻居掉线时经它看的 relayed 行置 `unknown`。管理页已含能力详情、手机事件（v1）与原文件下载；Assistant 仍不提供 `/ops` 服务端。
- 同一密钥重签证书时 SPKI 指纹不变；`identity.json`/信任记录按指纹识别。由于 Python 标准库 `SSLContext` 用证书字节作信任锚，服务端接收对端重签后的客户端证书需要信任记录持有对应证书 PEM；本批运行时不会主动替换已有证书文件（重启复用同一证书），客户端侧已支持对同 SPKI 重签服务端证书的回退校验。
- QA 第 1 轮两条已知已于 2026-12-18 收尾小批两端一起修掉：① MU 从 `nodes.json` 恢复节点表行时，若原文件有非归一字段（`link_status != unknown` / `session_status != none` / `link_down` / 链路计时非 0），构造期会把归一后的行写回 `nodes.json`（干净文件不重写、读路径不写盘）；② 有中继邻居恢复（非 up→up，且不在 5 秒 bye 保护窗内）时，两端都会对经它看、`statement` 仍在 `local_expiry` 内的 relayed 行按签名声明的 `node_status` 重算恢复（`accepted_counter` 与 `statement.counter` 不变，不动 `seen`/`duplicate`；声明已过 TTL 的仍为 unknown）。
- QA 回归提示：`r2` 不要与 MU 的 `assembleDebug` 并发执行（CPU 争抢会让 F2 就绪超时）；单独重跑已 7/7 通过。
- 只读回归脚本 `r2/r6/r7` 会改写 `.dsh-dev` 下自己的证据日志，属预期。

## 回滚

- 本批改动只有 `hive/**`（`_vendor` 除外）、`docs/开发日志20261021.md`、`docs/README.md` 和 `.dsh-dev/` 过程产物。
- 回滚文档：把 `.dsh-dev/backup-20261217-hive-a/docs/` 里的两份文件覆盖回 `docs/`。
- 本批（P3 events.file）改前备份在 `.dsh-dev/backup-20261219-file/`（hive/ops.py、hive/client.py、hive/admin.py、hive/selftest.py、hive/README.md、docs/开发日志20261021.md、docs/README.md，保持相对路径）；回滚覆盖这些文件即可。
- 移除功能：停止 hive 进程后删除 `hive/`；数据目录按需删除 `data/hive/` 或回退生成的 `hive_data/`。旧 `phone`/Controller/ASR/CV/TTS/launcher/config/data/start_all.py/stop_all.py 未改。