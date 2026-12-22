# HiveLink v0.3 最终设计草案（蜂群节点协议）

> 日期：2026-12-16
> 版本：**v0.3 最终设计草案**（取代 v0.2；v0.2 原文另存同目录 `设计-蜂群节点协议HiveLink-v0讨论稿-20261216.md`）
> 范围：Assistant（电脑端助手，Python）＋ 目-MU（安卓手机端，Kotlin，开源仓库 m0hv1217/MU）
> 状态：**设计定稿草案，未开工**；本稿按《HiveLink v0.3 最后一轮草案修订指导意见》修订，变更见 §15
> 说明：本文不含真实内网地址、设备序列号、配对码、token；测试向量里的密钥、node_id 均为测试数据

## 1 项目目标与范围

### 1.1 目标

把闲置安卓手机和电脑连成同一个局域网「蜂群」：每个节点有永久不变的逻辑身份，能自己声明「我会什么、能力是否可用及原因」，能互相发现、配对、建立 TLS 1.3 双向认证连接、交换能力表与签名状态声明；即使只有 A—B、B—C 双边连接，A 也能经 B 看到 C 的存在与状态（但**不自动信任**）；用户可在任一节点撤销信任并立即生效。

一句话原则：**身份可以传播，信任不能自动传播；知道 ≠ 信任 ≠ 授权。**

### 1.2 协议范围

v0 交付：身份、发现、配对、TLS 1.3 双向连接、能力表交换、签名节点声明、节点表与 2 跳 gossip、网络状态界面、撤销信任。跨设备服务调用（`/ops`、L0–L3 授权执行、审批、异步任务）属于 **v1**，不在 v0 交付范围（§13）。

### 1.3 不属于协议范围的伴随功能（独立开发）

| 功能 | 要点（详见 v0.2 §3） | 与协议的关系 |
|---|---|---|
| 手机常驻电量守护 | 插电全速；未插电 ≥25% 降档（熄屏、变化才分析）；<20% 自动暂停共享，≥25% 或插电恢复（5% 回差）；电池 ≥43℃ 暂停分析 5 分钟（可关）；设置三档「自动 / 只在充电时共享 / 始终共享」 | 它产生的 `battery{level, charging, pause_reason}` 正是 `node_status` 的动态字段（§5.2） |
| 陌生人主动播报 | 默认整项关；判定 `faceCount>0` 且未认出名字；电脑 TTS 说，措辞读 prompts 外置模板；同一陌生人 60s 一次；23:00–07:00 静音；「陌生声音」默认关 | 只用现有 `/api/v1/ai` 与 TTS，不依赖蜂群 |
| 手机麦克风两用 | 替换电脑 mic（断流 3s 切回、10s 试连）或独立声道（带来源标签）；Android 前台服务 microphone 类型；16k 单声道 | 单独设计，不进 v0 协议 |

## 2 设计原则

1. **节点自治**：每个节点脱离网络仍能独立工作；网络是能力增强，不是运行前提；网络调用超时/失败/断开不得阻塞本地主要流程。
2. **去中心化**：不存在天然拥有全网管理权的根节点；Assistant 只是一个参与节点。
3. **身份、信任、授权分离**：知道存在 ≠ 信任；信任 ≠ 允许所有操作。
4. **信任双边独立**：双方分别决定；任何一方不能替另一方作决定。
5. **能力主动声明**：未声明的服务不得调用；不可用必须给状态和原因。声明 ≠ 执行许可（执行时仍查本机状态、权限、参数）。
6. **最小权限、立即撤销**：授权有方向、可审计、可撤销。
7. **兼容现有 MU**：新协议 `/hive/v0/*`、`hive-announce`；旧 `/api/v1/*`、`mu-announce` 过渡期继续工作。
8. **安全不自行造轮子**：TLS 1.3 双向认证（自签证书 + SPKI 指纹固定）；不自行拼接密码学握手；不把局域网当安全区；不降级到明文。
9. **实读不写死**：电量、温度、能力、在线状态都现读；界面不摆拍脑袋常量。
10. **文本中立**：协议文档不写内网地址、真实 id、token。

## 3 现有 MU / Assistant 基础

### 3.1 Assistant（电脑端，Python 3.10.5，全离线可用）

- 端口：启动器 8090、Controller/WebUI 8095、QQ 桥接 8097、手机网关（面板 127.0.0.1:8099，推送 0.0.0.0:8930）、CV 8100、ASR 8201、llama.cpp 8080。
- 手机网关（`phone/`）：收到 `mu-status` 后自动对齐 IP/端口/配对码并 `/api/v1/pair`；token 落 `data/phone/phone_link.json`；`/ai` 结论入 `data/phone/events.jsonl`（按 (seq,time) 去重）；画面可接 VisionCapture；白名单从 `profiles.db` 导出。
- 环境实测：`ssl.OPENSSL_VERSION = OpenSSL 1.1.1n`，`HAS_TLSv1_3 = True`；**未装 `cryptography`**（签名/证书需装，~5MB）。

### 3.2 目-MU（安卓，v2.2 / versionCode 4，minSdk 29）

- 旧 HTTP API：8899–8909 起试；UDP 8931 每 4 秒 `mu-announce`（id/name/port/ai 能力摘要/ts），15 秒听不到算离线。
- 身份：`NodeIdentityStore`（DataStore `node_identity`）16 位随机 node id，不读 IMEI/MAC/序列号，卸载重装才换；名字默认机型名，可改。
- 旧接口：`/api/v1/hello`、`/api/v1/pair`、`/api/v1/ai`、`/ai/recent?since=`、`/live.jpg|mjpg|wav|pcm`、`/file`、`/thumb`、`/whitelist/clear`。每段录完才出结论（10–15 秒）。
- 共享常驻：进程级 ShareServer + 前台 KeepAliveService；token 持久 `files/share_paired.json`；白名单热加载；`/status` 每 30 秒 POST push_url（mu-status），停止时 share:false。
- 白名单：`files/face_whitelist.json`（512 维 L2）、`files/voice_whitelist.json`（192 维 L2）；阈值约人脸 0.5、声纹 0.65。

### 3.3 新增端口约定（v0.3）

| 节点 | 旧 HTTP API（保持不动） | 新 hive HTTPS 主端口 | 配对端口 | 发现 |
|---|---|---|---|---|
| 目-MU | 8899–8909 | **8950–8959 起试**（新监听） | 仅在配对窗口开的临时端口（显示在屏幕 + 广播里） | UDP 8931 |
| Assistant | 8099/8930（phone 网关） | **8940**（可配置） | 同上 | UDP 8931 |

（两个 Assistant 测试实例 / 多实例时，端口与 UDP 发现端口可配置，见 §11.4。）

### 3.4 已有 vs 缺口

| 项 | 现有 | 缺口 |
|---|---|---|
| 永久节点 id | 有（16 位随机 / assistant-pc） | 新协议 UUIDv4 身份 + 旧→新映射 |
| 能力表 | `/hello` 与广播里有摘要 | 统一 schema；schema_version/revision；state+reason；动态值分离 |
| 发现 | UDP 8931 + 15 秒 | `hive-announce`；手动/二维码兜底；多网卡 |
| 配对 | 6 位码换 token（单向） | 双向独立确认、TLS、SPKI 固定、原子信任记录、撤销 |
| 状态 | 30 秒 `/status` | 节点/连接/会话三态；TTL 用本机时钟；suspect→down |
| 整网视图 | 无 | 签名声明 + 节点表 + 2 跳 gossip + 网络页 |

## 4 身份与节点 ID

### 4.1 node_id 与迁移

