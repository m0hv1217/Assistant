# 文档索引（Assistant）

> **更新（2026-12-22）**：开发日志**第一百零三节「C3 ASR 轻量引擎适配层（provider 注册表 + sherpa 默认 provider）」**——新增 `ASR\stream\engines\`（`base.py` 注册表/基类 + `sherpa_onnx.py` 默认 provider + `__init__.py` 导入即注册），`engine.py` 改成按 provider 分派初始化（未知模型类型中文报错，原识别逻辑不变）；以后加新引擎只需新增 provider 文件 + 注册一行；`test_c3.py` 33/0，回归 static 99/0、validate_all 15/0、c1 54/0、c2a 84/0、c2b 130/0、c2c 157/0、c2d 156/0。
> **更新（2026-12-22）**：开发日志**第一百零二节「C2d 复验修复（N1-C2d-1）：larynx_worker 声线清单动态对齐 config + 引擎 presets」**——`TTS\larynx_worker.py` 的 `KNOWN_VOICES` 不再单独当门槛：新增 `accepted_voices()` 动态合并「静态兜底 ∪ config\tts_voices.json 里 larynx ready ∪ larynx.exe presets」，本机 13 个声线（含 `v_984972cd`、`v_3acf9e20`、`v_73a984ae`）；请求音色属于 larynx 就真的用它，未知才回退启动音色并保留中文日志，不带 voice / 空串默认行为不变；`test_c2d.py` 新增 4b 段（真 worker 两轮 + 真 TTSClient→worker 全链路，play=False 不发声，wav 验时长 + 峰值）；C2d 复验测试 156/0，回归 C2A 84/0、C2B 130/0、C2C 157/0、STATIC 99/0、VALIDATE 15/0、C1 54/0；受保护真档案 78 文件 SHA-256 前后一致。详见 §102。
> **更新（2026-12-22）**：开发日志**第一百零一节「档案二期第 4 批 C2d：voice_binding 接播报」**——`Controller/state.py::WorldState` 新增 `speaker_person_id`（只在 `is_confident=true` 且带 `person_id` 时填，未识别/不自信为 None）；`Controller/output/tts_client.py::speak(text, voice=None)` 支持逐句覆盖音色（队列元素改为 `(sentence, voice)`，空/None 回落 `self.cfg.voice`，默认行为不变）；`Controller/controller.py` 两个 LLM 回复播报点统一走 `_speak_response()`：按当前说话人档案的 `voice_binding` + 当前播报引擎校验（从 `config/tts_voices.json` 现读，不写死），可用就传该音色，空串/未知/别引擎/缺件/没档案/查询失败一律回退默认并只打一条中文日志；`profiles/store.py::health()` 新增 `voice_binding_unplayable` 中文提醒（只提示不改绑定）；新测试 C2d 见 §101，回归见 §101；受保护真档案 SHA-256 前后一致。详见 §101。
> **更新（2026-12-22）**：开发日志**第一百节「档案二期第 3 批 C2c：档案导出/导入 zip」**——`profiles/store.py` 新增 `export_zip()` / `import_zip()`：zip 只含 `manifest.json` + `data/profiles/<id>/...`（声纹 .npy/.wav、人脸图/.npy、头像），**不含 events 历史识别记录与档案目录外文件**，导出走内存流不落 `data/`、不联网；导入先解到 `.dsh-dev/tmp/` 校验后按**新 id 新建**（不覆盖既有档案，重名自动加「（导入）/（导入 2）」后缀，`person_id` 与路径列全部改写；`emb_path` 为空的老照片按既有 pending 机制导入并进体检 `face_pending`）；拒绝绝对路径/`..`/反斜杠/白名单外路径/符号链接/加密/超条目/超大 zip，写盘前用 `Path.is_relative_to(PROFILES_DIR)` 校验；`GET /api/profiles-export.zip`（可选 `?pid=`，Content-Disposition 带 RFC5987 中文名）+ `POST /api/profiles-import.zip`（base64 JSON）；档案页新增「导出档案包 ZIP」（确认框写明「zip 里有人脸照片、声纹录音和向量，请勿发给别人」）与「导入档案包 ZIP（新建，不覆盖）」；新测试 C2c 见 §100，回归见 §100；受保护真档案 SHA-256 前后一致。详见 §100。
> **更新（2026-12-22）**：开发日志**第九十九节「档案二期第 2 批 C2b：合并重复档案」**——`profiles/store.py::merge(from_id, to_id, confirm=False)` 新增合并（`from_id` 并进 `to_id`，B 删除）；`POST /api/profiles-merge` 先预览（样本数/事件数/别名新增与跳过/第三方别名冲突/头像规则/启用状态）再确认执行；B 的声纹 `.npy/.wav`、人脸 `.jpg/.npy` 真搬进 A 目录（重名 `_1/_2` 后缀），DB 三列路径改写、别名去重并入、`events.person_id` 改挂 A、A 没头像用 B 的、A 的 `enabled` 不变；单事务改库失败自动回滚并搬回文件，合并后 `_mat_stamp=0.0` 清缓存；档案页详情新增「合并到…」预览 + 不可撤销二次确认；新测试 C2b 130/0，回归见 §99；受保护真档案 SHA-256 前后一致。详见 §99。
> **更新（2026-12-22）**：开发日志**第九十八节「档案二期第 1 批 C2a：体检补全 + 列表渲染 + 试听/试测 + 播报音色下拉」**——`profiles/store.py::health()` 保留原 4 类并新增 `face_few` / `stale`（≥90 天没认出）/ `same_device`（样本全同设备，建议补录）；档案页体检改为可见列表（谁/问题/建议）；声纹样本加「试听」（`GET /api/profiles/{pid}/voice/{filename}` + `<audio>`，缺文件/无原始录音中文提示）；详情加「试测」（选音频/录一句 → `POST /api/profiles/{pid}/test`，显示是不是 TA/相似度/最佳匹配）；恢复「播报音色」下拉，候选每次从后端动态读当前播报引擎音色（`/api/profiles-voice-options` + `config/tts_voices.json`，不写死），空=默认、跨引擎旧值提醒「当前引擎播不了」，保存走既有 PATCH `voice_binding`；不改播报链路。新测试 C2a 84/0，回归见 §98；受保护真档案 78 文件 SHA-256 前后一致。详见 §98。
> **更新（2026-12-22）**：开发日志**第九十七节「蜂群 v0 尾巴 C1：PC 自动纠正 MU 换地址 + 蜂群接入一键启停 + 陌生人播报开关」**——`attach/wireless.py` 连接前优先探测发现列表里的新地址（默认读蜂群管理页 `/api/state`），成功且与 trust 不一致时写回 `trust/<node>.json` 的 `peer_address`/`peer_port`（保留其它字段），失败回退原候选；`start_all.py` 默认拉起 hive（`hive/run_hive.py --data-dir hive_data`，:8940 / :8941 / UDP 8931），缺 `hive_data\identity.json` 跳过并中文提示、端口已被蜂群占用时提示「蜂群已在运行」不重复起；`stop_all.py` 认 `run_hive.py` 与 8940/8941；新增 `--stranger-mode {off,notify,speak}` 透传到手机网关（只改本次内存、不写回 `config/phone.json`，默认仍 off）；`--list` / 启动汇总显示蜂群与陌生人播报状态；新测试 C1 53/0，回归 hive 117/0、integration 72/0、wireless core 69/0、webui 34/0、controller 16/0、phone 11 组、r2 7/7、r6 14/0、r7 17/0、validate_all 15/0、test_static 99/0、apikey-mask 49/0。详见 §97。
> **更新（2026-12-21）**：开发日志**第九十六节「小玩法·手机提示屏（screen.show，MU 2.14 / 16 + Assistant）」**——新增 attach/wireless.py::show_screen()（独立 _screen_lock + 一次性 mTLS 客户端、403/429/503/400 与连接失败中文映射、仅连接级失败重试一次）、POST /api/screen/show（async def + asyncio.to_thread、请求/校验 400、无无线 503、MU 业务错 200 ok:false、成功 200 ok:true+duration_ms+text、GET 405）、WebUI「手机提示屏（无线）」卡片 #screen-panel 与独立 ScreenBoard（无 setInterval/innerHTML/localStorage）；说明书 docs\使用说明-手机提示屏.md，手机网关说明补「手机提示屏」小节；新测试 SCREEN_WIRELESS 38/0、WEBUI_SCREEN 49/0、Controller 实跑 CONTROLLER_SCREEN 7/0，node --check 通过；回归全过（hive 117/0、integration 72/0、phone 11 组、r2 7/7、r6 14/0、r7 17/0、wireless 62/34/16、validate_all 15/0、qr 25/30、test_static 99/0）；真机联动由测试员按说明书验。详见 §96。
> **更新（2026-12-21）**：开发日志**第九十五节「小玩法·手机扫码枪（手机当扫码枪）」**——新增 `attach/qrscan.py`（只读内存、延迟 import cv2；QRCodeDetector → Multi → Aruco → 一维条码，条码失败缩 480 宽回退；二维码上限约 134 字节 / 45 个汉字）与 `POST /api/qr/scan`（复用 `_attach_camera_jpeg()`，不改 `camera.jpg`；成功 200 / 手机画面拿不到 503 / 解码失败 200 中文矩阵）；WebUI 新增「手机扫码（手机当扫码枪）」卡片 `#qr-panel` + 独立 `QrScan`（无定时器、无 innerHTML、clipboard 回退）；说明书 `docs\使用说明-手机扫码（扫码枪）.md`，`手机网关说明.md` 补「手机扫码」小节；离线自测通过（QRSCAN_OFFLINE 24/0、WEBUI_QR 30/0），**真机扫码 BLOCKED（手机在跑监控）**、**零 MU 改动**；回归全过（validate_all 15/0；其 §93 首条旧断言已于 16:29 修好）。详见 §95。
> **更新（2026-12-20）**：开发日志**第九十四节「MOSS 播报 100% 失败修复：TTS 子进程 stdio 强制 UTF-8」**——`Controller/output/tts_client.py::_ensure_worker()` 启动 worker 时补 `env={**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}`（只给 worker，不改全局 `os.environ`），`TTS/tts_worker.py` 顶部在抓 `_proto` 前对 stdin/stdout/stderr 做 UTF-8 `reconfigure` 兜底，修掉 cp936 下中文 JSON 乱码导致的 MOSS pybind cast 错（播报 100% 失败）；新增 `.dsh-dev\qa\moss\test_moss_encoding_fix.py` 与 `docs\交付总结-20261220-MOSS播报修复.md`；修复前 A/B 均 cast 错 → 修复后 A/B 全过（A 就绪 5.11s / 合成 3.91s / 1.92s 音频），回归（hive 117/0、integration 72/0、phone 11 组、r2 7/7、r6 14/0、r7 17/0）全过。详见 §94。
> **更新（2026-12-20）**：开发日志**第九十三节「无线接入：手机当电脑麦克风/摄像头（同一 Wi‑Fi · 蜂群，MU 2.13 / 15）」**——新增 `attach/wireless.py`（`WirelessManager`：M2 蜂群目录解析、peers 候选地址探测、单泵 + 10 秒环 + 每连接游标、双常驻 mTLS 连接、403/429/503 中文映射）、4 条只回环 `/api/attach/wireless/*` 路由、`/api/attach/status` 的 `mode`/`wireless` 字段、三路 attach 输出 USB 优先/无线回退与 ASR/CV 门槛；WebUI 新增「无线接入（同一 Wi‑Fi · 蜂群）」面板（独立 `Wireless` JS 2 s 轮询）；`启动蜂群.bat` 自动命中 `hive_data` 时带 `--data-dir hive_data`；说明书 `docs\使用说明-无线接入（手机麦克风摄像头·蜂群版）.md`；离线自测（wireless core 42/0、WebUI 31/0）与 Controller 实跑 16/0，回归（hive 117/0、integration 72/0、phone 11 组、r2 7/7、r6 14/0、r7 17/0）全过。详见 §93。
> **更新（2026-12-20）**：开发日志**第九十二节「手机当电脑扬声器（电脑声音 → 手机，MU 2.12 / 14 + Assistant A5）」**——新增 `attach/speaker_bridge.py`（`SpeakerBridge`：soundcard WASAPI 回环抓默认播放设备 → 裸 socket `POST /attach/speaker` 推 48 kHz / 单声道 / 16-bit PCM）、`AttachManager.local_port()`、`GET /api/speaker/status`、`POST /api/speaker/start|stop` 与「手机扬声器（电脑声音 → 手机）」卡片；说明文档 `docs\使用说明-手机扬声器.md`；离线自测（桥 48/0、Controller 实跑 33/0）与回归（hive 117/0、integration 72/0、phone 11 组、r2 7/7、r6 14/0、r7 17/0）全过。详见 §92。
> **更新（2026-12-20）**：开发日志**第九十一节「第二层（仅虚拟摄像头）：OBS 虚拟摄像头」**——新增 `virtualio/`（`ObsBridge` + `VirtualIO`）、`GET /api/virtual/status`、`POST /api/virtual/camera/start|stop`、`GET /api/attach/camera.mjpg`、`GET /streamtest/camera.html` 与「电脑输出（虚拟摄像头）」卡片；说明文档 `docs\使用说明-电脑输出（虚拟摄像头）.md`；离线自测（static 92/0、obs_config 41/0、obs_ws 10/0、webui 40/0、controller e2e 18/0）与回归（hive 117/0、integration 72/0、phone 11 组、r2 7/7、r6 14/0、r7 17/0）全过。详见 §91。
> **更新（2026-12-20）**：开发日志**第九十节「推流测试页（MU 2.11 / 13）+ 助手 /api/streamtest/ping 与 adb reverse 探测通道」**——MU 2.11/13 推流测试页（拍照/录像/录音功能测试、连接测试终端框、USB/局域网/蓝牙/本地四模式、可选摄像头 ID）；Assistant 新增 `attach.__version__ = "2026.12.20"`、`GET /api/streamtest/ping`（返回 `{"ok":true,"app":"assistant","name":"Windows 家庭助手","version":"2026.12.20","platform":"windows"}`，先过 `_local_guard`：回环 + 同源 Origin）、`AttachManager.set_probe_port()` / `ensure_reverse_probe()`（`adb -s <serial> reverse tcp:9100 tcp:<webui端口>`；启动 / 刷新设备 / 接入 / 后台每 10 秒维护；`disconnect()` 不删，仅 `_atexit_cleanup()` 清理本进程记过的 serial）；回归 `hive/selftest` 117/0、`integration_test` 72/0、`phone/selftest` 11 组、r2 7/7、r6 14/0、r7 17/0，离线单测/ASGI 15/0、实跑 Controller 7/0、atexit 清理与 10 秒定时重建实测通过。详见 §90。

