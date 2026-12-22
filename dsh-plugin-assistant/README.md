# dsh-plugin-assistant（家庭助手 · DSH 工具桥）

## 这是什么

`dsh-plugin-assistant` 是一个 DSH 原生插件（Node ESM、零第三方依赖、无需构建），把本机常驻的「家庭助手 Assistant」现成的 HTTP 接口包成 6 个 agent 工具。

- DSH 负责总控、对话和工具调度；
- Assistant 继续负责 LLM 对话、TTS 语音、摄像头/CV 画面、历史上下文和启动器；
- **不改 Assistant 任何一行代码**，插件只连接本机回环地址 `127.0.0.1` / `localhost`。

本轮只做工具桥，不提供 DSH 网页里的助手面板。

## 六个工具

| 工具名 | 作用 | 对应 Assistant 接口 |
|---|---|---|
| `assistant_ask` | 让家庭助手走完整对话链路回答问题（回复会通过 TTS 念出来） | `POST http://127.0.0.1:8095/api/chat` |
| `assistant_say` | `speak` 语音播报、`notice` 记提醒、`notices` 查提醒（自动带 `?after=0`） | `POST /api/speak`、`POST /api/notice`、`GET /api/notices?after=0` |
| `assistant_snapshot` | 抓取 CV 一帧并保存为 jpg，返回路径和 Markdown | `GET /api/cv/snapshot/{kind}` |
| `assistant_status` | 汇总健康、配置、能力、启动器服务状态 | `GET /health`、`GET /api/config`、`GET /api/solo/caps`、`GET 8090/api/services` |
| `assistant_history` | `show` 看最近 10 条上下文、`clear` 开始新对话 | `GET /api/history`、`POST /api/chat/clear` |
| `assistant_services` | 查看启动器状态、启动或停止整套助手 | `GET 8090/api/state`、`GET 8090/api/services`、`POST 8090/api/start`、`POST 8090/api/stop` |

## 装了什么

插件目录（本工程）：

- `package.json`：插件清单，声明 `dsh.bundle.patch`；
- `cordis.patch.yml`：bundle patch，插入 `id: assistant-bridge`、`name: dsh-plugin-assistant`；
- `lib/index.js`：插件本体，导出 `name` / `inject: ['tools']` / `apply(ctx, config)`；
- `test/bridge.test.mjs`：假 Assistant HTTP 服务 + 模拟真 `ctx.tools.register()` 校验的集成测试；
- `tools/install.mjs`：安装脚本（备份 → 复制插件 → 修改 profile -> 校验）；
- `tools/uninstall.mjs`：卸载脚本（移除依赖、bundle 条目和 node_modules 目录 → 校验）。

安装到 DSH 后，**实际只动了这些地方**：

1. `%DSH_HOME%\profiles\web\package.json`（默认 `C:\Users\<你>\.dsh\profiles\web\package.json`）：
   - `dependencies` 增加 `"dsh-plugin-assistant": "file:<本插件目录绝对路径>"`；
   - `dsh.profile.bundles` 数组增加 `"dsh-plugin-assistant"`；
