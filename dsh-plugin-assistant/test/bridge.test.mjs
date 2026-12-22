import test, { before, after, beforeEach } from 'node:test';
import assert from 'node:assert/strict';
import http from 'node:http';
import net from 'node:net';
import { mkdir, rm, stat } from 'node:fs/promises';
import { existsSync } from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const testDir = dirname(fileURLToPath(import.meta.url));
const pluginRoot = resolve(testDir, '..');
const plugin = await import(pathToFileURL(join(pluginRoot, 'lib', 'index.js')).href);

const TEST_TMP_ROOT = join(pluginRoot, '.dsh-dev', 'test-tmp');
const TEST_SNAPSHOT_DIR = join(TEST_TMP_ROOT, 'screenshots');
const ABSENT = Symbol('absent');

const JPEG_BYTES = Buffer.concat([
  Buffer.from([0xff, 0xd8, 0xff, 0xe0, 0x00, 0x10]),
  Buffer.from('JFIF-家庭助手测试画面-'.repeat(120), 'utf8'),
  Buffer.from([0xff, 0xd9]),
]);

let controller;
let launcher;
let controllerMode = 'normal';
let launcherMode = 'normal';

function isPlainObject(value) {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

const SUPPORTED_SCHEMA_KEYWORDS = new Set([
  'type', 'oneOf', 'properties', 'required', 'additionalProperties', 'items',
  'enum', 'const', 'description', 'title', 'default', 'examples',
]);
const SCHEMA_TYPES = new Set(['object', 'array', 'string', 'number', 'integer', 'boolean', 'null']);

function assertSupportedSchema(schema, label) {
  assert.ok(isPlainObject(schema), `${label} 必须是 JSON Schema 对象`);
  for (const key of Object.keys(schema)) {
    assert.ok(SUPPORTED_SCHEMA_KEYWORDS.has(key), `${label}.${key} 是不受支持的 JSON Schema 关键字`);
  }
  assert.equal(typeof schema.type, 'string', `${label}.type 必须是字符串`);
  assert.ok(SCHEMA_TYPES.has(schema.type), `${label}.type 不受支持：${schema.type}`);
  if (schema.type === 'object') {
    if (Object.hasOwn(schema, 'properties')) {
      assert.ok(isPlainObject(schema.properties), `${label}.properties 必须是对象`);
      for (const [key, child] of Object.entries(schema.properties)) {
        assertSupportedSchema(child, `${label}.properties.${key}`);
      }
    }
    if (Object.hasOwn(schema, 'required')) {
      assert.ok(Array.isArray(schema.required), `${label}.required 必须是顶层数组`);
      assert.ok(schema.required.every((item) => typeof item === 'string'), `${label}.required 必须都是字符串`);
      for (const key of schema.required) {
        assert.ok(
          isPlainObject(schema.properties) && Object.hasOwn(schema.properties, key),
          `${label}.required 引用了不存在的属性：${key}`,
        );
      }
    }
  }
  if (schema.type === 'array' && Object.hasOwn(schema, 'items')) {
    assertSupportedSchema(schema.items, `${label}.items`);
  }
  if (Object.hasOwn(schema, 'enum')) {
    assert.ok(Array.isArray(schema.enum) && schema.enum.length > 0, `${label}.enum 必须是非空数组`);
    for (const item of schema.enum) {
      assert.equal(typeof item, schema.type, `${label}.enum 值类型需为 ${schema.type}`);
    }
  }
}

function createFakeCtx() {
  const tools = new Map();
  const effectCleanups = [];

  const ctx = {
    tools: {
      register(definition) {
        assert.ok(isPlainObject(definition), '工具定义必须是对象');
        assert.equal(typeof definition.name, 'string', '工具名必须是字符串');
        assert.ok(definition.name.length > 0, '工具名不能为空');
        assert.ok(isPlainObject(definition.parameters), `tool "${definition.name}" parameters 必须是 JSON Schema`);
        assert.equal(definition.parameters.type, 'object', `tool "${definition.name}" parameters.type 必须是 object`);
        assert.ok(isPlainObject(definition.parameters.properties), `tool "${definition.name}" parameters.properties 必须是对象`);
        assert.ok(Array.isArray(definition.parameters.required), `tool "${definition.name}" parameters.required 必须是顶层数组`);
        assertSupportedSchema(definition.parameters, `tool "${definition.name}" parameters`);

        const output = definition.output;
        if (output === undefined || output === null || typeof output !== 'object' || typeof output.render !== 'function') {
          throw new TypeError(`tool "${definition.name}" must declare output { schema, render, presentationMeta? }`);
        }
        assertSupportedSchema(output.schema, `tool "${definition.name}" output.schema`);
        assert.equal(output.schema.type, 'object', `tool "${definition.name}" output.schema 根必须是 object`);
        assert.equal(typeof definition.execute, 'function', `tool "${definition.name}" execute 必须是函数`);
        assert.equal(typeof definition.description, 'string', `tool "${definition.name}" description 必须是字符串`);
        assert.ok(definition.description.trim().length > 0, `tool "${definition.name}" description 不能为空`);

        if (tools.has(definition.name)) {
          throw new Error(`tool "${definition.name}" is already registered`);
        }
        tools.set(definition.name, definition);
        let disposed = false;
        return () => {
          if (disposed) return;
          disposed = true;
          tools.delete(definition.name);
        };
      },
    },
    effect(callback, label) {
      assert.equal(typeof callback, 'function', 'ctx.effect() 需要回调');
      const cleanup = callback();
      const entry = { label, cleanup, disposed: false };
      effectCleanups.push(entry);
      return () => {
        if (entry.disposed) return;
        entry.disposed = true;
        if (typeof entry.cleanup === 'function') entry.cleanup();
      };
    },
    get() {
      return undefined;
    },
    on() {
      return () => {};
    },
  };

  return {
    ctx,
    tools,
    effectCleanups,
    disposeAll() {
      for (const entry of effectCleanups.splice(0)) {
        if (entry.disposed) continue;
        entry.disposed = true;
        if (typeof entry.cleanup === 'function') entry.cleanup();
      }
    },
  };
}

function loadPlugin(overrides = {}) {
  const fake = createFakeCtx();
  const config = {
    baseUrl: controller.url,
    launcherUrl: launcher.url,
    timeoutMs: 2000,
    askTimeoutMs: 2000,
    snapshotDir: TEST_SNAPSHOT_DIR,
    ...overrides,
  };
  plugin.apply(fake.ctx, config);
  return { fake, tools: fake.tools, config };
}

function sendJson(res, status, value) {
  if (res.writableEnded) return;
  res.statusCode = status;
  res.setHeader('content-type', 'application/json; charset=utf-8');
  res.end(JSON.stringify(value));
}

async function startServer(handler) {
  const requests = [];
  const server = http.createServer(async (req, res) => {
    const chunks = [];
    try {
      for await (const chunk of req) chunks.push(chunk);
    } catch {
      // A timed-out client may abort the request body; record whatever arrived.
    }
    const rawBody = Buffer.concat(chunks).toString('utf8');
    let body;
    if (rawBody.trim()) {
      try {
        body = JSON.parse(rawBody);
      } catch {
        body = rawBody;
      }
    } else {
      body = undefined;
    }
    const record = { method: req.method, url: req.url, headers: req.headers, rawBody, body };
    requests.push(record);
    try {
      await handler(record, res);
    } catch {
      if (!res.headersSent) {
        res.statusCode = 500;
        res.setHeader('content-type', 'application/json; charset=utf-8');
      }
      if (!res.writableEnded) {
        res.end(JSON.stringify({ ok: false, error: '假服务内部异常' }));
      }
    }
  });
  await new Promise((resolveListen, reject) => {
    server.once('error', reject);
    server.listen(0, '127.0.0.1', resolveListen);
  });
  const address = server.address();
  return {
    url: `http://127.0.0.1:${address.port}`,
    port: address.port,
    requests,
    server,
    async close() {
      server.closeAllConnections?.();
      await new Promise((resolveClose) => server.close(resolveClose));
    },
  };
}

async function controllerHandler(req, res) {
  if (controllerMode === 'all500') {
    sendJson(res, 500, { ok: false, error: '模拟上游故障' });
    return;
  }
  const pathname = new URL(req.url, 'http://127.0.0.1').pathname;

  if (req.method === 'POST' && pathname === '/api/chat') {
    if (controllerMode === 'chatBusy') {
      sendJson(res, 200, { ok: false, error: 'LLM 正忙（上一句还在处理），请稍后再试' });
      return;
    }
    if (controllerMode === 'slowChat') {
      await new Promise((resolveDelay) => setTimeout(resolveDelay, 180));
      if (!res.writableEnded) {
        sendJson(res, 200, { ok: true, text: '慢回复', reasoning: '', elapsed: 0.18, vision: false });
      }
      return;
    }
    if (controllerMode === 'longChat') {
      sendJson(res, 200, {
        ok: true,
        text: '长'.repeat(5000),
        reasoning: '',
        elapsed: 9.9,
        vision: true,
      });
      return;
    }
    sendJson(res, 200, {
      ok: true,
      text: '你好，我是家庭助手',
      reasoning: '内部思考',
      elapsed: 1.25,
      vision: false,
    });
    return;
  }

  if (req.method === 'POST' && pathname === '/api/speak') {
    if (controllerMode === 'speakBusy') {
      sendJson(res, 409, { ok: false, busy: true });
      return;
    }
    if (controllerMode === 'speak503') {
      sendJson(res, 503, { ok: false, error: '语音不可用' });
      return;
    }
    sendJson(res, 200, { ok: true, sentences: 2 });
    return;
  }

  if (req.method === 'POST' && pathname === '/api/notice') {
    sendJson(res, 200, { ok: true, id: 7 });
    return;
  }

  if (req.method === 'GET' && pathname === '/api/notices') {
    const notices = Array.from({ length: 23 }, (_, index) => ({
      id: index + 1,
      ts: 100 + index,
      text: `提醒第${index + 1}条${'长'.repeat(80)}`,
      source: 'test',
    }));
    sendJson(res, 200, { ok: true, latest_id: 23, notices });
    return;
  }

  if (req.method === 'GET' && pathname.startsWith('/api/cv/snapshot/')) {
    if (controllerMode === 'snapshot503') {
      res.statusCode = 503;
      res.end('CV not available');
      return;
    }
    res.statusCode = 200;
    res.setHeader('content-type', 'image/jpeg');
    res.end(JPEG_BYTES);
    return;
  }

  if (req.method === 'GET' && pathname === '/health') {
    sendJson(res, 200, {
      ok: true,
      subscribers: 2,
      total_events: 17,
      uptime: 12.5,
      cv_base: 'http://127.0.0.1:8100',
      asr_base: 'http://127.0.0.1:8201',
    });
    return;
  }

  if (req.method === 'GET' && pathname === '/api/config') {
    if (controllerMode === 'config500') {
      sendJson(res, 500, { ok: false, error: '配置读取失败' });
      return;
    }
    sendJson(res, 200, {
      enable_cv: true,
      enable_asr: true,
      vision_mode: false,
      llm_model: 'qwen-test',
    });
    return;
  }

  if (req.method === 'GET' && pathname === '/api/solo/caps') {
    sendJson(res, 200, {
      ok: true,
      controller: true,
      llm: { ok: true, backend: 'openai', model: 'qwen-test', vision: false, reachable: true },
      asr: { ok: true, engines: { whisper: { ok: true }, qwen: { ok: true } } },
      tts: { ok: true, resident: true, voice: 'Yuewen' },
      cv: { ok: true, base: 'http://127.0.0.1:8100', detail: { ok: true } },
    });
    return;
  }

  if (req.method === 'GET' && pathname === '/api/history') {
    if (controllerMode === 'history500') {
      sendJson(res, 500, { ok: false, error: '历史读取失败' });
      return;
    }
    const items = Array.from({ length: 13 }, (_, index) => ({
      role: index % 2 === 0 ? 'user' : 'assistant',
      text: `第${index + 1}条消息${'长'.repeat(index === 12 ? 300 : 10)}`,
    }));
    sendJson(res, 200, { ok: true, turns: 7, messages: 13, items });
    return;
  }

  if (req.method === 'POST' && pathname === '/api/chat/clear') {
    if (controllerMode === 'clear500') {
      sendJson(res, 500, { ok: false, error: '清空失败' });
      return;
    }
    sendJson(res, 200, { ok: true, cleared: 3, cleared_messages: 6 });
    return;
  }

  sendJson(res, 404, { ok: false, error: '假服务没有这个接口' });
}

async function launcherHandler(req, res) {
  if (launcherMode === 'all500') {
    sendJson(res, 500, { ok: false, error: '模拟上游故障' });
    return;
  }
  const pathname = new URL(req.url, 'http://127.0.0.1').pathname;

  if (req.method === 'GET' && pathname === '/api/state') {
    if (launcherMode === 'state500') {
      sendJson(res, 500, { ok: false, error: '启动器状态失败' });
      return;
    }
    const many = Array.from({ length: 30 }, (_, index) => ({
      id: `voice-${index}`,
      name: `音色${index}`,
      note: '很长的说明'.repeat(30),
    }));
    sendJson(res, 200, {
      ok: true,
      running: false,
      launcher: {
        services: { cv: true, asr: true, llm: true, tts: true },
        llm: { backend: 'openai', model: 'qwen-test', api_key: '', base_url: 'http://127.0.0.1:11434/v1' },
      },
      resource: { ram_mb: 1234 },
      tts_engines: many,
      voices_by_engine: { api: many },
      asr_models: many,
      langs: ['zh', 'en'],
      backup_dir: 'E:\\x',
    });
    return;
  }

  if (req.method === 'GET' && pathname === '/api/services') {
    sendJson(res, 200, {
      ok: true,
      ready: false,
      running: false,
      items: [
        { key: 'cv', name: 'CV', port: 8100, enabled: true, up: false, extra: 'ignored' },
        { key: 'asr', name: 'ASR', port: 8201, enabled: true, up: false },
        { key: 'llm', name: 'LLM', port: 8080, enabled: true, up: false },
        { key: 'ctrl', name: 'Controller', port: 8095, enabled: true, up: false },
        { key: 'tts', name: 'TTS', port: 0, enabled: true, up: false },
      ],
    });
    return;
  }

  if (req.method === 'POST' && pathname === '/api/start') {
    if (launcherMode === 'alreadyRunning') {
      sendJson(res, 200, { ok: false, error: '已经在运行中' });
      return;
    }
    sendJson(res, 200, { ok: true, pid: 4321, cmd: 'python start_all.py' });
    return;
  }

  if (req.method === 'POST' && pathname === '/api/stop') {
    sendJson(res, 200, { ok: true, note: '已停止' });
    return;
  }

  sendJson(res, 404, { ok: false, error: '假启动器没有这个接口' });
}

function findRequest(server, { method, path }) {
  const record = server.requests.find((item) => item.method === method && item.url === path);
  assert.ok(
    record,
    `期望请求 ${method} ${path}，实际收到：${server.requests.map((item) => `${item.method} ${item.url}`).join(', ') || '(无)'}`,
  );
  return record;
}

function assertRequest(server, { method, path, body = ABSENT }) {
  const record = findRequest(server, { method, path });
  assert.equal(record.method, method);
  assert.equal(record.url, path);
  if (body === ABSENT) {
    assert.equal(record.rawBody, '', `${method} ${path} 不应发送请求体`);
  } else {
    assert.ok(record.rawBody.length > 0, `${method} ${path} 缺少请求体`);
    assert.deepEqual(record.body, body);
  }
  assert.equal(record.headers.origin, undefined, '请求不应带 Origin 头');
  return record;
}

function assertChineseToolError(result, toolName) {
  assert.ok(isPlainObject(result), `${toolName} 必须返回普通对象`);
  assert.equal(result.ok, false, `${toolName} 应返回 ok:false`);
  assert.equal(typeof result.error, 'string', `${toolName} 应包含 error 字符串`);
  assert.match(result.error, /[\u4e00-\u9fff]/, `${toolName} error 应包含中文`);
  assert.doesNotMatch(result.error, /TypeError|fetch failed|ECONNREFUSED|\n\s+at\s/, `${toolName} 不得泄露英文错误或堆栈`);
}

async function getClosedPortUrl() {
  const server = net.createServer();
  await new Promise((resolveListen, reject) => {
    server.once('error', reject);
    server.listen(0, '127.0.0.1', resolveListen);
  });
  const { port } = server.address();
  await new Promise((resolveClose) => server.close(resolveClose));
  return `http://127.0.0.1:${port}`;
}

before(async () => {
  controller = await startServer(controllerHandler);
  launcher = await startServer(launcherHandler);
});

beforeEach(() => {
  controllerMode = 'normal';
  launcherMode = 'normal';
  if (controller) controller.requests.length = 0;
  if (launcher) launcher.requests.length = 0;
});

after(async () => {
  await rm(TEST_TMP_ROOT, { recursive: true, force: true });
  if (controller) await controller.close();
  if (launcher) await launcher.close();
});

test('AC-1b：导出 name/inject/apply 齐全，apply 注册 6 个工具并通过假 ctx 真校验', () => {
  assert.equal(plugin.name, 'dsh-plugin-assistant');
  assert.deepEqual(plugin.inject, ['tools']);
  assert.equal(typeof plugin.apply, 'function');

  const { fake, tools } = loadPlugin();
  const names = [...tools.keys()].sort();
  assert.deepEqual(names, [
    'assistant_ask',
    'assistant_history',
    'assistant_say',
    'assistant_services',
    'assistant_snapshot',
    'assistant_status',
  ]);

  for (const [name, definition] of tools) {
    assert.match(definition.description, /[\u4e00-\u9fff]/);
    assert.ok(definition.description.length > 20);
    assert.equal(definition.parameters.type, 'object');
    assert.ok(Array.isArray(definition.parameters.required));
    assert.equal(definition.output.schema.type, 'object');
    const rendered = definition.output.render({}, { ok: true, tool: name });
    assert.deepEqual(rendered, [{ type: 'text', text: JSON.stringify({ ok: true, tool: name }, null, 2) }]);
  }

  assert.throws(
    () => fake.ctx.tools.register({
      name: 'bad-no-output',
      description: 'x',
      parameters: { type: 'object', properties: {}, required: [] },
      execute() {},
    }),
    /must declare output/,
  );
  assert.throws(
    () => fake.ctx.tools.register({
      name: 'bad-render',
      description: 'x',
      parameters: { type: 'object', properties: {}, required: [] },
      output: { schema: { type: 'object' }, render: 'not-a-function' },
      execute() {},
    }),
    /must declare output/,
  );
  assert.throws(
    () => fake.ctx.tools.register({
      name: 'bad-params',
      description: 'x',
      parameters: { type: 'object', properties: {}, required: ['missing'] },
      output: { schema: { type: 'object' }, render() { return []; } },
      execute() {},
    }),
    /不存在的属性/,
  );
  assert.throws(() => fake.ctx.tools.register(tools.get('assistant_status')), /already registered/);

  fake.disposeAll();
  assert.equal(tools.size, 0, 'disposer 应清理全部 6 个工具');
});

test('配置：只允许本机回环地址，末尾斜杠会被去掉', async () => {
  const bad = createFakeCtx();
  assert.throws(
    () => plugin.apply(bad.ctx, { baseUrl: 'http://example.com:8095' }),
    /127\.0\.0\.1|localhost/,
  );
  assert.throws(
    () => plugin.apply(bad.ctx, { launcherUrl: 'https://127.0.0.1:8090' }),
    /http/,
  );

  const { fake, tools } = loadPlugin({
    baseUrl: `${controller.url}/`,
    launcherUrl: `${launcher.url}/`,
  });
  const result = await tools.get('assistant_ask').execute({ text: '你好' }, {});
  assert.equal(result.ok, true);
  assertRequest(controller, { method: 'POST', path: '/api/chat', body: { text: '你好' } });
  fake.disposeAll();
});

test('assistant_ask 成功：POST /api/chat，映射 text/elapsed/vision', async () => {
  const { fake, tools } = loadPlugin();
  const result = await tools.get('assistant_ask').execute({ text: '你好' }, {});
  assert.equal(result.ok, true);
  assert.equal(result.reply, '你好，我是家庭助手');
  assert.equal(result.elapsed_s, 1.25);
  assert.equal(result.vision, false);
  assert.match(result.note, /TTS/);
  assertRequest(controller, { method: 'POST', path: '/api/chat', body: { text: '你好' } });
  assert.ok(Buffer.byteLength(JSON.stringify(result), 'utf8') <= 4096);
  fake.disposeAll();
});

test('assistant_ask 长回复：返回体控制在 2–4KB 并带截断提示', async () => {
  controllerMode = 'longChat';
  const { fake, tools } = loadPlugin();
  const result = await tools.get('assistant_ask').execute({ text: '讲个长故事' }, {});
  assert.equal(result.ok, true);
  assert.ok(Buffer.byteLength(JSON.stringify(result), 'utf8') <= 3800);
  assert.match(result.reply, /（回复较长，已截断）$/);
  assert.equal(result.vision, true);
  assertRequest(controller, { method: 'POST', path: '/api/chat', body: { text: '讲个长故事' } });
  fake.disposeAll();
});

test('assistant_ask 失败：HTTP 200 + ok:false 与超时都翻译成中文对象', async () => {
  controllerMode = 'chatBusy';
  const { fake, tools } = loadPlugin();
  const busy = await tools.get('assistant_ask').execute({ text: '你好' }, {});
  assert.equal(busy.ok, false);
  assert.equal(busy.error, 'LLM 正忙（上一句还在处理），请稍后再试');
  assertRequest(controller, { method: 'POST', path: '/api/chat', body: { text: '你好' } });

  controllerMode = 'slowChat';
  controller.requests.length = 0;
  const fast = loadPlugin({ timeoutMs: 45, askTimeoutMs: 45 });
  const started = Date.now();
  const timedOut = await fast.tools.get('assistant_ask').execute({ text: '慢一点' }, {});
  assert.equal(timedOut.ok, false);
  assert.match(timedOut.error, /家庭助手超过 .* 秒没回应/);
  assert.ok(Date.now() - started < 1000);
  assertRequest(controller, { method: 'POST', path: '/api/chat', body: { text: '慢一点' } });
  await new Promise((resolveDelay) => setTimeout(resolveDelay, 220));

  const invalid = await fast.tools.get('assistant_ask').execute({ text: '   ' }, {});
  assert.equal(invalid.ok, false);
  assert.match(invalid.error, /1–500/);

  fast.fake.disposeAll();
  fake.disposeAll();
});

test('assistant_say 成功：speak / notice / notices（必须带 ?after=0）', async () => {
  const { fake, tools } = loadPlugin();
  const say = tools.get('assistant_say');

  const speak = await say.execute({ action: 'speak', text: '该吃饭了' }, {});
  assert.deepEqual(speak, { ok: true, sentences: 2 });
  assertRequest(controller, { method: 'POST', path: '/api/speak', body: { text: '该吃饭了' } });

  const notice = await say.execute({ action: 'notice', text: '记得喝水' }, {});
  assert.deepEqual(notice, { ok: true, id: 7 });
  assertRequest(controller, { method: 'POST', path: '/api/notice', body: { text: '记得喝水' } });

  const notices = await say.execute({ action: 'notices' }, {});
  assert.equal(notices.ok, true);
  assert.equal(notices.latest_id, 23);
  assert.equal(notices.notices.length, 20);
  assert.equal(notices.notices[0].id, 1);
  assert.ok(notices.notices[0].text.startsWith('提醒第1条'));
  assert.ok(notices.notices[0].text.length <= 200);
  assertRequest(controller, { method: 'GET', path: '/api/notices?after=0' });
  assert.ok(Buffer.byteLength(JSON.stringify(notices), 'utf8') <= 4096);

  fake.disposeAll();
});

test('assistant_say 失败：409 忙、503 上游错误、500 与非法 action', async () => {
  const { fake, tools } = loadPlugin();
  const say = tools.get('assistant_say');

  controllerMode = 'speakBusy';
  const busy = await say.execute({ action: 'speak', text: '你好' }, {});
  assert.deepEqual(busy, { ok: false, error: '助手正在说话/播报，稍后再试' });
  assertRequest(controller, { method: 'POST', path: '/api/speak', body: { text: '你好' } });

  controllerMode = 'speak503';
  controller.requests.length = 0;
  const unavailable = await say.execute({ action: 'speak', text: '你好' }, {});
  assert.equal(unavailable.ok, false);
  assert.match(unavailable.error, /语音不可用/);
  assertRequest(controller, { method: 'POST', path: '/api/speak', body: { text: '你好' } });

  controllerMode = 'all500';
  controller.requests.length = 0;
  const notices = await say.execute({ action: 'notices' }, {});
  assertChineseToolError(notices, 'assistant_say');
  assert.match(notices.error, /模拟上游故障/);
  assertRequest(controller, { method: 'GET', path: '/api/notices?after=0' });

  const invalid = await say.execute({ action: 'dance' }, {});
  assertChineseToolError(invalid, 'assistant_say');
  assert.match(invalid.error, /speak、notice 或 notices/);

  fake.disposeAll();
});

test('assistant_snapshot 成功：默认 raw 落盘 jpg 且大于 1KB', async () => {
  const { fake, tools } = loadPlugin();
  const result = await tools.get('assistant_snapshot').execute({}, {});
  assert.equal(result.ok, true);
  assert.ok(result.path.startsWith(TEST_SNAPSHOT_DIR), `截图应落在配置目录：${result.path}`);
  assert.equal(result.bytes, JPEG_BYTES.length);
  assert.ok(result.bytes > 1024);
  assert.equal(result.markdown, `![助手画面](${result.path})`);
  assert.ok(existsSync(result.path));
  const info = await stat(result.path);
  assert.equal(info.size, result.bytes);
  assertRequest(controller, { method: 'GET', path: '/api/cv/snapshot/raw' });

  const pose = await tools.get('assistant_snapshot').execute({ kind: 'pose' }, {});
  assert.equal(pose.ok, true);
  assert.match(pose.path, /-pose\.jpg$/);
  assertRequest(controller, { method: 'GET', path: '/api/cv/snapshot/pose' });

  fake.disposeAll();
});

test('assistant_snapshot 失败：CV 503 与非法 kind 返回中文错误', async () => {
  controllerMode = 'snapshot503';
  const { fake, tools } = loadPlugin();
  const result = await tools.get('assistant_snapshot').execute({ kind: 'faces' }, {});
  assertChineseToolError(result, 'assistant_snapshot');
  assert.match(result.error, /摄像头\/CV 服务没在跑/);
  assert.match(result.error, /启动 CV|画面类型/);
  assertRequest(controller, { method: 'GET', path: '/api/cv/snapshot/faces' });

  controller.requests.length = 0;
  const invalid = await tools.get('assistant_snapshot').execute({ kind: 'nope' }, {});
  assertChineseToolError(invalid, 'assistant_snapshot');
  assert.match(invalid.error, /raw、pose/);
  assert.equal(controller.requests.length, 0, '非法 kind 不应发起请求');
  fake.disposeAll();
});

test('assistant_status 成功：顶层含 health/config/caps/services 四块', async () => {
  const { fake, tools } = loadPlugin();
  const result = await tools.get('assistant_status').execute({}, {});
  assert.equal(result.ok, true);
  for (const key of ['health', 'config', 'caps', 'services']) {
    assert.ok(Object.hasOwn(result, key), `顶层应包含 ${key}`);
  }
  assert.equal(result.health.ok, true);
  assert.equal(result.health.subscribers, 2);
  assert.equal(result.config.enable_cv, true);
  assert.equal(result.caps.controller, true);
  assert.equal(result.services.ok, true);
  assert.equal(result.services.ready, false);
  assert.equal(result.services.items.length, 5);

  assertRequest(controller, { method: 'GET', path: '/health' });
  assertRequest(controller, { method: 'GET', path: '/api/config' });
  assertRequest(controller, { method: 'GET', path: '/api/solo/caps' });
  assertRequest(launcher, { method: 'GET', path: '/api/services' });
  assert.ok(Buffer.byteLength(JSON.stringify(result), 'utf8') <= 4096);
  fake.disposeAll();
});

test('assistant_status 失败：Controller 500 时 ok:false，且各块单独给中文错误', async () => {
  controllerMode = 'all500';
  const { fake, tools } = loadPlugin();
  const result = await tools.get('assistant_status').execute({}, {});
  assert.equal(result.ok, false);
  assert.equal(typeof result.error, 'string');
  assert.match(result.error, /模拟上游故障/);
  assert.equal(result.health.ok, false);
  assert.match(result.health.error, /模拟上游故障/);
  assert.equal(result.config.ok, false);
  assert.equal(result.caps.ok, false);
  assertRequest(controller, { method: 'GET', path: '/health' });
  assertRequest(controller, { method: 'GET', path: '/api/config' });
  assertRequest(controller, { method: 'GET', path: '/api/solo/caps' });
  fake.disposeAll();
});

test('assistant_status：单个块失败不拖垮整体（config 500 / services 500）', async () => {
  controllerMode = 'config500';
  const { fake, tools } = loadPlugin();
  const result = await tools.get('assistant_status').execute({}, {});
  assert.equal(result.ok, true);
  assert.equal(result.health.ok, true);
  assert.equal(result.config.ok, false);
  assert.match(result.config.error, /配置读取失败/);
  assert.equal(result.caps.ok, true);
  fake.disposeAll();

  launcherMode = 'all500';
  controllerMode = 'normal';
  const second = loadPlugin();
  const servicesDown = await second.tools.get('assistant_status').execute({}, {});
  assert.equal(servicesDown.ok, true);
  assert.equal(servicesDown.services.ok, false);
  assert.match(servicesDown.services.error, /模拟上游故障/);
  assert.ok(Object.hasOwn(servicesDown, 'error') === false, 'Controller 正常时顶层不应报错');
  second.fake.disposeAll();
});

test('assistant_history 成功：show 最近 10 条并截断 200 字；clear 映射 cleared 字段', async () => {
  const { fake, tools } = loadPlugin();
  const history = tools.get('assistant_history');

  const show = await history.execute({}, {});
  assert.equal(show.ok, true);
  assert.equal(show.turns, 7);
  assert.equal(show.messages, 13);
  assert.equal(show.recent.length, 10);
  assert.equal(show.recent[0].role, 'assistant');
  assert.match(show.recent[0].content, /^第4条消息/);
  assert.equal(show.recent[9].content.length, 200, '超长 text 应截断到 200 字');
  assertRequest(controller, { method: 'GET', path: '/api/history' });

  controller.requests.length = 0;
  const cleared = await history.execute({ action: 'clear' }, {});
  assert.deepEqual(cleared, { ok: true, cleared: 3, cleared_messages: 6 });
  assertRequest(controller, { method: 'POST', path: '/api/chat/clear' });
  fake.disposeAll();
});

test('assistant_history 失败：show/clear 上游 500 返回中文原因', async () => {
  const { fake, tools } = loadPlugin();
  const history = tools.get('assistant_history');

  controllerMode = 'history500';
  const show = await history.execute({ action: 'show' }, {});
  assertChineseToolError(show, 'assistant_history');
  assert.match(show.error, /历史读取失败/);
  assertRequest(controller, { method: 'GET', path: '/api/history' });

  controllerMode = 'clear500';
  controller.requests.length = 0;
  const clear = await history.execute({ action: 'clear' }, {});
  assertChineseToolError(clear, 'assistant_history');
  assert.match(clear.error, /清空失败/);
  assertRequest(controller, { method: 'POST', path: '/api/chat/clear' });
  fake.disposeAll();
});

test('assistant_services 成功：state/start/stop 的方法、路径、请求体正确', async () => {
  const { fake, tools } = loadPlugin();
  const services = tools.get('assistant_services');

  const state = await services.execute({ action: 'state' }, {});
  assert.equal(state.ok, true);
  assert.ok(isPlainObject(state.state));
  assert.equal(state.state.ok, true);
  assert.equal(state.services.ok, true);
  assert.equal(state.services.items.length, 5);
  assert.ok(Buffer.byteLength(JSON.stringify(state), 'utf8') <= 4096);
  assertRequest(launcher, { method: 'GET', path: '/api/state' });
  assertRequest(launcher, { method: 'GET', path: '/api/services' });

  launcher.requests.length = 0;
  const start = await services.execute({ action: 'start' }, {});
  assert.deepEqual(start, { ok: true, pid: 4321, cmd: 'python start_all.py' });
  assertRequest(launcher, { method: 'POST', path: '/api/start', body: { dry_run: false } });

  launcher.requests.length = 0;
  const stop = await services.execute({ action: 'stop' }, {});
  assert.deepEqual(stop, { ok: true, note: '已停止' });
  assertRequest(launcher, { method: 'POST', path: '/api/stop' });
  fake.disposeAll();
});

test('assistant_services 失败：重复启动 200+ok:false、stop 500、state 半失败', async () => {
  const { fake, tools } = loadPlugin();
  const services = tools.get('assistant_services');

  launcherMode = 'alreadyRunning';
  const duplicate = await services.execute({ action: 'start' }, {});
  assertChineseToolError(duplicate, 'assistant_services');
  assert.equal(duplicate.error, '已经在运行中');
  assertRequest(launcher, { method: 'POST', path: '/api/start', body: { dry_run: false } });

  launcherMode = 'all500';
  launcher.requests.length = 0;
  const stop = await services.execute({ action: 'stop' }, {});
  assertChineseToolError(stop, 'assistant_services');
  assert.match(stop.error, /模拟上游故障/);
  assertRequest(launcher, { method: 'POST', path: '/api/stop' });

  launcherMode = 'state500';
  launcher.requests.length = 0;
  const state = await services.execute({ action: 'state' }, {});
  assertChineseToolError(state, 'assistant_services');
  assert.match(state.error, /启动器状态失败/);
  assert.ok(Object.hasOwn(state, 'services'), '另一块成功时应保留 services');
  assertRequest(launcher, { method: 'GET', path: '/api/state' });
  assertRequest(launcher, { method: 'GET', path: '/api/services' });
  fake.disposeAll();
});

test('AC-3：家庭助手/启动器关闭时，6 个工具都返回中文 {ok:false,error} 且不抛异常', async () => {
  const deadController = await getClosedPortUrl();
  const deadLauncher = await getClosedPortUrl();
  const { fake, tools } = loadPlugin({
    baseUrl: deadController,
    launcherUrl: deadLauncher,
    timeoutMs: 500,
    askTimeoutMs: 500,
  });

  const cases = [
    ['assistant_ask', { text: '你好' }, /家庭助手没在运行/],
    ['assistant_say', { action: 'speak', text: '你好' }, /家庭助手没在运行/],
    ['assistant_snapshot', { kind: 'raw' }, /家庭助手没在运行/],
    ['assistant_status', {}, /家庭助手没在运行/],
    ['assistant_history', { action: 'show' }, /家庭助手没在运行/],
    ['assistant_services', { action: 'state' }, /启动器没在跑/],
  ];

  for (const [name, args, expected] of cases) {
    const result = await tools.get(name).execute(args, {});
    assertChineseToolError(result, name);
    assert.match(result.error, expected, `${name} 的报错应符合预期中文原因`);
    assert.match(result.error, /启动助手\.bat/, `${name} 的报错应说明下一步`);
  }
  fake.disposeAll();
});

test('AC-3：上游全部 500 时，6 个工具都返回中文且不泄露英文堆栈', async () => {
  controllerMode = 'all500';
  launcherMode = 'all500';
  const { fake, tools } = loadPlugin();
  const cases = [
    ['assistant_ask', { text: '你好' }, /模拟上游故障/],
    ['assistant_say', { action: 'speak', text: '你好' }, /模拟上游故障/],
    ['assistant_snapshot', { kind: 'raw' }, /摄像头\/CV 服务没在跑|模拟上游故障/],
    ['assistant_status', {}, /模拟上游故障/],
    ['assistant_history', { action: 'show' }, /模拟上游故障/],
    ['assistant_services', { action: 'state' }, /模拟上游故障/],
  ];

  for (const [name, args, expected] of cases) {
    const result = await tools.get(name).execute(args, {});
    assertChineseToolError(result, name);
    assert.match(result.error, expected, `${name} 的报错应符合预期中文原因`);
  }
  fake.disposeAll();
});