> **更新（2026-12-19）**：开发日志**第八十九节「USB 接入第一层：手机当助手的麦克风 / 摄像头（MU 2.10 / versionCode 12 + Assistant A2）」**——新增 `attach/`（adb 设备发现/接入/断开、10 秒环形缓冲 + 每连接游标、掉线检测、camera.jpg 代理、旧 forward 清理）与 WebUI「手机接入（USB）」卡片（6 条只回环 `/api/attach/*` 路由）；ASR 输入源新增「手机麦克风（USB 接入）」（`source=phone`，未接入中文报错、断线每 1.5s 重连不回退电脑麦）；看画面优先用手机摄像头（`VisionCapture` 独立 `attach_url`，优先级 USB 外接 > 手机网关 > 本机 CV；仅 `raw` 走手机）；`phone/selftest` 11 组、r2 7/7、r6 14/0、r7 17/0、`hive/selftest` 117/0、`integration_test` 72/0；真机 <PHONE_SERIAL>（<PHONE_MODEL> / MU 2.10）实测设备发现/接入/mic 约 32KB/s/相机 JPEG/切镜头/ASR phone 源/断开重连/掉线恢复全通过。详见 §89。

> **更新（2026-12-19）**：开发日志**第八十八节「MU 摄像头选择（v2.9 / versionCode 11）」**——MU 设置页新增「摄像头」一栏（默认后置 + 本机扫描到的每颗摄像头名称/ID/等效焦距），选择持久化 `camera_id` 并重启保持；预览/拍照/录像/监控/预录/AI 抽帧/共享抓拍与实时画面全用所选镜头；录制/监控/直播中禁止切换并提示，不可用或切换失败自动回退并提示；切镜头重建 Recorder/ImageCapture 并按新镜头重探分辨率；共享能力表档位在开启共享时一次性探测（切换后需重开共享）。MU `hiveSelfTest` 643/0、`powerGuardSelfTest` 34/34、`assembleDebug` 成功、手机安装 11/2.9。详见 §88。