- **`node_id`**：标准 UUIDv4 字符串（小写 `xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx`，36 字符）。首次初始化生成一次，之后不变。
- 逻辑身份，与硬件无关；**不读 IMEI/MAC/序列号**。
- `boot_id`：每次启动随机 32 位十六进制（128 bit）；用于分辨「重启」与「断网」。
- `name`：可改（≤32 字符），与 node_id 无关；界面显示 `名字#node_id后4位`。
- 新身份创建时同时保存本地迁移映射：`legacy_id → hive_node_id`；**旧协议继续用旧 id**：
  - MU：旧 16 位 id 仅继续用于 `/api/v1/*` 与 `mu-announce`；不覆盖、不改名。
  - Assistant：旧 `assistant-pc` 仅继续用于 phone 网关；新协议用新 UUIDv4。
  - 不允许两个节点因默认名字相同而被当成同一节点（比较只用 node_id）。
- **身份重置**：界面显式「重置本机身份」→ 生成新 `hive_node_id` + 新密钥（`key_version=1`），旧信任全部失效。私钥丢失同样按新身份处理。
- 密钥轮换（v0 只预留）：`key_version` 递增，`node_id` 不变（§8.4）。

### 4.2 身份密钥与证书

- 算法：**EC P-256（secp256r1）**，签名 `SHA256withECDSA`，签名编码 ASN.1 DER（JCA 默认输出；Python `cryptography` 同为 DER）。
- 私钥：**永不出本机**、不进日志/广播/网络。Android 优先 Android Keystore（硬件保护，`key_storage` 记录 `keystore_hardware` / `keystore_software` / `software_file`）；Python 存本地文件（权限 600）。
- 自签证书（X.509 v3，每节点自签）：Subject CN = `node_id`；BasicConstraints CA=FALSE；KeyUsage digitalSignature；ExtKeyUsage serverAuth, clientAuth；有效期 20 年。
  - **同一密钥重新签发证书不改变身份、不需要重新配对**（信任绑定的是公钥指纹，不是证书字节）。
- **公钥指纹（唯一口径）**：`key_fingerprint = "sha256:" + hex(SHA-256(DER 编码的 SubjectPublicKeyInfo))`，64 位小写十六进制。**不使用证书整体指纹**。界面显示前 16 位十六进制（4 位一组，如 `FAA4-70E0-1A46-B2D8`）。
- `key_version`：整数，从 1 起；`created_at`：毫秒时间戳。

### 4.3 信任记录（每台设备各存一份、各决定各的）

```
peer_node_id        UUIDv4
peer_identity_public_key   SPKI DER（base64）
key_fingerprint     sha256:…
trust_status        trusted | revoked
paired_at           毫秒时间戳
key_version         配对时对方的 key_version
allowed_ops         []（v0 恒为空，v1 用）
revoked_at          null | 毫秒时间戳
note                用户备注
```

原子写盘（临时文件 + fsync + 重命名）；不允许只写一半。

身份对象 JSON 示例见 **附录 A**。

## 5 能力表与节点状态

### 5.1 能力表（capabilities，慢变）

- 顶层：`caps_schema_version`（结构规范版本，当前 **1**）、`caps_revision`（内容递增版本，≥1）、`services`（服务名 → 能力描述）、`limits`（限制）。
- 每个服务：`state ∈ available | degraded | unavailable`，`degraded/unavailable` 必须带 `reason`。其余是稳定参数（分辨率、模型名、维度、上限）。
- **能力表只放相对稳定的东西**。以下动态值**不得**放进能力表，放 `node_status`：当前电量、当前温度、当前可用存储、忙闲、暂停原因。
- 服务名固定词表（同 v0.2）：`vision.camera`、`vision.person.count`、`vision.face.detect`、`vision.face.recognize`、`vision.activity`、`audio.mic`、`audio.speaker.verify`、`audio.play.tts`、`text.asr`、`text.llm`、`storage.blob`、`ui.display`、`sys.battery`。
- `caps_digest = "sha256:" + hex(SHA-256(JCS(能力表 JSON)))`；能力表内容可从对端 `GET /hive/v0/caps` 取回后重算比对。
- `caps_revision` 合并规则（节点表 / 声明里都会带）：

| 收到 | 处理 |
|---|---|
| revision 更大 | 接受（并回对端 `GET /caps` 取全文、用 digest 校验） |
| revision 更小 | 丢弃 |
| revision 相同且内容一致 | 忽略重复 |
| revision 相同但内容不同 | 标 conflict、记录并告警 |

- **能力声明 ≠ 执行许可**：即使声明了某服务，执行时仍必须重查本机状态、权限、参数（v1 落地）。

### 5.2 节点状态（node_status，快变，动态值）

`node_status` 枚举：`ready | degraded | restarting | maintenance`。

`/hive/v0/whoami` 或状态接口里返回的 `status` 对象字段：

```json
{
  "node_status": "ready",
  "since": 1797399900000,
  "battery": {"level": 87, "charging": true, "pause_reason": null},
  "temperature_c": 36.5,
  "storage_free_bytes": 51234567890,
  "busy": false,
  "pause_reason": null
}
```

语义：`ready` 可用；`degraded` 部分能力降级（看能力表）；`restarting` 刚启动/恢复中；`maintenance` 本机主动暂停（如电量守护、用户停共享）。

## 6 节点发现

- 局域网 IPv4 UDP 8931，每 4 秒广播，**非可信信息、仅作线索**；广播内容不含私钥、token、配对码、任何人脸/声纹数据。

```json
{"t":"hive-announce","v":0,"proto":"hive/0.1","node_id":"…","boot_id":"…","name":"客厅的手机","port":8950,"pairing":false,"caps_schema_version":1,"caps_revision":3,"caps_digest":"sha256:…","ts":1797400000000}
```

- 配对窗口打开时：`"pairing":true,"pair_port":<临时端口>`。
- 监听：`0.0.0.0:8931`；**多网卡**：向所有 IPv4 接口的广播地址 + 255.255.255.255 发送；记录每个线索的来源地址与网卡；不假设单网卡（实现细节 §11.3）。
- 听到自己（node_id 相同）忽略；15 秒没再听到 → 候选消失（不等于节点离线，离线另按 §9.3 的链路/TTL 规则）。
- 广播内容可被伪造：**身份只在 TLS + SPKI 固定时验证**；广播里的 node_id/名字/端口只用于「去哪儿连」。
- 兜底：手动输入地址；或扫二维码（内容 `hive://<ip>:<main_port>/<spki指纹前16位>`）；配对二维码为 `hive-pair://<ip>:<pair_port>/<node_id>`。
- v0 不做：mDNS、BLE、跨网段自动发现、互联网穿透。

## 7 配对与 TLS 连接

### 7.1 两个连接阶段（重要）

| 阶段 | 监听端口 | TLS | 客户端证书 | 允许的接口 |
|---|---|---|---|---|
| **配对引导** | 配对窗口打开的临时端口；窗口 120 秒后关闭并停止监听 | TLS 1.3，**单向**（服务端出示证书；客户端不提交证书） | 不需要 | 仅 `/hive/v0/pair/begin`、`/hive/v0/pair/accept`、`/hive/v0/pair/cancel` |
| **正常通信** | 固定主端口（MU 8950–8959 / Assistant 8940） | TLS 1.3，**双向 mTLS** | 必须（证书 SPKI 必须匹配本地信任记录） | 除 `/pair*` 外的全部接口；未配对/未信任 → 拒绝（403 或直接断） |

- 两阶段的具体差异与配置要求见 **附录 E**。
- 配对阶段服务端身份由客户端 TLS 验证 + 用户在双方屏幕对指纹/校验码确认；客户端身份由其身份私钥对配对上下文的签名证明（§7.2）。
- 任何情况下不降到 TLS 1.2 或明文。