2. `%DSH_HOME%\profiles\web\node_modules\dsh-plugin-assistant\`：复制插件的 `package.json`、`cordis.patch.yml`、`lib\index.js`（安装脚本还会复制 `README.md`）。

不会修改：

- Assistant 原有的 Python 代码、配置和 data；
- DSH profile 里的 `cordis.yml`（DSH 自己重写）；
- 其他插件；
- profile 自己的 `cordis.patch.yml`（本插件由 bundle patch 插入 `assistant-bridge`，不再重复追加显式 insert）。

## 怎么安装 / 怎么运行

### 安装到当前 DSH profile

在正常权限的桌面终端（不是低完整性沙箱）里运行：

```powershell
node "<ASSISTANT_ROOT>\dsh-plugin-assistant\tools\install.mjs"
```

默认安装到 `%USERPROFILE%\.dsh` 的 `web` profile。也可以显式指定：

```powershell
node tools\install.mjs --home "<USERPROFILE>\.dsh" --profile web
```

脚本会先备份 profile 的 `package.json` 和 `cordis.patch.yml` 到本工程的 `.dsh-dev\backup-profile-<时间戳>\`，再安装并校验。

安装完成后 **重启一次 DSH（完全关掉再打开）**，因为新装包时 Node 的模块解析表在启动时建立，热生效不保证。

### 手动安装（等价步骤）

如果不想跑脚本，在本机正常权限下：

1. 备份 `%DSH_HOME%\profiles\web\package.json` 和 `cordis.patch.yml` 到 `.dsh-dev\backup-profile-<时间戳>\`；
2. 把 `package.json`、`cordis.patch.yml`、`lib\index.js` 复制到 `%DSH_HOME%\profiles\web\node_modules\dsh-plugin-assistant\`；
3. 在 `package.json` 的 `dependencies` 加 `"dsh-plugin-assistant": "file:<ASSISTANT_ROOT>\\dsh-plugin-assistant"`，在 `dsh.profile.bundles` 加 `"dsh-plugin-assistant"`；
4. 重启 DSH。

### 自测命令

```powershell
node --test "<ASSISTANT_ROOT>\dsh-plugin-assistant\test\bridge.test.mjs"
```

配置合成校验（只在影子 home 上跑，不要对真实 `<USERPROFILE>\.dsh` 跑 `--dump-config`）：

```powershell
$env:DSH_HOME = "<ASSISTANT_ROOT>\dsh-plugin-assistant\.dsh-dev\dsh-home"
node "<USERPROFILE>\AppData\Roaming\npm\node_modules\@deepseek-ai\dsh\lib\bin.js" --profile web --dump-config
```

> 说明：影子 home 里只放了本插件的包，其它 profile bundle 在该环境中会因找不到包而被 DSH 跳过（输出里会有 `dsh: skipping profile bundle ... cannot resolve ...` 提示）。因此影子 `--dump-config` 只能证明本插件的 `assistant-bridge` 条目会被合成进去或清掉，不能代表整份真实 profile 配置与真实环境完全等价；真实 profile 的其它 bundle 未被本插件修改。

装/卸/回滚（影子 home）：

```powershell
node tools\install.mjs --home .dsh-dev\dsh-home
node tools\uninstall.mjs --home .dsh-dev\dsh-home
node tools\install.mjs --home .dsh-dev\dsh-home
```

## 怎么用（对话里怎么说）

重启 DSH 并新开会话后，直接用自然语言对 agent 说，例如：

- 「用 `assistant_status` 看看家庭助手现在状态。」
- 「让家庭助手回答我：今天晚饭吃什么？用 `assistant_ask`。」
- 「用 `assistant_say` 让助手语音播报：该吃饭了。」
- 「帮我记一条提醒：八点吃药。」（agent 会调 `assistant_say` 的 `notice`）
- 「看看刚才有哪些提醒。」（`assistant_say` 的 `notices`）
- 「拍一张家庭助手摄像头画面。」（`assistant_snapshot`）
- 「看看家庭助手最近聊了什么，然后清空历史。」（`assistant_history`）
- 「启动家庭助手。」/「停掉家庭助手。」（`assistant_services`）

`assistant_ask` 会走完整 LLM 链路并让助手语音播报；只想看状态、历史、画面或启停服务时，用对应的专用工具，不要用 `assistant_ask`。

## 配置在哪改

插件配置在插件自己的 `cordis.patch.yml` 的 `assistant-bridge.config` 里（也可在 DSH 配置层按 `id: assistant-bridge` 覆盖）：

```yaml
- insert:
    - id: assistant-bridge
      name: 'dsh-plugin-assistant'
      config:
        baseUrl: http://127.0.0.1:8095
        launcherUrl: http://127.0.0.1:8090
```

- `baseUrl`：Controller 地址，默认 `http://127.0.0.1:8095`；
- `launcherUrl`：启动器地址，默认 `http://127.0.0.1:8090`；
- 可选项：`timeoutMs`（默认 30000）、`askTimeoutMs`（默认 180000）、`snapshotDir`（默认见下）；
- 缺省或空串会使用默认值，尾部 `/` 会自动去掉；
- 为安全起见，只允许 `127.0.0.1` / `localhost` 的本机 `http://` 地址，写外网主机会直接报配置错误。

## 数据存哪