> **更新（2026-12-19）**：开发日志**第八十七节「跨设备可见性 P3：事件原文件下载（events.file）」**——MU 2.8 / versionCode 10 新增 events.file 分块（4MiB/块、单文件 ≤200MB、120 次/60 秒、`X-File-Size/X-Offset/X-Length`）与授权第三开关；Assistant 新增 `HiveClient.request_raw_headers`、`ops_file_chunk`、`/api/ops/file/check` 与 `/api/ops/file` 流式转发、管理页 7 列「下载原文件」按钮/独立提示/隐藏 iframe 与两端审计；`hive/selftest.py` 116/0、`integration_test.py` 72×2。详见 §87。

> **更新（2026-12-19）**：开发日志**第八十六节「跨设备可见性第一批（P1 能力详情 + P2 事件清单/缩略图 + 授权开关 + 审计）」**——Assistant 作为 ops 客户端（`hive/ops.py` + `HiveClient.request_raw`）经 mTLS 调对端 `/hive/v0/ops`；`hive/admin.py` 新增 3 个只回环 GET 路由（`/api/ops/events`、`/api/ops/thumb`、`/api/peer/caps`）与管理页「能力详情」弹层、「手机事件（v1）」区块（不参与 1.6 秒重绘、缩略图 onerror 占位、中文原因常驻）；MU 2.7 / versionCode 9 已装手机（R1 报告 `hiveSelfTest` PASS=575）；Assistant `hive/selftest.py` 97/0、`integration_test.py` 72×2。详见 §86。