### 7.2 配对流程

参与者：A 发起（输入码、确认），B 被配（屏幕显示码、确认）。方向无关（谁想配对方，谁就发起）。

1. B 在界面上点「允许新设备配对」→ 打开配对窗口：显示 6 位一次性配对码（**120 秒**有效）、配对二维码、B 的名字与 SPKI 指纹显示；打开临时配对端口。
2. A 在界面点「添加设备」：输入 B 的地址（或从发现列表点 B / 扫二维码）+ 输入 B 屏幕上的 6 位码 → A 连 B 的配对端口（TLS 1.3，单向）。
3. A → B：`POST /hive/v0/pair/begin`，body 含 `code`、`proto`、A 的 `node_id/name/identity_public_key`、`nonce_a`（32 位十六进制）。
4. B 校验：窗口未过期、码正确、未超限速；失败计数（同 §7.2 限速）；生成 `pair_id`（UUIDv4）、`nonce_b`；B 返回 `{pair_id, a: A 身份回显, b: B 身份, nonce_b, expires_at}`。B 的界面弹出「A 想配对：A 名字 / A 指纹 / 校验码」并等待确认。
5. 双方各自计算**校验码（SAS）**：
   - 上下文 `ctx = {proto, pair_id, a_node_id, b_node_id, a_key_fingerprint, b_key_fingerprint, nonce_a, nonce_b}`（JCS 规范化，UTF-8）。
   - `SAS = 前 8 位十六进制的 SHA-256(JCS(ctx))`，大写、4+4 分组（如 `49A0-1CB0`）；示例见附录 F。
6. A 界面显示「B 的名字 / B 的指纹 / SAS」→ A 用户点「确认」；B 界面显示「A 的名字 / A 的指纹 / SAS」→ B 用户点「确认」。**双方必须各自点确认。**
7. A → B：`POST /hive/v0/pair/accept` body 含 `pair_id`、`sig_a`（A 身份密钥对 `hivelink-pair-confirm-v0\n + JCS(ctx)` 的签名，DER base64）、`confirmed:true`。
8. B 验 `sig_a`、确认自己的用户已点确认 → B **先原子写本地信任记录**（含 A 的指纹等）→ B 返回 `{accepted:true, sig_b}`（B 对同一 ctx 的签名）。
9. A 验 `sig_b` → A 原子写本地信任记录 → 双方界面显示「配对成功」。B 关闭配对窗口（或保留到过期）。之后双方走正常 mTLS 连接（§7.3）。
10. 任一方取消/拒绝/超时 → 双方丢弃本次会话，**不写信任记录**；过期/已用的 pair_id 立即失效。

**配对安全要求**：
- 码 120 秒过期；连续错 5 次锁 60 秒；**按来源 IP 与全局**限速（如每分钟最多 10 次尝试，超限返回 429）——防换连接持续试码。
- `pair_id` 一次性、绑定 nonce；重放旧 `begin/accept` 无效；旧 SAS 不可复用。
- 只有双方都确认、且双方签名都验过，才各写各的信任记录（原子写盘）。
- **配对成功 = 双方各自本地确认的结果**，不是某一方宣布成功就算成功。

### 7.3 正常通信：TLS 1.3 双向认证 + SPKI 固定

- 版本：仅 TLS 1.3（最低=最高=TLSv1.3），无降级。
- 客户端校验服务端：证书链不做 CA 校验（自签），改为**SPKI 指纹 == 本地信任记录里的 `key_fingerprint`**；不校 hostname。
- 服务端校验客户端：必须提交证书；**客户端证书的 SPKI 指纹 == 本地信任记录**；不在信任记录 → 直接拒绝（TLS 握手失败或 403）。
- 握手后应用层再复核：`GET /hive/v0/whoami` 返回的 `node_id` 与 TLS 对端证书指纹对应的信任记录一致；不一致 → 断开并告警 `identity_mismatch`。
- 证书/私钥泄露预案：用户撤销信任即可（本地立即生效）。

### 7.4 会话、心跳、告别、重连

- 一次 TLS 连接 = 一个会话（TLS 1.3 临时密钥，与身份密钥隔离）；应用层为审计记 `session_id`（服务端生成 UUID）、`created_at`、`status`、`permissions`（v0 为空）。
- 心跳：每 30 秒调一次 `GET /hive/v0/ping`（或任何已认证请求算心跳）。
- 空闲 **10 分钟**无任何请求 → 关连接；连接最长 **4 小时** → 强制重新握手（重连即可）。
- 告别：关闭前 `POST /hive/v0/bye`；对端把该 `link_status` 置 `down` 并同步节点表；随后 TLS `close_notify`。
- 断线重连退避：1→2→4→8→16→30 秒封顶。
- 撤销信任时本机立即断开所有与该节点的会话（§8.3）。

### 7.5 TLS 阶段配置（实现必须按此做并测）

- **Python 服务端（正常端口）**：`SSLContext(PROTOCOL_TLS_SERVER)`；`minimum_version = maximum_version = TLSVersion.TLSv1_3`；`verify_mode = ssl.CERT_REQUIRED`；`load_verify_locations(cadata=…)` 加载**全部已信任对端证书**；信任表变化时重建 context；握手后 `getpeercert(binary_form=True)` 取 DER → 算 SPKI 指纹 → 与信任记录比对（双保险）。
- **Python 客户端**：`SSLContext(PROTOCOL_TLS_CLIENT)`；仅 TLS 1.3；`check_hostname=False`；`load_verify_locations(cadata=对端证书 PEM)`；握手后比对 SPKI 指纹。
- **Python 配对服务端**：仅 TLS 1.3；`verify_mode = CERT_NONE`（不要求客户端证书）；只挂 `/pair/*` 路由；窗口结束关 listener。
- **Android 服务端**：`SSLContext.getInstance("TLSv1.3")`；`KeyManager` 取 AndroidKeyStore 证书/私钥；`X509TrustManager.checkClientTrusted` 校验客户端证书 SPKI 指纹在信任表；否则抛异常。
- **Android 客户端**：`X509TrustManager.checkServerTrusted` 校验服务端证书 SPKI 指纹在信任记录；比对失败抛异常；不校 hostname。
- **Android 配对服务端**：仅 TLS 1.3；不要求客户端证书；只挂 `/pair/*`；窗口结束关闭。
- 以上每一条都要有可执行的测试（§12）。

## 8 权限、信任与撤销

### 8.1 四件不同的事

- **身份** = 密码学（node_id + 公钥 + SPKI 指纹）。
- **信任** = 本机本地决策（配对时双方各自确认；别人推荐不算；不自动传播）。
- **授权** = 具体操作许可（节点 × 服务 × 操作，有方向、可撤销；v1 执行）。
- **会话密钥** = 每次连接临时协商，与身份密钥隔离（TLS 1.3 天然满足）。

### 8.2 授权（v0 只留字段）

- 授权**有方向**：本机只记「我允许对方做什么」（信任记录的 `allowed_ops`，空 = 只读）；「对方允许我做什么」在对方那里。**单向授权不自动升级为双向授权。**
- 会话权限只能是本地授权集合的**子集**，建立时定格，不因连接仍在而扩大（v1 校验）。
- v0 不实现任何 `allowed_ops` 非空的执行路径；`/ops` 在 v0 直接 404。

### 8.3 撤销信任

