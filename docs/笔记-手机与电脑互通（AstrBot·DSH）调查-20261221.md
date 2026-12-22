# 笔记 · 手机 ↔ 电脑上的 DSH 互通调查（2026-12-21 14:40）

> **2026-12-21 22:54 更新（以这段为准）**：AstrBot 已升级到 **v4.30.5**、改用启动器实例目录 `<USERPROFILE>\.astrbot_launcher\instances\f3362f2c-d353-4c80-86ee-8ddb8457d729\core`，网页面板现在是 **http://localhost:4305**（下文 14:40 版本里的 6185 与旧 `.astrbot\data` 已过时）。
> **DSH 桥插件 `astrbot_plugin_dsh` 0.3.23 已装好**：22:52:13 通过面板接口上传安装，AstrBot 日志见 `Loading plugin astrbot_plugin_dsh ...` 与 `Installed plugin ... successfully`；状态 activated=true / failed=false；配置默认（`ingress_url`/`token` 留空自动读信标、`allow_users` 空 = 仅管理员）。DSH 侧 `dsh-astrbot-ingress` 0.3.23 仍在 3188 健康。
> **P1 已验收（2026-12-21 23:30）**：手机 Discord 发 `/dsh 你好` → bot 伊莲娜回复「已交给 DeepSeek Harness… 你好！我是你的开发助手…」→ 用户「不错不错」。该会话 `session-f6a62bf6-4ef5-4b70-89e4-e1b3b6d98b75`（标题「你好」）在 `<ASPRJ>` 工作区（DSH 侧边栏按工作区分组，切过去才看得到）；绑定表 `<USERPROFILE>\.dsh\dsh-astrbot-ingress\sessions.json`。命令 `/dsh help` 有；没有 `/dsh h` 别名。

> 你出门时说：「有事就通过 AstrBot 的 Discord bot 或微信 bot 联系；如果找到手机-电脑互通的办法可以记下来，回来看看。」这是调查结果（**只读调查，没有改 AstrBot 或任何设置**）。

## 一句话结论

**桥只差一半**：
- 电脑侧（DSH）**已就绪**：`dsh-astrbot-ingress` 插件在跑（`http://127.0.0.1:3188`，`/health` 返回 `ok:true`）；同机信标文件 `<USERPROFILE>\.dsh\astrbot-ingress.json` 存在且 30 秒自动刷新（里面有实际端口与 token，别外传）；DSH 侧配置在 `<USERPROFILE>\.dsh\dsh-astrbot-ingress\config.json`。
- AstrBot **在跑**（WebUI `http://127.0.0.1:6185`；数据目录 `<USERPROFILE>\.astrbot\data`），已启用两个聊天口子：
  - Discord：`[discord]Robot`（enable=true）
  - 微信个人号：`weixin_personal_pqlv`（enable=true；另一个 `weixin_personal` 是关的）
- **但 AstrBot 侧缺 `astrbot_plugin_dsh`（DSH 桥）插件**：`<USERPROFILE>\.astrbot\data\plugins\` 里没有它，AstrBot 日志里也没有它的记录，数据库里没有 DSH 会话 → **现在在 Discord / 微信里发 `/dsh …` 不会到 DSH**。

## 把它接上（回来你想用的话，约 2 分钟）

1. **装插件（离线）**：把下面这个现成文件夹整个复制到 AstrBot 插件目录
   - 源：`<USERPROFILE>\.dsh\profiles\web\node_modules\dsh-astrbot-ingress\astrbot_plugin_dsh`
   - 目标：`<USERPROFILE>\.astrbot\data\plugins\astrbot_plugin_dsh`
   - 或在 AstrBot WebUI → 插件 → 插件市场搜「DSH 桥」/ 填仓库 `https://github.com/CCYellowStar2/astrbot_plugin_dsh` 安装。
2. **重载插件**（WebUI 里点重载，或重启 AstrBot）。**同机部署什么都不用填**：`ingress_url`、`token` 留空会自动读信标文件。
   - 权限：`allow_users` 留空 = 仅管理员可用。`admins_id` 里已有 `<DISCORD_ID>`（应是你的 Discord 账号 ID）和 `astrbot`/`mo19`/`<ADMIN>`；如果你的微信账号不在管理员里，把它的 ID 填进 `allow_users`（或加进 `admins_id`）。
   - 私聊默认要走命令前缀：发 `/dsh 你好`；想私聊全部进 DSH，把 `private_passthrough` 打开。
3. **在手机上用**：Discord / 微信（对应 AstrBot 里那两个已启用的适配器）→ 给 bot 发 `/dsh 一句话` → 消息经 AstrBot → 本机 DSH（`127.0.0.1:3188`）→ 在电脑上开一个 DSH 会话干活，过程和结果实时回到聊天。
   - 会话工作目录：信标里写的是 `<ASPRJ>`（dsh-astrbot-ingress 启动时定的）。
   - 图片/文件双向：手机发给它的文件会落到本机 `.dsh-inbox`；DSH 要把文件发回给你，在回复里写 `[SEND_FILE: 绝对路径]`（工作区内已存在的文件，单文件约 12MB 内，一次最多 4 个）。
   - 审批/提问可以在聊天里直接回（也可回网页端点）。

## 我（这个电脑上的会话）能不能主动联系你

- **Discord 可以**：机器人令牌在本机 `D:\AstrBot\AstrBot_4.28.2_windows_amd64_portable\discord.txt`（明文，别外传）；你的 Discord 账号 ID 在 AstrBot `admins_id` 里（`<DISCORD_ID>`，我按它认）；可以用 Discord 的接口「建私聊 → 发消息」。**只有在真有急事时我才会用，平时不打扰**；要不要给我这个权限、或者只走装好的 `/dsh` 桥，你回来定。
- **微信个人号（weixin_oc）**：这台机器上没有发现简单的外部发消息入口（要经过 AstrBot 的适配器内部上下文，未验证）。要先靠 AstrBot 自己发（即装上桥后，你在微信里问它，它回你）——或者以后再看。

## 不推荐的替代路

- **手机浏览器直接开 DSH 网页**：DSH Web GUI（`http://127.0.0.1:3080`）默认只听本机 127.0.0.1，且没有给手机用的鉴权；要手机能开就得把端口暴露到局域网/转发，风险大，不建议。
- **助手自己的网页（8095）**：同样只本机、无鉴权，不适合当手机入口。
- **无线蜂群版手机麦克风/摄像头**：那是「手机给助手当麦克风和摄像头」用的，不是给你在手机上发消息的通道。

## 参考（只读）

- `<USERPROFILE>\.dsh\profiles\web\node_modules\dsh-astrbot-ingress\README.md`
- `<USERPROFILE>\.dsh\profiles\web\node_modules\dsh-astrbot-ingress\astrbot_plugin_dsh\README.md` 与 `_conf_schema.json`
- `<USERPROFILE>\.astrbot\data\cmd_config.json`（平台适配器；带 UTF-8 BOM，读取用 utf-8-sig）
- `<USERPROFILE>\.astrbot\data\data_v4.db`（`platform_sessions` / `conversations` / `platform_stats` 都显示 discord 与 weixin_oc 在用）

（本次调查没有安装插件/改 AstrBot 的任何配置/没有发任何消息。）