> **最新进展**：开发日志**第七十九节「把目-MU手机节点接进 Assistant（A+B 线）」**（2026-12-14）——新增 phone/ 手机网关（面板 :8099 + 手机推送 :8930 + UDP 8931 自动发现），把手机识别结论落成对话背景、把手机实时画面接成视觉抓帧的第二来源；新增白名单导出（声纹 192 维直搬、人脸按手机同款口径重算 512 维）；Controller 增加 --phone-url / --no-phone-vision（默认空/False，零影响），start_all/stop_all 登记手机网关；自测 phone/selftest.py 全绿。详见 §79。

> **更新（2026-12-16）**：开发日志**第八十节「手机网关联动优化：接住 MU v2.2 状态上报（自动配对 + token 持久）」**——`POST /status` 自动对齐手机地址/配对码、自动配对拿 token 并持久到 `data/phone/phone_link.json`；token 优先鉴权（手机换码、网关重启不失效）；`share:false` 自动离线并暂停拉取；旧的手动配置仍可用。详见 §80。

> **更新（2026-12-17）**：开发日志**第八十一节「蜂群 HiveLink v0 · 子批 A：Assistant 端 hive 底座」**——新增独立进程 `hive/run_hive.py`（HTTPS 主端口 :8940、回环管理页 :8941、UDP 发现 :8931、临时配对端口），实现 UUIDv4+P-256 身份、JCS/11 字段签名声明与节点表、能力表、双向确认配对、TLS 1.3 双向/单向、table/sync、撤销即断旧会话并重建信任表；双实例闭环 `INTEGRATION PASS=58 FAIL=0`、`SELFTEST PASS=66 FAIL=0`，旧目录零改动。详见 §81。