- 本地立即生效：把信任记录 `trust_status` 置 `revoked`（或直接删除 + 写撤销审计）→ **立即断开并作废所有与它的会话** → 之后它的证书在正常端口不再被接受（只能走配对入口）。
- **不等对端确认**；通知对端（`POST /hive/v0/revoke`）是尽力而为，失败不影响本地撤销。
- 对端收到 `revoke` 通知：删除对本机的信任记录（对称清理），不恢复任何权限。
- 保留撤销审计（时间、对方 node_id、原因），不存音视频。
- 别的节点还信任它，**不恢复**本机信任。

### 8.4 密钥轮换边界

- 撤销 ≠ 轮换 ≠ 重置。
- 正常轮换（v0.1）：新密钥由旧密钥签名（`{node_id, old_key_version, new_pubkey, issued_at, sig_old}`），对端验链后更新信任记录；`node_id` 不变。
- 私钥泄漏：**不能**相信旧私钥签的轮换声明 → 重新配对或人工恢复。
- 身份重置：生成新 node_id（新节点）。
- v0：只预留 `key_version` 字段并写入签名声明；`/key/rotate` 不在 v0 交付。

## 9 签名声明与 Gossip

### 9.1 节点声明（statement）

每个节点只对自己的事实签名。**参与签名的字段（11 个）**：

| 字段 | 说明 |
|---|---|
| `origin_node_id` | 发布者（= 签名者） |
| `boot_id` | 启动周期 |
| `counter` | 持久递增序号（§9.2） |
| `name` | 显示名 |
| `node_status` | ready/degraded/restarting/maintenance |
| `key_version` | 身份密钥版本 |
| `caps_schema_version` | 能力表结构版本 |
| `caps_revision` | 能力表内容版本 |
| `caps_digest` | 能力表摘要 sha256:… |
| `issued_at` | 签发时间（毫秒） |
| `expires_at` | 失效时间（毫秒；默认 = issued_at + 300000） |

**随声明一起发送、不参与签名的字段（3 个）**：

| 字段 | 说明 |
|---|---|
| `identity_public_key` | SPKI DER（base64），供未知节点验签；验签方要校验 `key_fingerprint == "sha256:"+hex(SHA-256(SPKI))` 自洽 |
| `signature_alg` | `"ecdsa-p256-sha256"`（固定；只允许这个值，其它值拒收） |
| `signature` | 对上面 11 个字段的签名（DER base64） |

- **签名输入** = ASCII 字符串 `hivelink-node-statement-v0` + 换行符 `\n` + **JCS 规范化的「11 个签名字段」JSON 对象（不含 `identity_public_key`、`signature_alg`、`signature`）的 UTF-8 字节**。域标识防跨协议混用。（附录 F 的向量就是按这 11 个字段算的。）
- 规范化：**RFC 8785（JCS）**；本协议签名载荷只允许 字符串/布尔/null/整数（|n| ≤ 2^53−1），禁止浮点、NaN、Infinity、重复键；UTF-8；键按 UTF-16 码元排序；无多余空白；字符串最小转义。Kotlin 与 Python 必须对同一输入产出逐字节相同的规范化结果（测试向量见附录 F）。
- 签名：`SHA256withECDSA`（P-256），输出 ASN.1 DER，base64 编码放 `signature`。ECDSA 签名每次随机，同一输入不同签名都有效——向量用于**验证**，跨端互验用真实密钥。
- 验签必须用**与身份绑定的公钥**：已信任节点用本地信任记录里的公钥；未信任节点用声明自带的 `identity_public_key` 并验 `key_fingerprint` 自洽，但只标 `identity_verified=false`（§9.5）。验签失败 → 丢弃。

### 9.2 counter 规则

- 每个节点本地持久递增的 64 位整数，**重启不归零**。
- 并发产生声明时**串行分配**（加锁）；**先持久化新 counter，再签名**；允许跳号，**不允许重复使用**。
- 合并：`(origin_node_id, counter)` 更大者胜；相同且内容一致 → 重复忽略；相同但内容不同 → **conflict**（告警不选边）；更小 → 丢弃。
- **回滚保护**：节点表同步的响应里带 `seen: {node_id: 我已接受的最大 counter}`（即对端对「你」的 counter 记忆）。本节点若发现 `seen[自己] > 自己当前 counter` → 判定 counter 存储回滚 → 停止签名、进入 `maintenance`、提示用户重置身份/恢复（不允许悄悄复用旧 counter）。

### 9.3 时间与本机 TTL（不依赖远端时钟）

- 声明字段：`issued_at`、`expires_at`（远端时钟）；本机记录 `received_at`、`last_seen_at`、`local_ttl`。
- 本机新鲜度判定：`local_expiry = received_at + min(expires_at − issued_at, 300000)`（毫秒）；过期后一律显示 `unknown`，不能拿过期声明当在线证据。
- 链路观测（本机时钟）：30 秒心跳；**90 秒无已认证流量 → link_status = suspect**；**180 秒 → down**；收到 `bye` → down；收到任何已认证请求 → 回 up。
- 节点行显示两列：**它自己说**（node_status，签名声明）+ **我这边**（link_status / 来源 / 最后看到时间）。
- 状态转换表见 **附录 H**。

### 9.4 节点表（本地视图，不传播）

```
node_id, name, addrs[ip:port…]
trust: trusted|revoked|unknown
signature_valid: true|false|null（null=没验证过）
identity_verified: true|false   （与本地信任记录的公钥一致才 true）
node_status: ready|degraded|restarting|maintenance|unknown
link_status: up|suspect|down|unknown
session_status: active|idle|closed|none
source: {kind:direct,hops:0} | {kind:relayed, via:[node_id…], hops:1|2}
statement: <原样保存的签名声明>
observed_at, local_expiry
```

- 自己那一行永远以自己为准。
- 合并规则遵守 §9.1/§9.2/§9.3。
- **信任不传播**：节点表里出现 C（即使签名有效）不代表我信任 C；未配对的 C 显示「未配对（可见不可用）」，不能调用它的服务。

### 9.5 未知节点的验签与信任分离（三个字段分开）

| 字段 | 含义 | 谁决定 |
|---|---|---|
| `signature_valid` | 声明能否被其自带公钥验证通过 | 密码学 |
| `identity_verified` | 该公钥是否与本地信任记录一致 | 本机信任记录 |
| `trust_status` | 本机是否信任（trusted / revoked / unknown） | 本机用户 |

- 已信任节点：三字段都可为 true/trusted，且用信任记录公钥验签。
- 未知节点（经转告见到）：只能做到 `signature_valid=true`；`identity_verified=false`、`trust_status=unknown`；**不得**因此获得任何调用权限，**不得**自动写入信任记录，转告节点也不能替它背书。
- 转发节点提供的地址只是线索，不自动建立信任。

### 9.6 Gossip 转发规则

- 原始声明由 origin 签名；转发节点**不得修改原声明、不得替它签名**；只能附加观测元数据（`observed_at`、`observed_by`、`hops`），原声明与转发元数据分开存。
- 信封格式：`{statement: <原样声明>, relayed_by: <node_id>, hops: n (1..2), observed_at: ms, source_node_id: <谁告诉我的>}`。
- **`hops` 最大 2**（收到 hops=2 不再转）；不回发给来源；用 `(origin_node_id, counter)` 去重；声明过期即失效；黑名单/信任记录不传播。
- 每 30 秒或状态变化时，向每个已信任直连邻居 `POST /hive/v0/table/sync` 只发「比对方上次看到更新」的行（`since: {node_id: counter}`）；响应带对端 `seen`（§9.2 回滚保护）。
- 中继掉线：经它看的远端行立刻 `unknown`。
- v0 不做 CRDT / 向量时钟 / 全局共识。

### 9.7 节点、连接、会话状态（语义）