- 截图：`%DSH_HOME%\data\dsh-assistant\screenshots\snapshot-<时间戳>-<kind>.jpg`；
  - 没有设置 `DSH_HOME` 时使用 `~/.dsh\data\dsh-assistant\screenshots\`（Windows 即 `%USERPROFILE%\.dsh\...`）；
  - 可以在配置里用 `snapshotDir` 改到别处。
- 其余数据都在 Assistant 原有目录里，本插件不新建数据库、不保存对话内容。
- 测试临时文件只写在本工程的 `.dsh-dev\test-tmp\`，测试结束会清理。

## 怎么备份

- `tools/install.mjs` 每次安装前都会把 profile 的 `package.json` 和 `cordis.patch.yml` 复制到本工程 `.dsh-dev\backup-profile-<时间戳>\`；
- 手动备份也只需复制这两个文件；**不要备份或还原 `cordis.yml`**（DSH 每次启动会重写它）；
- 要回滚配置，可从对应备份目录把 `package.json` 复制回 profile，然后重启 DSH。

## 怎么卸载

一条命令（推荐，在正常权限终端运行）：

```powershell
node "<ASSISTANT_ROOT>\dsh-plugin-assistant\tools\uninstall.mjs"
# 或指定 home/profile：
node tools\uninstall.mjs --home "<USERPROFILE>\.dsh" --profile web
```

脚本会：

1. 删除 `profiles/web/package.json` 的 `dependencies["dsh-plugin-assistant"]`；
2. 从 `dsh.profile.bundles` 删除 `"dsh-plugin-assistant"`；
3. 删除 `profiles/web/node_modules/dsh-plugin-assistant\`；
4. 校验 JSON 仍可解析、三处都已清理，重复运行不报错。

之后重启 DSH 即可。不要手动改 `cordis.yml`。备份文件可保留在 `.dsh-dev\backup-profile-*\` 以备回滚。

## 出问题怎么办

| 现象 | 排查与处理 |
|---|---|
| 工具调用提示「家庭助手没在运行」 | 双击 Assistant 根目录的 `启动助手.bat`，或让 agent 调 `assistant_services` 的 `action=start`；确认 8095 端口在监听。 |
| 工具调用提示「启动器没在跑」 | 双击 `启动助手.bat` 启动 8090 启动器，再调 `assistant_services`。 |
| DSH 里看不到 6 个 `assistant_*` 工具 | 确认已把插件装进当前 profile 并且 `dsh.profile.bundles` 含 `dsh-plugin-assistant`；然后**完全重启 DSH** 再开新会话；检查 DSH 启动日志里有没有报错。 |
| 截图提示「摄像头/CV 服务没在跑」 | 确认 CV 服务已启动、Assistant 配置里启用了摄像头；换一个 `kind` 再试。 |
| `assistant_ask` 超时 | 大模型可能正在处理长问题；稍后再试，或调大配置里的 `askTimeoutMs`（默认 180 秒）。 |
| 提示配置错误：只允许本机 | 把 `baseUrl` / `launcherUrl` 改成 `http://127.0.0.1:...` 或 `http://localhost:...`；本插件不访问外网。 |
| 装不上 / 写入被拒绝 | 请用正常权限的桌面终端运行安装脚本；不要在低完整性沙箱里写 DSH home。 |
| 想确认插件文件语法 | `node --check lib\index.js` 和 `node --test test\bridge.test.mjs`。 |

快捷自检：

```powershell
node --check lib\index.js
node --test test\bridge.test.mjs
```

**以后想改哪句话，直接跟我说。**

## 验收清单（自己点一遍）

1. **做什么：** 关掉 DSH 再重新打开，然后新开会话 → **看到：** DSH 正常启动，新装的插件随 profile 一起加载，并进入一个全新对话，没有旧上下文。
2. **做什么：** 在新会话里问它「你有哪些 assistant 开头的工具」 → **看到：** 列出 6 个工具：`assistant_ask`、`assistant_say`、`assistant_snapshot`、`assistant_status`、`assistant_history`、`assistant_services`。
3. **做什么：** 让它调一次 `assistant_status` → **看到：** 返回结果里有 `ok`、`health`、`config`、`caps`、`services`，并显示 Controller 和各服务状态。
4. **做什么：** 双击 Assistant 根目录的「启动助手.bat」，等待 Controller 起来后再让它调一次 `assistant_status` → **看到：** `ok: true`，`health` / `config` / `caps` 都有内容（`services` 也能看到端口状态）。
5. **做什么：** 让它调 `assistant_ask` 问一句「你好」 → **看到：** 返回 `ok: true`、`reply` 文本和 `elapsed_s`，同时助手语音播报回复。
6. **做什么：** 让它调 `assistant_snapshot`（不传 kind 即 raw） → **看到：** 返回 `path`、`bytes`、`markdown`，并在截图目录看到新的 `snapshot-*-raw.jpg` 文件（大于 1KB）。
7. **做什么：** 让它调 `assistant_history`（`action=show`） → **看到：** 返回 `turns`、`messages` 和最近 10 条 `recent` 记录。
8. **做什么：** 让它调 `assistant_services`（`action=state`） → **看到：** 返回启动器状态摘要和 `services.items` 各服务端口清单。
9. **做什么：** 关闭 Assistant 后再调用任意一个工具（例如 `assistant_status`） → **看到：** 返回中文 `{ ok: false, error: "..." }` 并提示下一步，而不是英文堆栈。
10. **做什么：** 运行 `node tools\uninstall.mjs` 后再完全重启 DSH → **看到：** `profiles/web/package.json` 与 `node_modules` 里不再有 `dsh-plugin-assistant`，`assistant_*` 工具消失。