> **更新（2026-12-17）**：开发日志**第八十二节「蜂群 HiveLink v0 · 子批 B：目-MU（Android）hive 底座 + 真机双节点联调」**——MU 2.4（versionCode 6）新增「蜂群网络」页与手机端 hive 底座（身份/发现/双向确认配对/TLS 1.3 mTLS/能力表/11 字段声明/table-sync/撤销/电量守护 maintenance）；`hiveSelfTest` PASS=332；真机双节点 8 项联调通过；旧共享 8899–8909 与 `/api/v1/*` 不变。详见 §82。

> **更新（2026-12-17）**：开发日志**第八十三节「蜂群 HiveLink v0 · 子批 C：v0 收尾（节点表落盘 / 能力表版本合并 / 三节点两跳 / 界面与稳定性）」**——Assistant hive 补能力表版本合并四项校验（2/5/10/30 秒退避）、中继掉线置 unknown、停服 bye、`--caps-revision` 仅测试用，selftest 77 / integration 68 / r2·r6·r7 全过；MU 2.5（versionCode 7）补 `files/hive/nodes.json` 落盘与恢复重置、caps 合并与「能力表冲突」、N1 固定提示条 / N2 关闭后隐藏运行态行、节点表来源/TTL/caps 列，`hiveSelfTest` PASS=428；详见 §83。