- **节点状态 `node_status`**（自述）：`ready` / `degraded` / `restarting` / `maintenance`。
- **连接状态 `link_status`**（本机观测）：`up` / `suspect` / `down` / `unknown`。
- **会话状态 `session_status`**（本机）：`active` / `idle` / `closed` / `none`。
- 链路断 ≠ 节点离线；关一个会话不能把整节点标离线；`bye` 只关当前连接。

## 10 API 与消息格式

### 10.1 通用约定

- 全部走 HTTPS（TLS 1.3）；JSON UTF-8；路径前缀 `/hive/v0/`。
- 请求/响应统一包一层轻信封（POST/PUT 的 body、以及所有响应）：

```json
{"proto":"hive/0.1","message_id":"<UUIDv4>","created_at":1797400000000,"body":{…}}
```

- 错误：`{"proto":"hive/0.1","message_id":"…","created_at":…,"error":{"code":"forbidden","message":"…","retryable":false}}`
- 错误码：`bad_request(400)`、`unauthorized(401)`、`forbidden(403)`、`not_found(404)`、`conflict(409)`、`expired(410)`、`rate_limited(429)`、`internal(500)`、`unavailable(503)`。
- **身份取自 TLS 对端证书（SPKI 指纹 → 信任记录），不从 body 取 `sender_node_id`**（信封里也不放）。
- 超时：普通请求 5 秒；`table/sync` 10 秒；`pair/*` 10 秒。请求用 `message_id` 幂等（同 id 重发返回同一结果——v0 至少做到不重复副作用）。
- 预留（v1）：`request_id`、`deadline`、`/ops` 及其响应格式。

### 10.2 接口清单（v0）

**正常端口（mTLS，须已信任）**

| 方法 | 路径 | 作用 |
|---|---|---|
| GET | `/hive/v0/whoami` | 身份 + `key_version` + `name` + 状态（§5.2） |
| GET | `/hive/v0/ping` | 心跳（30 秒）→ `{"ok":true,"ts":…}` |
| GET | `/hive/v0/caps` | 能力表（含 schema_version/revision/digest） |
| POST | `/hive/v0/table/sync` | 节点表增量同步（发我的更新，收对方的更新） |
| GET | `/hive/v0/table` | 全表（本机调试/管理） |
| POST | `/hive/v0/bye` | 告别：`{"reason":"shutdown"}`，对端置 link down |
| POST | `/hive/v0/revoke` | 撤销通知：`{"target_node_id":…}`（尽力而为） |

**配对端口（仅配对窗口，TLS 单向，无需客户端证书）**

| 方法 | 路径 | 作用 |
|---|---|---|
| POST | `/hive/v0/pair/begin` | 提交配对码与身份，返回 pair_id/nonce_b/B 身份 |
| POST | `/hive/v0/pair/accept` | 提交 A 的确认签名；B 校验并确认后返回 sig_b |
| POST | `/hive/v0/pair/cancel` | 取消本次配对 |

**v1 预留（v0 不注册，访问 404）**：`POST /hive/v0/ops`、`POST /hive/v0/key/rotate`。

**权限矩阵（完整）见附录 G。**

### 10.3 关键消息示例

`pair/begin` 请求 body：

```json
{"code":"123456","node_id":"6f1c2b8a-…","name":"客厅的手机","identity_public_key":"MFkw…","nonce_a":"00112233…"}
```

`pair/begin` 响应 body：

```json
{"pair_id":"c2a1f0e3-…","expires_in":120,"nonce_b":"ffeedd…","peer":{"node_id":"0a2b3c4d-…","name":"电脑助手","identity_public_key":"MFkw…","key_fingerprint":"sha256:…","key_version":1}}
```

`table/sync` 请求 body：

```json
{"since":{"0a2b3c4d-…":12},"statements":[{"statement":{…},"relayed_by":"…","hops":1,"observed_at":1797400000000,"source_node_id":"…"}]}
```

`table/sync` 响应 body：`{"statements":[…],"seen":{"6f1c2b8a-…":41}}`

## 11 Android / Python 实现约定

### 11.1 Android（MU，Kotlin）

- 身份密钥：`KeyPairGenerator("EC")` + `KeyGenParameterSpec`（AndroidKeyStore，P-256，purpose SIGN|VERIFY）；自签证书用 AndroidKeyStore 自动签发证书（`KeyStore.getCertificate`）或本地生成；`key_storage` 如实记录（不支持硬件保护时记录 `keystore_software`）。
- 签名：`Signature.getInstance("SHA256withECDSA")` → DER → Base64。
- 规范化 JSON：自己实现 JCS 受限子集（键按 UTF-16 排序、无空白、最小转义、整数）；用附录 F 向量做单元测试（与 Python 输出逐字节比对）。
- TLS：`SSLContext.getInstance("TLSv1.3")`；正常端口用 `KeyManagerFactory`（AndroidKeyStore）+ 自定义 `X509TrustManager`（仅查 SPKI 指纹）；配对端口用 `SSLServerSocket` 单向 TLS；两种端口都显式只允许 TLS 1.3。
- 新监听：HTTPS 主端口从 8950 起试；配对端口临时开在配对窗口内（由系统分配或 8960–8969 里找一个，广播/screen 里给出）。
- 发现：`DatagramSocket(8931)` 监听 + 向 255.255.255.255 与各接口广播地址发送；多网卡用 `NetworkInterface.getNetworkInterfaces()` 枚举 IPv4 广播地址。
- 存储：`files/hive/identity.json`（公开）、`identity.key`（如果软件密钥）、`trust/<node_id>.json`、`nodes.json`、`counter.json`；写盘原子（临时文件+重命名）。
- 计数器：`counter.json` + 备份副本；启动取 max；签名前先落盘。
- 前台：Hive 服务跟随现有共享前台服务（或独立前台服务），受电量守护暂停时把 `node_status` 置 `maintenance`（不是假装在线）。
- 不触碰现有 `/api/v1/*` 与 8899–8909 的旧服务器。

### 11.2 Python（Assistant）

- 需安装 `cryptography`（生成 P-256 密钥、自签证书、ECDSA 签名/验证）；在 `requirements` 或安装说明里注明。已实测 Python 3.10.5 + OpenSSL 1.1.1n 支持 TLS 1.3；**运行时断言** `ssl.HAS_TLSv1_3` 为真、`TLSVersion.TLSv1_3` 可用，否则明确报错不启动 hive 服务。
- 自签证书生成：`cryptography.x509`（CN=node_id，KeyUsage digitalSignature，EKU serverAuth+clientAuth，有效期 20 年）。
- 签名：`cryptography.hazmat.primitives.asymmetric.ec.ECDSA(hashes.SHA256())` → DER。
- JCS：自己实现受限子集；用附录 F 向量单元测试。
- TLS 配置按 §7.5；信任表变化时重建 `SSLContext`（加载信任证书）；客户端同样固定对端证书。
- 存储：`data/hive/`（若因权限不可写，回退工程根 `hive_data/`，与 phone 网关相同兜底；中文提示）。文件同 §11.1。
- 发现：UDP 8931 收听 + 广播（多网卡：枚举 IPv4 接口广播地址；实现不了时提供 `hive.discovery.broadcast_targets` 配置）；测试可用其他端口（配置项）。
- 网络页：在手机网关面板（8099）或新面板页加「网络」页（发现设备、配对确认、节点表两列、撤销信任、配对窗口开关）。
- hive 服务独立进程/独立端口；**与现有 phone 网关互不影响**；不重启用户正在用的其它服务。

### 11.3 共同约定