> **更新（2026-12-18）**：开发日志**第八十四节「伴随功能 ③：陌生人主动播报（默认整项关）」**——新增 `phone/stranger.py`（判定 faceCount>0 且未认出名字 / 可选陌生声音、全局 60 秒冷却、安静时段 23:00–07:00、模式 off/notify/speak、审计 `data/phone/stranger_alerts.jsonl`）；`config/phone.json` 加 `stranger` 段（默认 off）与 `config/prompts/stranger.md` 文案；手机网关面板新增「陌生人提醒」区块与 `POST /stranger`（原子写回、只热更新 stranger 段）；Controller 新增仅本机回环的 `POST /api/speak`、`POST /api/notice`、`GET /api/notices` 与 WebUI 顶部 `#notice-bar`；`phone/selftest.py` 加 3 组用例；r2/r6/r7/hive 全过。详见 §84。

> **更新（2026-12-18）**：开发日志**第八十五节「收尾小批（蜂群/陌生人播报遗留清尾）」**——W1：Assistant 新增双击入口 `启动蜂群.bat`/`停止蜂群.bat`、中继恢复重算 `restore_relays_for`（只救 TTL 内仍有效的声明，bye 保护窗内不重算）、`POST /stranger` 7 键白名单（未知字段 400）与 `phone/selftest.py` 第 11 组；W2：MU 2.6（versionCode 8）补节点表落盘归一化与中继恢复（`hiveSelfTest` PASS=450）、手机/平板装 8/2.6 验证（手机 nodes.json 冷启动后已归一、平板两步开关通过）；桌面 4 个 .lnk 受沙箱写入限制 BLOCKED（替代生成器在 `MU-MIT\.dsh-dev\tools\`）；详见 §85。

> 2026-10-22 更新：目录已按「配置 / 数据」分离重构，工具入口也统一了。开发日志与各批次说明都在本 `docs/`；根目录只留交接书、企划书与脚本。

## 一、先读哪个

| 顺序 | 文件 | 作用 |
|---|---|---|
| 1 | `开发日志20261021.md` | **主日志**。第八节「收尾状态·接手要点」、第三节「对交接书的事实纠正」、第十六/十七节「目录重构 / 工具模块化」 |
| 2 | `../家庭助手项目_交接书20261015-3.md` | 你原来的总设计（**第三节的纠正优先于它**） |
| 3 | `../待办企划书20261015-3.md` | 你原来的排期 |
| — | `停止助手.bat` / `stop_all.py` | **一键停止**：停掉本项目所有进程（启动器 / 控制器 / 本机大模型 / ASR / CV / TTS / 桥接）并逐个核对六个端口；加 `--dry-run` 只预览不动手 |

| `开发日记20261023.md` | **白话版工作日记**（覆盖第 35–57 节）：白天修 bug / 做体验 / 真机验收；晚上把大模型搬到外部 API、开 QQ 门、踩「3.13 污染」雷、给语音环境做整理。踩坑与心得都在里面 |
| `启动器说明.md` | **启动前设置页**（双击 `启动助手.bat` → :8090）：选模型、开关功能、看显存/内存占用清单 |
| `实机测试清单.md` | 六步实机流程：前置检查 → 启动 → 四句语音 → 行为观察 → 收尾 → 反馈 |
| `清理记录20261022.md` | 删除凭据：原文件名、内含源文件功能、删除理由、恢复方式 |
| `设想-外移ASR与CV到手机.md` | **未开工的设想档案**（2026-10-23）：把听/看搬去安卓手机或树莓派；含实测数据（ASR 26%、TTS 77.7%）、通道取舍（蓝牙不适合传音频）、三条路线与代价、动手前待定项 |
| `手机网关说明.md` | **目-MU 手机节点接入**（2026-12-14）：A 线识别结论进对话背景 + B 线手机画面进视觉抓帧；手机端三步、面板每块含义、白名单生成与推手机、防火墙/常见问题；**D 线陌生人提醒（2026-12-18，默认关）** |
| `../hive/README.md` | **蜂群 HiveLink v0 · 子批 A（2026-12-17）**：Assistant 端 hive 底座启动/端口/数据目录/安全边界/管理 JSON 端点/指纹显示/测试/回滚 |
| `清理记录20261023.md` | **本次工作区整理**：归档 127 个一次性脚本、启动器备份留 3 份、清编译缓存；含「故意没动」清单与还原方法 |

## 二、目录约定（2026-10-22 起）

```
config/                 配置（不清理）
  active_models.json    当前生效的模型（model_manager.py 维护）
  model_registry.json   模型清单
  model_snapshots/      模型组合快照
  cv.yaml               CV 服务配置（会覆盖代码默认值）
  asr.yaml              ASR 行为参数（模型名仍以 active_models.json 为准）