- 状态/能力/时间字段口径按 §5、§9。
- 日志：不打印私钥、token、完整配对上下文；可打印指纹前 16 位与 node_id 短码。
- 审计：撤销、配对、拒绝原因落本地日志（不含音视频）。
- 时间：毫秒 Unix 时间；本机判定只用本机时钟（§9.3）。

### 11.4 测试拓扑

- 双节点：手机（MU）+ Assistant（电脑）。**三节点**（两跳 gossip）：手机 + 两个 Assistant 实例（不同数据目录、不同 hive 主端口与发现端口，配置项区分）；两个实例模拟 B、C，手机模拟 A。
- 互操作用例：同一份 §附录 F 向量两端各自验签通过；A→B、B→A 双向签名互验；TLS 1.2 客户端被拒。

## 12 安全验收（v0 必过，逐条可执行）

1. 未配对节点无法访问正常端口任何接口（握手失败或 403）；配对端口在窗口关闭后不可连接。
2. TLS 1.2 / 明文客户端被拒。
3. 证书/SPKI 指纹不匹配时拒绝连接并告警；同密钥重签证书不需重新配对。
4. 伪造签名 / 改一个字节 / 换域标识的声明被拒收。
5. 过期声明、旧 counter 被忽略；同 counter 异内容标 conflict；counter 回滚被对端 `seen` 发现 → 本机停止签名进 maintenance。
6. 配对码过期 120 秒失效；错 5 次锁 60 秒；按 IP/全局限速；过期/取消/已用 pair_id 不可复用；重放 `begin/accept` 无效。
7. 只有双方各自确认后各写各的信任记录；只确认一方时无任何信任记录落盘。
8. 撤销后本机旧会话立即断、旧证书不再被接受；撤销通知失败不影响本地撤销；对端收到 revoke 后对称删除记录。
9. 单向授权不自动变双向（v1 校验逻辑存在但 v0 不放行任何 ops）。
10. 未配对 C 的声明可验签但 `identity_verified=false`、`trust_status=unknown`，不能调用任何服务。
11. `hops` 超过 2 的声明不转发；不向来源回发；重复声明不叠加。
12. TTL 仅按本机 `received_at + local_ttl` 判断；`expires_at` 过期声明不再算在线。
13. 链路 90 秒无流量 → suspect；180 秒 → down；恢复流量 → up；`bye` → down。
14. 单节点离线/网络全断：两端本地功能照常（手机照常录/分析/存；助手照常听/说/答）。
15. 锚点：无人配对时默认拒绝一切；重置身份后旧信任再也连不上。

## 13 分期与版本边界

### 13.1 v0 核心交付

身份密钥与迁移、发现、配对、TLS 1.3 双向、能力表（schema_version/revision/state/reason/digest）、签名声明（JCS+域标识）、节点表（三态、TTL、suspect→down、counter 回滚）、2 跳 gossip、网络页、撤销信任、全部安全验收（§12）。

### 13.2 冻结到后续

| 内容 | 版本 |
|---|---|
| 跨设备服务调用 `/ops`、L0–L3、审批、异步任务 | v1 |
| `key/rotate` | v0.1 |
| BLE 发现、mDNS、跨网段自动发现、互联网穿透 | v1+ |
| 经中继转发业务请求 | v1+ |
| 多路音频同步 / 回声消除 / 多设备麦克风混音 | 单独设计（与蜂群无关） |
| 全局调度器、共识算法、CRDT、向量时钟 | 不属当前目标 |
| 完整密钥轮换 UI | v0.1+ |

### 13.3 伴随功能施工顺序（用户已定：先电量守护 → 蜂群 v0 → 陌生人播报）

1. **电量守护 + `/status` battery**（1 个工作块）：MU 独立小改；产出 `battery{level,charging,pause_reason}` 正好供 `node_status` 用。
2. **蜂群 v0**：按 §13.4 的最小双节点实验起步。
3. **陌生人播报**（默认关）。
4. 手机麦克风：等用户说「详细谈谈」再开。

### 13.4 定稿检查表（进入施工的条件，逐条已在本稿落位）

| 条件 | 本稿位置 |
|---|---|
| 两端同一种 node_id 规范 | §4.1（UUIDv4） |
| 旧 MU / Assistant 迁移规则 | §4.1（新 hive_node_id + 旧→新映射，旧协议不动） |
| TLS 1.3 与身份凭证验证 | §7.3、§7.5 |
| 配对引导阶段 TLS 实现方式 | §7.1、§7.5、附录 E |
| 双方独立确认配对流程 | §7.2、附录 D |
| SPKI 指纹计算规则统一 | §4.2（SHA-256(DER SPKI)） |
| 能力表 schema / revision | §5.1、附录 B |
| Kotlin/Python 签名序列化一致 | §9.1、附录 F |
| 未知节点验签与信任分离 | §9.5 |
| counter 持久化与冲突 | §9.2 |
| 三态与状态转换 | §9.7、附录 H |
| TTL 不靠远端时钟 | §9.3 |
| Gossip 原声明与转发元数据分离 | §9.6 |
| API 认证/授权矩阵完整 | 附录 G |
| 撤销本地立即生效 | §8.3 |
| v0 / v1 边界 | §13.1、§13.2 |
| 安全验收可实际执行 | §12 |

**最小双节点实验（开工第一步）**：A=Assistant(Python)，B=MU(Android)。顺序：① UDP 互相发现 → ② 首次配对（双方确认指纹）→ ③ TLS 1.3 双向连接 → ④ 未配对访问被拒 → ⑤ 互读身份与能力表 → ⑥ 交换并验证签名声明 → ⑦ 撤销后旧会话立即失效 → ⑧ 断网后两端本地功能照常。通过后再做节点表持久化、两跳 gossip、状态界面、后台稳定性。

## 14 术语表

| 白话 | 字段/名字 |
|---|---|
| 节点 | node |
| 节点唯一 id | `node_id`（UUIDv4） |
| 每次开机换的随机号 | `boot_id` |
| 身份密钥版本 | `key_version` |
| 公钥指纹 | `key_fingerprint`（SHA-256(DER SPKI)） |
| 我会做什么 | `capabilities`（能力表）+ `caps_schema_version` / `caps_revision` |
| 我现在行不行 | `node_status`；连不连得上 `link_status`；会话 `session_status` |
| 签名声明 | `statement`（见 §9.1） |
| 节点表 | `table` |
| 转告来的消息 | `relayed`（`via`、`hops`、`observed_by`） |
| 校验码 | SAS（配对人工比对） |
| 证书固定 | pinning（SPKI） |
| 双向认证 | mTLS |
| 撤销信任 | `revoke` |

## 15 变更记录

- **v0.1（2026-12-16 初稿）**：三件配套事 + HiveLink v0 身份/能力/发现/自拟握手/节点表 gossip/接口清单/分期。
- **v0.2（2026-12-16，吸收外部 AI 安全实施指导书 v0.1）**：改 TLS 1.3 双向认证 + 指纹固定；签名声明；三态分离；权限方向性；安全验收清单。
- **v0.3（2026-12-16，按《HiveLink v0.3 最后一轮草案修订指导意见》定稿）**：
  1. P0-1：唯一主路线 = TLS 1.3 mTLS + 自签证书 + SPKI 指纹；**两阶段端口**（配对临时端口 / 正常主端口，§7.1、§7.5、附录 E）；
  2. P0-2：配对完整协议（begin/accept/cancel、pair_id+nonce、SAS 上下文与算法、限速与一次性、双方确认才写信任记录，§7.2、附录 D、附录 F 的 SAS 向量）；
  3. P0-3：node_id 统一 UUIDv4 + 旧→新迁移映射（旧协议不改，§4.1）；
  4. P0-4：能力表拆 `caps_schema_version` / `caps_revision`；动态值移入 `node_status`；state 三值 + reason；声明≠许可（§5）；
  5. P0-5：签名 = JCS + 域标识 `hivelink-node-statement-v0` + `ecdsa-p256-sha256` DER；给出字段清单、示例与测试向量（§9.1、附录 C、附录 F）；
  6. P0-6：未知节点三字段分离（signature_valid / identity_verified / trust_status）（§9.5）；
  7. P0-7：状态枚举改版（node ready/degraded/restarting/maintenance；link up/suspect/down/unknown；session active/idle/closed/none）；新增 received_at/last_seen_at/local_ttl；本机时钟判鲜；90s suspect/180s down（§9.3、§9.7、附录 H）；
  8. P0-8：counter 持久原子递增、先落盘再签、回滚检测（对端 seen）（§9.2）；
  9. P1-1：统一信封 + 错误结构 + 错误码（§10.1）；
  10. P1-2：API 权限矩阵（附录 G）；
  11. P1-3：撤销 / 轮换 / 重置边界（§8.3、§8.4）；
  12. P1-4：gossip 原声明与转发元数据分离、hops≤2、去重（§9.6）；
  13. P1-5：发现范围与限制、多网卡约定（§6、§11.3）；
  14. P1-6：Android 后台限制与心跳降级（§11.1、§9.3）；
  15. P1-7：v0/v1 边界冻结（§13）。
  16. 新增端口约定（MU hive 8950–8959、Assistant 8940、配对临时端口，§3.3、§11）。
  17. 附录 A–H 全补齐。
  18. **2026-12-17 勘误（审计划时发现）**：§9.1 的签名载荷固定为 **11 个字段**（origin_node_id / boot_id / counter / name / node_status / key_version / caps_schema_version / caps_revision / caps_digest / issued_at / expires_at）；`identity_public_key`、`signature_alg`、`signature` 是外层字段、不参与签名（附录 C/F 向量即按 11 字段计算）。`signature_alg` 只允许 `ecdsa-p256-sha256`，其它值拒收。

---

## 附录 A 身份对象 JSON 示例

```json
{
  "node_id": "6f1c2b8a-4e5d-4c1a-9b2e-7a3d5c8e9f01",
  "boot_id": "9b7e5d3c1a2f4e6d8c0b2a4f6e8d0c2b",
  "proto": "hive/0.1",
  "name": "客厅的手机",
  "key_version": 1,
  "created_at": 1797399000000,
  "identity_public_key": "MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAERxXyWvRlb3LptyucRdd76HDFN8a6Yc4L4Fokh07tzGs2EuCDkdoWZsT6zLdVJ/fZj8EfMGVxT8cBU1NBpEU88g==",
  "key_fingerprint": "sha256:faa470e01a46b2d836fe7ef4f541b155560524a98cffbdebaaf171aedb17c489",
  "key_storage": "keystore_hardware"
}
```

## 附录 B 能力表 JSON 示例

```json
{
  "caps_schema_version": 1,
  "caps_revision": 3,
  "services": {
    "vision.camera": {"state": "available", "resolutions": [[1920, 1080], [1280, 720]], "can_stream": true, "max_streams": 1},
    "vision.person.count": {"state": "available", "model": "yolov8n"},
    "vision.face.detect": {"state": "available", "model": "scrfd_500m"},
    "vision.face.recognize": {"state": "degraded", "reason": "人脸模型文件缺失", "dim": 512},
    "audio.mic": {"state": "available", "rate": 16000, "channels": 1, "max_seconds": 300},
    "audio.speaker.verify": {"state": "unavailable", "reason": "声纹模型未安装", "dim": 192},
    "ui.display": {"state": "available", "size": [1440, 3200], "notifications": true}
  },
  "limits": {"cpu_pct_max": 50}
}
```

上表的 `caps_digest`（JCS 摘要）示例：`sha256:accdfcd1b6b35f9a6f520318976f04d0434ab3eefcfbc0ccb1eca936e1f83260`

## 附录 C 节点声明 JSON 示例（测试数据）

```json
{
  "origin_node_id": "6f1c2b8a-4e5d-4c1a-9b2e-7a3d5c8e9f01",
  "boot_id": "9b7e5d3c1a2f4e6d8c0b2a4f6e8d0c2b",
  "counter": 7,
  "name": "客厅的手机",
  "node_status": "ready",
  "identity_public_key": "MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAERxXyWvRlb3LptyucRdd76HDFN8a6Yc4L4Fokh07tzGs2EuCDkdoWZsT6zLdVJ/fZj8EfMGVxT8cBU1NBpEU88g==",
  "key_version": 1,
  "caps_schema_version": 1,
  "caps_revision": 3,
  "caps_digest": "sha256:accdfcd1b6b35f9a6f520318976f04d0434ab3eefcfbc0ccb1eca936e1f83260",
  "issued_at": 1797400000000,
  "expires_at": 1797400300000,
  "signature_alg": "ecdsa-p256-sha256",
  "signature": "MEYCIQDAfWdT8tqSoejoshOVoPb2XffqWtoJ5of9foReRmSPFwIhAPJL/fOIj1YqdUJiuIH/ZB6hWmxCaYy2iWiB+0HJXOHI"
}
```

## 附录 D 配对流程时序图

```
A（发起方）                               B（被配对方）
[点"添加设备"]                        [点"允许新设备配对"]
                                       显示 6 位码(120s) + 二维码 + 自己指纹
                                       打开临时配对端口
  ── TLS 1.3 单向握手（B 出示证书）────────▶
  ── POST /pair/begin {code, A 身份, nonce_a} ─▶
                                        校验码/限速 → 生成 pair_id/nonce_b
  ◀─ {pair_id, B 身份, nonce_b, expires_in} ──
  双方界面显示：对方名字 / 对方指纹 / SAS
  [A 用户确认]                         [B 用户确认]
  ── POST /pair/accept {pair_id, sig_a} ──▶
                                        验 sig_a + 自己用户已确认
                                        → 原子写信任记录
  ◀─ {accepted:true, sig_b} ──────────
  验 sig_b → 原子写信任记录
  [配对成功]                           [配对成功，关闭窗口]

之后（正常通信）：
  ── TLS 1.3 双向（SPKI 固定）────────────▶
  ── GET /whoami → GET /caps → 签名声明 ──▶
  …… 每 30 秒 ping；每 30 秒或状态变化 table/sync ……
  ── POST /bye → TLS close ─────────────▶
```

## 附录 E 配对阶段 vs 正常通信阶段的区别

| 项目 | 配对引导阶段 | 正常通信阶段 |
|---|---|---|
| 监听 | 仅窗口内（120 秒）的临时端口 | 常驻主端口（MU 8950–8959 / Assistant 8940） |
| TLS | TLS 1.3 单向（服务端出示证书，不要求客户端证书） | TLS 1.3 双向（双方出示证书） |
| 客户端身份证明 | 应用层签名 `sig_a`（`hivelink-pair-confirm-v0\n + JCS(ctx)`） | TLS 客户端证书（SPKI 比对） |
| 服务端身份验证 | 客户端 TLS 拿到 B 公钥后由用户对指纹 + SAS 确认 | 客户端校验证书 SPKI == 本地信任记录 |
| 允许接口 | `/pair/begin`、`/pair/accept`、`/pair/cancel` | whoami/ping/caps/table*/bye/revoke |
| 未信任方的处理 | 可连（限速） | 直接拒（403 或握手失败） |
| 失败计数 | 5 次错码 → 锁 60 秒；按 IP/全局限速 | 不适用 |
| 写信任记录 | 双方各自确认 + 双方签名互验后才写 | 不涉及 |