data/                   数据
  cv_data/persistent/   faces.db、embeddings/        ← 持久
  cv_data/cache/        snapshots/、tmp/             ← 缓存
  asr_data/persistent/  speaker/{speakers.db,embeddings}
  asr_data/cache/
  tts_data/cache/       播报 wav
  logs/                 cv_service.log / stream_asr.log / ctrl.log
  sample_backups/  model_backups/
```

**改路径的口诀**：配置在 `config/`（含 yaml 与模型清单），数据在 `data/`（persistent 与 cache 分开）。不要在 yaml 里写相对路径——会按启动目录解析，容易写回旧位置。

## 三、常用命令

```cmd
:: 启动
python start_all.py                 :: CV + ASR + Controller
python start_all.py --enable llm    :: 连 llama-server 一起
python start_all.py --dry-run       :: 只看会启哪些

:: 打包（发布用）
python Assistant_pack_project.py --dry-run
python Assistant_pack_project.py                    :: GitHub 模式 → dist/Assistant_code_github_<ts>.zip
python Assistant_pack_project.py --include-privacy  :: + 人脸库/声纹库

:: 结构保留式备份 / 还原（2026-10-22 新增）
python Assistant_pack_project.py --backup           :: → dist/Assistant_backup_<ts>.zip
python Assistant_pack_project.py --backup --no-data :: 只要代码 + 配置
python Assistant_pack_project.py --restore <zip>    :: 解压回项目根（结构不变）
python Assistant_pack_project.py --restore <zip> --target D:\test --dry-run