## 附录 F 签名测试向量（已用 OpenSSL 3.5.5 实算并验证）

**测试公钥（SPKI DER, base64）**

```
MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAERxXyWvRlb3LptyucRdd76HDFN8a6
Yc4L4Fokh07tzGs2EuCDkdoWZsT6zLdVJ/fZj8EfMGVxT8cBU1NBpEU88g==
```

**SPKI 指纹**：`sha256:faa470e01a46b2d836fe7ef4f541b155560524a98cffbdebaaf171aedb17c489`

**签名载荷（附录 C 去掉 `identity_public_key`、`signature_alg`、`signature` 后的 11 个字段）**，JCS 规范化结果（UTF-8，360 字节）：

```
{"boot_id":"9b7e5d3c1a2f4e6d8c0b2a4f6e8d0c2b","caps_digest":"sha256:accdfcd1b6b35f9a6f520318976f04d0434ab3eefcfbc0ccb1eca936e1f83260","caps_revision":3,"caps_schema_version":1,"counter":7,"expires_at":1797400300000,"issued_at":1797400000000,"key_version":1,"name":"客厅的手机","node_status":"ready","origin_node_id":"6f1c2b8a-4e5d-4c1a-9b2e-7a3d5c8e9f01"}
```

**签名输入** = `b"hivelink-node-statement-v0\n" + 上面的规范化字节`；其 SHA-256：
`0b21f89f094c3f989c3bd2d11957a4caabe8139dd8d64905f9e7e1e2b3032b2d`

**签名（DER, 72 字节, base64）**：

```
MEYCIQDAfWdT8tqSoejoshOVoPb2XffqWtoJ5of9foReRmSPFwIhAPJL/fOIj1YqdUJiuIH/ZB6hWmxCaYy2iWiB+0HJXOHI
```

**验证**：`openssl dgst -sha256 -verify testpub.pem -signature sig.der sig_input.bin` → `Verified OK`。

**说明**
- ECDSA 签名随机：同一输入每次签名不同但都有效；用上例做「验签」向量，互操作用双方真实密钥交叉签验。
- 能力表向量：附录 B 的 JSON 的 JCS 字节 SHA-256 = 上文的 `caps_digest`（655 字节规范化结果，可在实现时直接比对）。
- 配对 SAS 向量：上下文 `{"a_key_fingerprint":"sha256:faa470e01a46b2d836fe7ef4f541b155560524a98cffbdebaaf171aedb17c489","a_node_id":"6f1c2b8a-4e5d-4c1a-9b2e-7a3d5c8e9f01","b_key_fingerprint":"sha256:cdfd13b9a58aa1bfddea2c955db8755cd1094f19c9a2bb9611d02f7e70c5fc97","b_node_id":"0a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d","nonce_a":"00112233445566778899aabbccddeeff","nonce_b":"ffeeddccbbaa99887766554433221100","pair_id":"c2a1f0e3-5b6d-4a7c-8e9f-0a1b2c3d4e5f","proto":"hive/0.1"}` → SHA-256 = `49a01cb09f6e4c2052f7aec56b072cc8d0a2c9c3fcfad686405010d6ce5992ca` → **SAS = `49A0-1CB0`**。
- JCS 受限子集：键按 UTF-16 码元排序；无空白；字符串最小转义（`\"` `\\` `\b` `\f` `\n` `\r` `\t`、其余控制字符 `\u00xx` 小写十六进制）；非 ASCII 直接 UTF-8；数值只允许整数（|n| ≤ 2^53−1）；禁止重复键、浮点、NaN、Infinity。

## 附录 G API 权限矩阵

| 接口 | 方法 | 监听 | TLS | 客户端证书 | 需已信任 | 额外 | 失败码 | 超时 |
|---|---|---|---|---|---|---|---|---|
| `/hive/v0/pair/begin` | POST | 配对端口（窗口内） | TLS 1.3 单向 | 否 | 否 | 6 位码；限速 | 400/410/429 | 10s |
| `/hive/v0/pair/accept` | POST | 配对端口 | TLS 1.3 单向 | 否 | 否 | pair_id + sig_a + 用户已确认 | 400/403/409/410/429 | 10s |
| `/hive/v0/pair/cancel` | POST | 配对端口 | TLS 1.3 单向 | 否 | 否 | pair_id | 400/410 | 5s |
| `/hive/v0/whoami` | GET | 主端口 | TLS 1.3 双向 | 是 | 是 | — | 401/403 | 5s |
| `/hive/v0/ping` | GET | 主端口 | TLS 1.3 双向 | 是 | 是 | — | 401/403 | 5s |
| `/hive/v0/caps` | GET | 主端口 | TLS 1.3 双向 | 是 | 是 | — | 401/403 | 5s |
| `/hive/v0/table/sync` | POST | 主端口 | TLS 1.3 双向 | 是 | 是 | since/statements | 400/401/403 | 10s |
| `/hive/v0/table` | GET | 主端口 | TLS 1.3 双向 | 是 | 是 | 本机管理/调试 | 401/403 | 5s |
| `/hive/v0/bye` | POST | 主端口 | TLS 1.3 双向 | 是 | 是 | 只影响当前连接 | 400/401/403 | 5s |
| `/hive/v0/revoke` | POST | 主端口 | TLS 1.3 双向 | 是 | 是 | 通知，尽力而为 | 400/401/403 | 5s |
| `/hive/v0/ops` | POST | — | — | — | — | **v1 预留，v0 返回 404** | 404 | — |
| `/hive/v0/key/rotate` | POST | — | — | — | — | **v0.1 预留，v0 返回 404** | 404 | — |

## 附录 H 状态转换表

**节点状态 node_status（节点自己声明）**

| 当前 | 触发 | 新状态 |
|---|---|---|
| （启动） | 完成自检 | ready |
| ready | 某能力不可用/模型缺失 | degraded |
| ready/degraded | 电量守护暂停、用户停共享、counter 回滚 | maintenance |
| maintenance | 恢复条件满足 | ready（重新自检） |
| 任意 | 进程重启 | restarting → 自检后 ready/degraded |
| degraded | 依赖恢复 | ready |

**连接状态 link_status（本机观测，针对某条直连）**

| 当前 | 触发 | 新状态 |
|---|---|---|
| unknown | TLS 握手成功 + whoami 校验通过 | up |
| up | 90 秒无已认证流量 | suspect |
| suspect | 收到已认证流量 | up |
| suspect | 再过 90 秒仍无流量（累计 180 秒） | down |
| up/suspect | 收到 bye / TLS 断开 / 撤销信任 | down |
| down | 重连成功（退避 1→2→…→30 秒） | up |
| down | 证书指纹与信任记录不符 | down（告警 identity_mismatch，不再重试直到用户处理） |

**会话状态 session_status（本机）**

| 当前 | 触发 | 新状态 |
|---|---|---|
| none | 连接建立完成 | active |
| active | 有请求/响应（含 ping） | active |
| active | 10 分钟无任何请求 | idle → closed（关连接） |
| active | 连接满 4 小时 | closed（强制重握手） |
| active | bye / 撤销 / 握手失败 | closed |

**未知节点（经转告）的三字段如何长出来**

| 情形 | signature_valid | identity_verified | trust_status |
|---|---|---|---|
| 自述签名验过，未配对 | true | false | unknown |
| 自述签名验过，已配对且公钥一致 | true | true | trusted |
| 自述签名验过但公钥与信任记录不一致 | true | false | 保持原样 + 告警 |
| 签名验不过 | false | false | unknown（丢弃） |
| 用户撤销 | 原样 | false | revoked |