:: 缓存清理
python clean_cache.py                 :: 预览（默认什么都不删）
python clean_cache.py --yes           :: 真删
python clean_cache.py --yes --keep-days 3
python clean_cache.py --yes --only tts logs pycache
```

## 四、工具入口（2026-10-22 从 tests 提到正式模块）

| 功能 | 新入口 | 旧入口（仍可用，会自动转发） |
|---|---|---|
| 声纹注册 | `cd ASR && python utils\register_speaker.py` | `python tests\register_speaker.py` |
| 音频诊断（实时电平） | `cd ASR && python utils\check_audio.py level --list` | `python utils\check_audio_level.py` |
| 音频诊断（采集链路） | `cd ASR && python utils\check_audio.py stream` | `python tests\check_stream_audio.py` |
| 人脸注册 | `cd CV && python tools\register_face.py register --name 张三` | `python tests\test_register.py register --name 张三` |
| 引导式人脸注册 | `cd CV && python tools\register_face_auto.py --name 张三` | `python tests\test_auto_register.py --name 张三` |

底层模块（供以后 API 复用）：
`ASR/speaker/register.py`（`SpeakerRegistrar`）、`CV/cv/face/register.py`（`register_*` + `list_persons`/`delete_person`）。

## 五、代码地图（没搬，仍在原处）

带行号的模块地图在 **`.dsh-dev/codemap/`**：`ASR.md`、`CV.md`、`Controller_工具链.md`。
改代码前先查地图、再回读源文件（**文档可能过时，结论以代码为准**）。

## 六、备份（回滚用，别删）

| 位置 | 内容 |
|---|---|
| `.dsh-dev/backup-20261021-124014/` | 批次 1（P2）原文件 |
| `.dsh-dev/backup-20261021-161504/` | 批次 2 原文件 |
| `.dsh-dev/backup-20261021-170706/` | TTS 批次原文件 |
| `.dsh-dev/backup-20261021-213209/` | 视觉检测 + 网页打字原文件 |
| `.dsh-dev/backup-20261021-223658-code-final/` | 全量代码快照（127 文件 / 0.88 MB） |
| `.dsh-dev/backup-20261022-000224-reorg/` | 目录重构前 12 个文件 |
| `.dsh-dev/backup-20261022-002220/` | CV 两个注册脚本原件 |

| `.dsh-dev/deleted-data-20261022-000224/` | 删除前的人脸/声纹数据（7 文件 / 107 KB） |
| `dist/Special_*` / `dist/Assistant_backup_*` | 版本快照 / 结构保留备份（含敏感数据，勿传公开仓库） |

## 七、过程记录（可整目录删除，不影响运行）

`.dsh-dev/qa/`（r2 回归、r3 TTS、r4 bug 探针、r5 工具验证）、`.dsh-dev/tools/`（本轮补丁脚本）、`.dsh-dev/plan*.md`、`review*.md`。

## 八、启动后的页面

主控网页：<http://127.0.0.1:8095>（`/api/chat` 可直接打字问）
CV 文档：<http://127.0.0.1:8100/docs>　ASR 文档：<http://127.0.0.1:8201/docs>
