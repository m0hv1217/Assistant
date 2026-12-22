import { mkdir, writeFile } from 'node:fs/promises';
import { homedir } from 'node:os';
import { join, resolve } from 'node:path';

export const name = 'dsh-plugin-assistant';
export const inject = ['tools'];

const DEFAULT_BASE_URL = 'http://127.0.0.1:8095';
const DEFAULT_LAUNCHER_URL = 'http://127.0.0.1:8090';
const DEFAULT_TIMEOUT_MS = 30000;
const DEFAULT_ASK_TIMEOUT_MS = 180000;
const SNAPSHOT_KINDS = ['raw', 'pose', 'skeleton', 'objects', 'faces', 'hands'];

class BridgeError extends Error {
  constructor(kind, message, details = {}) {
    super(message);
    this.name = 'BridgeError';
    this.kind = kind;
    this.status = details.status;
    this.body = details.body;
    this.upstreamError = details.upstreamError;
    this.url = details.url;
  }
}

function isRecord(value) {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

function truncateString(value, maxChars) {
  const text = typeof value === 'string' ? value : String(value ?? '');
  return text.length > maxChars ? text.slice(0, maxChars) : text;
}

function parseJsonOrUndefined(text) {
  if (typeof text !== 'string' || text.trim() === '') return undefined;
  try {
    return JSON.parse(text);
  } catch {
    return undefined;
  }
}

function upstreamErrorFrom(body) {
  if (isRecord(body) && typeof body.error === 'string' && body.error.trim()) {
    return body.error.trim();
  }
  return '';
}

function failureFromBody(body, fallback) {
  return { ok: false, error: upstreamErrorFrom(body) || fallback };
}

function portOf(url) {
  try {
    const parsed = new URL(url);
    if (parsed.port) return parsed.port;
    return parsed.protocol === 'https:' ? '443' : '80';
  } catch {
    return '';
  }
}

function secondsLabel(ms) {
  const seconds = ms / 1000;
  if (Number.isInteger(seconds)) return String(seconds);
  return String(Math.round(seconds * 100) / 100);
}

function controllerDownMessage(url) {
  let target = url;
  try {
    target = new URL(url).origin;
  } catch {
    // Keep the raw address if it cannot be parsed.
  }
  return `家庭助手没在运行（${target} 连不上）。可以先双击「启动助手.bat」把启动器开起来，再调用 assistant_services 的 action=start。`;
}

function launcherDownMessage(url) {
  const port = portOf(url);
  const where = port ? `${port} 连不上` : `${url} 连不上`;
  return `启动器没在跑（${where}）。双击「启动助手.bat」可以把它打开。`;
}

function timeoutMessage(timeoutMs) {
  return `家庭助手超过 ${secondsLabel(timeoutMs)} 秒没回应（可能正在跑大模型）。`;
}

function normalizeLoopbackUrl(value, fallback, field) {
  if (value !== undefined && value !== null && typeof value !== 'string') {
    throw new Error(`配置错误：${field} 必须是字符串。`);
  }
  const trimmed = typeof value === 'string' ? value.trim() : '';
  const input = trimmed || fallback;
  let parsed;
  try {
    parsed = new URL(input);
  } catch {
    throw new Error(`配置错误：${field} 不是合法的网址（${input}）。`);
  }
  if (parsed.protocol !== 'http:') {
    throw new Error(`配置错误：${field} 只支持本机 http:// 地址。`);
  }
  const host = parsed.hostname.toLowerCase();
  if (host !== '127.0.0.1' && host !== 'localhost') {
    throw new Error(`配置错误：${field} 只允许连接本机 127.0.0.1 或 localhost。`);
  }
  return input.replace(/\/+$/, '');
}

function positiveNumber(value, fallback) {
  if (value === undefined || value === null || value === '') return fallback;
  const number = typeof value === 'number' ? value : Number(value);
  return Number.isFinite(number) && number > 0 ? number : fallback;
}

function defaultSnapshotDir() {
  const home = process.env.DSH_HOME && process.env.DSH_HOME.trim()
    ? process.env.DSH_HOME.trim()
    : join(homedir(), '.dsh');
  return resolve(home, 'data', 'dsh-assistant', 'screenshots');
}

function resolveConfig(config = {}) {
  if (!isRecord(config)) {
    throw new TypeError('dsh-plugin-assistant 配置必须是一个对象。');
  }
  const baseUrl = normalizeLoopbackUrl(config.baseUrl, DEFAULT_BASE_URL, 'baseUrl');
  const launcherUrl = normalizeLoopbackUrl(config.launcherUrl, DEFAULT_LAUNCHER_URL, 'launcherUrl');
  const timeoutMs = positiveNumber(config.timeoutMs, DEFAULT_TIMEOUT_MS);
  const askTimeoutMs = positiveNumber(config.askTimeoutMs, DEFAULT_ASK_TIMEOUT_MS);
  const snapshotDir = typeof config.snapshotDir === 'string' && config.snapshotDir.trim()
    ? resolve(config.snapshotDir.trim())
    : defaultSnapshotDir();
  return { baseUrl, launcherUrl, timeoutMs, askTimeoutMs, snapshotDir };
}

function endpointUrl(baseUrl, path) {
  return `${baseUrl}${path}`;
}

function createRequestSignal(timeoutMs, externalSignal) {
  const controller = new AbortController();
  let timedOut = false;
  const timer = setTimeout(() => {
    timedOut = true;
    controller.abort();
  }, timeoutMs);
  const onExternalAbort = () => controller.abort();
  if (externalSignal) {
    if (externalSignal.aborted) {
      controller.abort();
    } else if (typeof externalSignal.addEventListener === 'function') {
      externalSignal.addEventListener('abort', onExternalAbort, { once: true });
    }
  }
  return {
    signal: controller.signal,
    didTimeout: () => timedOut,
    cleanup() {
      clearTimeout(timer);
      if (externalSignal && typeof externalSignal.removeEventListener === 'function') {
        externalSignal.removeEventListener('abort', onExternalAbort);
      }
    },
  };
}

function convertFetchError(error, requestSignal, url, service, timeoutMs) {
  if (requestSignal.didTimeout()) {
    return new BridgeError('timeout', timeoutMessage(timeoutMs), { url });
  }
  if (error && (error.name === 'AbortError' || error.code === 'ABORT_ERR')) {
    return new BridgeError('aborted', '请求已取消。', { url });
  }
  const message = service === 'launcher' ? launcherDownMessage(url) : controllerDownMessage(url);
  return new BridgeError('network', message, { url });
}

async function fetchJson(url, options = {}) {
  const {
    method = 'GET',
    body,
    timeoutMs = DEFAULT_TIMEOUT_MS,
    signal: externalSignal,
    service = 'controller',
  } = options;
  const requestSignal = createRequestSignal(timeoutMs, externalSignal);
  try {
    const init = {
      method,
      signal: requestSignal.signal,
      redirect: 'manual',
      headers: { Accept: 'application/json' },
    };
    if (body !== undefined) {
      init.headers['Content-Type'] = 'application/json; charset=utf-8';
      init.body = JSON.stringify(body);
    }

    let response;
    try {
      response = await fetch(url, init);
    } catch (error) {
      throw convertFetchError(error, requestSignal, url, service, timeoutMs);
    }

    let text;
    try {
      text = await response.text();
    } catch (error) {
      throw convertFetchError(error, requestSignal, url, service, timeoutMs);
    }

    const parsed = parseJsonOrUndefined(text);
    if (!response.ok) {
      const upstream = upstreamErrorFrom(parsed);
      const message = upstream ? `家庭助手返回：${upstream}` : `家庭助手返回：HTTP ${response.status}`;
      throw new BridgeError('http', message, {
        url,
        status: response.status,
        body: parsed,
        upstreamError: upstream,
      });
    }
    if (parsed === undefined) {
      if (text.trim() === '') return { status: response.status, body: {}, text };
      throw new BridgeError('bad_json', `家庭助手返回了无法解析的内容（HTTP ${response.status}）。`, {
        url,
        status: response.status,
      });
    }
    return { status: response.status, body: parsed, text };
  } finally {
    requestSignal.cleanup();
  }
}

async function fetchBytes(url, options = {}) {
  const {
    timeoutMs = DEFAULT_TIMEOUT_MS,
    signal: externalSignal,
    service = 'controller',
  } = options;
  const requestSignal = createRequestSignal(timeoutMs, externalSignal);
  try {
    let response;
    try {
      response = await fetch(url, {
        method: 'GET',
        signal: requestSignal.signal,
        redirect: 'manual',
        headers: { Accept: 'image/jpeg, */*' },
      });
    } catch (error) {
      throw convertFetchError(error, requestSignal, url, service, timeoutMs);
    }

    if (!response.ok) {
      try {
        await response.arrayBuffer();
      } catch {
        // Ignore body drain failures; the status is what matters here.
      }
      throw new BridgeError(
        'http',
        '摄像头/CV 服务没在跑（或这个画面类型不支持）。请先启动 CV 服务，或换一个画面类型再试。',
        { url, status: response.status },
      );
    }

    let arrayBuffer;
    try {
      arrayBuffer = await response.arrayBuffer();
    } catch (error) {
      throw convertFetchError(error, requestSignal, url, service, timeoutMs);
    }
    return { status: response.status, bytes: Buffer.from(arrayBuffer) };
  } finally {
    requestSignal.cleanup();
  }
}

function formatBridgeError(error) {
  if (error instanceof BridgeError) return error.message;
  return '家庭助手工具执行失败，请稍后再试。';
}

async function safeFetchJson(url, options) {
  try {
    const response = await fetchJson(url, options);
    return { ok: true, status: response.status, body: response.body };
  } catch (error) {
    if (error instanceof BridgeError) {
      return {
        ok: false,
        status: error.status,
        body: error.body,
        upstreamError: error.upstreamError,
        error: error.message,
      };
    }
    return { ok: false, error: '家庭助手工具执行失败，请稍后再试。' };
  }
}

function blockFromSafeResult(result, { allowMissingOk = false } = {}) {
  if (!result.ok) return { ok: false, error: result.error };
  const body = result.body;
  if (!isRecord(body)) {
    if (body === undefined || body === null) return { ok: true };
    return { ok: true, value: body };
  }
  if (body.ok === false) {
    return {
      ...body,
      ok: false,
      error: upstreamErrorFrom(body) || '家庭助手返回失败，请稍后再试。',
    };
  }
  if (!allowMissingOk && body.ok !== true) {
    return { ok: false, error: '家庭助手返回格式不对（缺少 ok:true）。' };
  }
  return body;
}

function shrinkValue(value, limits, depth = 0) {
  const { maxString, maxItems, maxDepth, maxKeys } = limits;
  if (typeof value === 'string') return truncateString(value, maxString);
  if (value === null || typeof value === 'number' || typeof value === 'boolean') return value;
  if (depth >= maxDepth) {
    if (Array.isArray(value)) return value.length > 0 ? ['…'] : [];
    if (isRecord(value)) return '[已截断]';
    return truncateString(value, maxString);
  }
  if (Array.isArray(value)) {
    const out = value.slice(0, maxItems).map((item) => shrinkValue(item, limits, depth + 1));
    if (value.length > maxItems) out.push('…');
    return out;
  }
  if (isRecord(value)) {
    const entries = Object.entries(value);
    const out = {};
    for (const [key, item] of entries.slice(0, maxKeys)) {
      out[key] = shrinkValue(item, limits, depth + 1);
    }
    if (entries.length > maxKeys) out['…'] = `还有 ${entries.length - maxKeys} 项`;
    return out;
  }
  return truncateString(value, maxString);
}

function jsonBytes(value) {
  return Buffer.byteLength(JSON.stringify(value), 'utf8');
}

function fitJsonBytes(value, maxBytes = 3800) {
  if (jsonBytes(value) <= maxBytes) return value;
  const levels = [
    { maxString: 200, maxItems: 20, maxDepth: 5, maxKeys: 40 },
    { maxString: 120, maxItems: 20, maxDepth: 5, maxKeys: 40 },
    { maxString: 80, maxItems: 20, maxDepth: 5, maxKeys: 40 },
    { maxString: 50, maxItems: 20, maxDepth: 4, maxKeys: 30 },
    { maxString: 35, maxItems: 20, maxDepth: 4, maxKeys: 24 },
    { maxString: 30, maxItems: 10, maxDepth: 4, maxKeys: 20 },
    { maxString: 20, maxItems: 5, maxDepth: 3, maxKeys: 16 },
    { maxString: 16, maxItems: 2, maxDepth: 3, maxKeys: 12 },
    { maxString: 12, maxItems: 1, maxDepth: 2, maxKeys: 8 },
  ];
  let candidate = value;
  for (const limits of levels) {
    candidate = shrinkValue(value, limits);
    if (jsonBytes(candidate) <= maxBytes) return candidate;
  }
  if (isRecord(candidate)) {
    const out = {};
    for (const [key, item] of Object.entries(candidate)) {
      out[key] = typeof item === 'object' && item !== null ? '[内容较多，已截断]' : truncateString(item, 40);
      if (jsonBytes(out) > maxBytes) {
        delete out[key];
        break;
      }
    }
    return out;
  }
  if (Array.isArray(candidate)) {
    return candidate.length > 0 ? [truncateString(candidate[0], 60)] : [];
  }
  return truncateString(candidate, 200);
}

function fitAskResult(result, maxBytes = 3800) {
  if (jsonBytes(result) <= maxBytes) return result;
  const copy = { ...result };
  const reply = typeof copy.reply === 'string' ? copy.reply : String(copy.reply ?? '');
  const suffix = '\n…（回复较长，已截断）';
  let low = 0;
  let high = reply.length;
  while (low < high) {
    const mid = Math.ceil((low + high) / 2);
    const candidate = { ...copy, reply: reply.slice(0, mid) + suffix };
    if (jsonBytes(candidate) <= maxBytes) low = mid;
    else high = mid - 1;
  }
  copy.reply = low > 0 ? reply.slice(0, low) + suffix : suffix;
  return copy;
}

function summarizeServices(body) {
  if (!isRecord(body)) return fitJsonBytes(body, 700);
  const items = Array.isArray(body.items)
    ? body.items.slice(0, 10).map((item) => {
        if (!isRecord(item)) return truncateString(item, 80);
        const out = {};
        for (const key of ['key', 'name', 'port', 'enabled', 'up']) {
          if (Object.hasOwn(item, key)) out[key] = item[key];
        }
        return out;
      })
    : [];
  const summary = {
    ok: body.ok,
    ready: body.ready,
    running: body.running,
    items,
  };
  return fitJsonBytes(summary, 800);
}

function makeOutput() {
  return {
    schema: { type: 'object' },
    render(_args, value) {
      return [{ type: 'text', text: JSON.stringify(value, null, 2) }];
    },
  };
}

function createToolDefinitions(runtime) {
  const { baseUrl, launcherUrl, timeoutMs, askTimeoutMs, snapshotDir } = runtime;

  return [
    {
      name: 'assistant_ask',
      description: '让家庭助手处理一句话：走完整 LLM 对话链路并返回回复，回复还会被助手用语音播报。适合让家庭助手回答问题或处理对话请求；只想查看状态、历史、摄像头或启停服务时不要用 assistant_ask。',
      parameters: {
        type: 'object',
        properties: {
          text: { type: 'string', description: '要发给家庭助手的话，1–500 字。' },
        },
        required: ['text'],
      },
      output: makeOutput(),
      async execute(args, exec) {
        try {
          const text = typeof args?.text === 'string' ? args.text.trim() : '';
          const length = Array.from(text).length;
          if (length < 1 || length > 500) {
            return { ok: false, error: 'text 需要是 1–500 字的非空字符串。' };
          }
          const response = await fetchJson(endpointUrl(baseUrl, '/api/chat'), {
            method: 'POST',
            body: { text },
            timeoutMs: askTimeoutMs,
            signal: exec?.signal,
            service: 'controller',
          });
          const body = response.body;
          if (!isRecord(body) || body.ok !== true) {
            if (isRecord(body) && body.ok === false) {
              return failureFromBody(body, '家庭助手没能处理这句话，请稍后再试。');
            }
            return { ok: false, error: '家庭助手返回格式不对，请稍后再试。' };
          }
          return fitAskResult({
            ok: true,
            reply: typeof body.text === 'string' ? body.text : String(body.text ?? ''),
            elapsed_s: typeof body.elapsed === 'number' ? body.elapsed : null,
            vision: Boolean(body.vision),
            note: '回复会被助手念出来（TTS）',
          });
        } catch (error) {
          return { ok: false, error: formatBridgeError(error) };
        }
      },
    },

    {
      name: 'assistant_say',
      description: '让家庭助手说话或管理提醒：action=speak 立即语音播报 text（助手正在说话时会忙），action=notice 保存一条文字提醒，action=notices 读取提醒列表。只想和助手正常对话请用 assistant_ask；只想查状态别用本工具。',
      parameters: {
        type: 'object',
        properties: {
          action: {
            type: 'string',
            enum: ['speak', 'notice', 'notices'],
            description: 'speak=语音播报；notice=保存提醒；notices=读取提醒列表。',
          },
          text: {
            type: 'string',
            description: 'speak 或 notice 时必填，最多 200 字；notices 时忽略。',
          },
        },
        required: ['action'],
      },
      output: makeOutput(),
      async execute(args, exec) {
        try {
          const action = args?.action;
          if (action === 'speak' || action === 'notice') {
            const text = typeof args?.text === 'string' ? args.text.trim() : '';
            const length = Array.from(text).length;
            if (length < 1) {
              return { ok: false, error: 'action 为 speak 或 notice 时必须提供非空 text。' };
            }
            if (length > 200) {
              return { ok: false, error: 'text 不能超过 200 字。' };
            }

            if (action === 'speak') {
              try {
                const response = await fetchJson(endpointUrl(baseUrl, '/api/speak'), {
                  method: 'POST',
                  body: { text },
                  timeoutMs,
                  signal: exec?.signal,
                  service: 'controller',
                });
                const body = response.body;
                if (isRecord(body) && body.ok === true) {
                  return {
                    ok: true,
                    sentences: typeof body.sentences === 'number' ? body.sentences : 0,
                  };
                }
                if (isRecord(body) && body.busy === true) {
                  return { ok: false, error: '助手正在说话/播报，稍后再试' };
                }
                if (isRecord(body) && body.ok === false) {
                  return failureFromBody(body, '语音播报失败，请稍后再试。');
                }
                return { ok: false, error: '家庭助手返回格式不对，请稍后再试。' };
              } catch (error) {
                if (error instanceof BridgeError && error.status === 409) {
                  return { ok: false, error: '助手正在说话/播报，稍后再试' };
                }
                if (error instanceof BridgeError && error.status === 503) {
                  return {
                    ok: false,
                    error: error.upstreamError ? `家庭助手返回：${error.upstreamError}` : error.message,
                  };
                }
                return { ok: false, error: formatBridgeError(error) };
              }
            }

            const response = await fetchJson(endpointUrl(baseUrl, '/api/notice'), {
              method: 'POST',
              body: { text },
              timeoutMs,
              signal: exec?.signal,
              service: 'controller',
            });
            const body = response.body;
            if (isRecord(body) && body.ok === true) {
              return { ok: true, id: body.id ?? null };
            }
            if (isRecord(body) && body.ok === false) {
              return failureFromBody(body, '提醒没存上，请稍后再试。');
            }
            return { ok: false, error: '家庭助手返回格式不对，请稍后再试。' };
          }

          if (action === 'notices') {
            const response = await fetchJson(endpointUrl(baseUrl, '/api/notices?after=0'), {
              method: 'GET',
              timeoutMs,
              signal: exec?.signal,
              service: 'controller',
            });
            const body = response.body;
            if (!isRecord(body) || body.ok !== true) {
              if (isRecord(body) && body.ok === false) {
                return failureFromBody(body, '读取提醒失败，请稍后再试。');
              }
              return { ok: false, error: '家庭助手返回格式不对，请稍后再试。' };
            }
            const rawNotices = Array.isArray(body.notices) ? body.notices : [];
            const notices = rawNotices.slice(0, 20).map((item) => {
              if (!isRecord(item)) return { text: truncateString(item, 200) };
              const out = {};
              for (const key of ['id', 'ts', 'text', 'source']) {
                if (!Object.hasOwn(item, key)) continue;
                out[key] = key === 'text' ? truncateString(item[key], 200)
                  : key === 'source' ? truncateString(item[key], 80)
                    : item[key];
              }
              return out;
            });
            return fitJsonBytes({ ok: true, latest_id: body.latest_id ?? null, notices }, 3500);
          }

          return { ok: false, error: 'action 必须是 speak、notice 或 notices。' };
        } catch (error) {
          return { ok: false, error: formatBridgeError(error) };
        }
      },
    },

    {
      name: 'assistant_snapshot',
      description: '抓取家庭助手摄像头/CV 的一帧并保存成 jpg，返回文件路径和可直接粘贴的 Markdown。适合用户要看画面时使用；不需要画面或 CV 没开时不要用。kind 默认 raw，可选 pose、skeleton、objects、faces、hands。',
      parameters: {
        type: 'object',
        properties: {
          kind: {
            type: 'string',
            enum: SNAPSHOT_KINDS,
            default: 'raw',
            description: '画面类型，默认 raw。',
          },
        },
        required: [],
      },
      output: makeOutput(),
      async execute(args, exec) {
        try {
          const rawKind = args?.kind;
          const kind = rawKind === undefined || rawKind === null || rawKind === '' ? 'raw' : rawKind;
          if (typeof kind !== 'string' || !SNAPSHOT_KINDS.includes(kind)) {
            return { ok: false, error: 'kind 必须是 raw、pose、skeleton、objects、faces、hands 之一。' };
          }

          let result;
          try {
            result = await fetchBytes(endpointUrl(baseUrl, `/api/cv/snapshot/${kind}`), {
              timeoutMs,
              signal: exec?.signal,
              service: 'controller',
            });
          } catch (error) {
            return { ok: false, error: formatBridgeError(error) };
          }
          if (result.bytes.length === 0) {
            return { ok: false, error: '摄像头/CV 服务返回了空画面，请稍后再试。' };
          }

          await mkdir(snapshotDir, { recursive: true });
          const stamp = new Date().toISOString().replace(/[:.]/g, '-');
          const filePath = join(snapshotDir, `snapshot-${stamp}-${kind}.jpg`);
          await writeFile(filePath, result.bytes);
          return {
            ok: true,
            path: filePath,
            bytes: result.bytes.length,
            markdown: `![助手画面](${filePath})`,
          };
        } catch (error) {
          if (error instanceof BridgeError) return { ok: false, error: error.message };
          return { ok: false, error: `保存截图失败（${snapshotDir} 写不进去）。请检查目录权限后重试。` };
        }
      },
    },

    {
      name: 'assistant_status',
      description: '一次查看家庭助手整体状态：Controller 健康、配置、能力总览，以及启动器管理的各服务状态。只想确认助手在不在、模型/语音/摄像头是否可用时用它；不要用 assistant_ask 代替查状态。',
      parameters: {
        type: 'object',
        properties: {},
        required: [],
      },
      output: makeOutput(),
      async execute(_args, exec) {
        try {
          const controllerOptions = { timeoutMs, signal: exec?.signal, service: 'controller' };
          const [healthResult, configResult, capsResult, servicesResult] = await Promise.all([
            safeFetchJson(endpointUrl(baseUrl, '/health'), controllerOptions),
            safeFetchJson(endpointUrl(baseUrl, '/api/config'), controllerOptions),
            safeFetchJson(endpointUrl(baseUrl, '/api/solo/caps'), controllerOptions),
            safeFetchJson(endpointUrl(launcherUrl, '/api/services'), {
              timeoutMs,
              signal: exec?.signal,
              service: 'launcher',
            }),
          ]);

          const health = blockFromSafeResult(healthResult);
          const config = blockFromSafeResult(configResult, { allowMissingOk: true });
          const caps = blockFromSafeResult(capsResult);
          const services = blockFromSafeResult(servicesResult);
          const controllerUp = healthResult.ok && isRecord(healthResult.body) && healthResult.body.ok === true;
          const result = {
            ok: controllerUp,
            health: fitJsonBytes(health, 500),
            config: fitJsonBytes(config, 400),
            caps: fitJsonBytes(caps, 1200),
            services: fitJsonBytes(services, 700),
          };
          if (!controllerUp) {
            result.error = health.error
              || config.error
              || caps.error
              || '家庭助手没在运行，请先启动家庭助手后重试。';
          }
          return fitJsonBytes(result, 3800);
        } catch (error) {
          return { ok: false, error: formatBridgeError(error) };
        }
      },
    },

    {
      name: 'assistant_history',
      description: '查看或清空家庭助手当前对话上下文：action=show 返回轮数、消息数和最近 10 条记录；action=clear 开始新对话并清空上下文。默认 show。只想普通对话用 assistant_ask，不要用本工具清空不想丢的记录。',
      parameters: {
        type: 'object',
        properties: {
          action: {
            type: 'string',
            enum: ['show', 'clear'],
            default: 'show',
            description: 'show=查看历史；clear=清空上下文。默认 show。',
          },
        },
        required: [],
      },
      output: makeOutput(),
      async execute(args, exec) {
        try {
          const rawAction = args?.action;
          const action = rawAction === undefined || rawAction === null || rawAction === '' ? 'show' : rawAction;

          if (action === 'show') {
            const response = await fetchJson(endpointUrl(baseUrl, '/api/history'), {
              method: 'GET',
              timeoutMs,
              signal: exec?.signal,
              service: 'controller',
            });
            const body = response.body;
            if (!isRecord(body) || body.ok !== true) {
              if (isRecord(body) && body.ok === false) {
                return failureFromBody(body, '读取历史失败，请稍后再试。');
              }
              return { ok: false, error: '家庭助手返回格式不对，请稍后再试。' };
            }
            const rawItems = Array.isArray(body.items) ? body.items : [];
            const recent = rawItems.slice(-10).map((item) => {
              const source = isRecord(item) ? item : {};
              return {
                role: typeof source.role === 'string' ? source.role : '',
                content: truncateString(source.text, 200),
              };
            });
            return fitJsonBytes({
              ok: true,
              turns: body.turns ?? 0,
              messages: body.messages ?? rawItems.length,
              recent,
            }, 3500);
          }

          if (action === 'clear') {
            const response = await fetchJson(endpointUrl(baseUrl, '/api/chat/clear'), {
              method: 'POST',
              timeoutMs,
              signal: exec?.signal,
              service: 'controller',
            });
            const body = response.body;
            if (!isRecord(body) || body.ok !== true) {
              if (isRecord(body) && body.ok === false) {
                return failureFromBody(body, '清空历史失败，请稍后再试。');
              }
              return { ok: false, error: '家庭助手返回格式不对，请稍后再试。' };
            }
            return {
              ok: true,
              cleared: body.cleared ?? 0,
              cleared_messages: body.cleared_messages ?? 0,
            };
          }

          return { ok: false, error: 'action 必须是 show 或 clear。' };
        } catch (error) {
          return { ok: false, error: formatBridgeError(error) };
        }
      },
    },

    {
      name: 'assistant_services',
      description: '管理家庭助手的启动器服务：action=start 启动整套助手，action=stop 停止，action=state 查看启动器配置摘要和端口状态。用户要求启动/停止助手或排查服务时用；只查看 Controller 健康请用 assistant_status。',
      parameters: {
        type: 'object',
        properties: {
          action: {
            type: 'string',
            enum: ['state', 'start', 'stop'],
            description: 'state=查看状态；start=启动助手；stop=停止助手。',
          },
        },
        required: ['action'],
      },
      output: makeOutput(),
      async execute(args, exec) {
        try {
          const action = args?.action;

          if (action === 'state') {
            const options = { timeoutMs, signal: exec?.signal, service: 'launcher' };
            const [stateResult, servicesResult] = await Promise.all([
              safeFetchJson(endpointUrl(launcherUrl, '/api/state'), { method: 'GET', ...options }),
              safeFetchJson(endpointUrl(launcherUrl, '/api/services'), { method: 'GET', ...options }),
            ]);
            const stateBlock = blockFromSafeResult(stateResult);
            const servicesBlock = blockFromSafeResult(servicesResult);
            const failed = !stateResult.ok || !servicesResult.ok || stateBlock.ok === false || servicesBlock.ok === false;
            if (failed) {
              const error = stateBlock.error
                || servicesBlock.error
                || '启动器返回异常，请稍后再试。';
              const out = { ok: false, error };
              if (stateResult.ok) out.state = fitJsonBytes(stateBlock, 1600);
              if (servicesResult.ok) out.services = summarizeServices(servicesBlock);
              return fitJsonBytes(out, 3500);
            }
            return fitJsonBytes({
              ok: true,
              state: fitJsonBytes(stateBlock, 1800),
              services: summarizeServices(servicesBlock),
            }, 3500);
          }

          if (action === 'start') {
            let response;
            try {
              response = await fetchJson(endpointUrl(launcherUrl, '/api/start'), {
                method: 'POST',
                body: { dry_run: false },
                timeoutMs,
                signal: exec?.signal,
                service: 'launcher',
              });
            } catch (error) {
              return { ok: false, error: formatBridgeError(error) };
            }
            const body = response.body;
            if (!isRecord(body) || body.ok !== true) {
              if (isRecord(body) && body.ok === false) {
                return failureFromBody(body, '启动器没能启动家庭助手，请稍后再试。');
              }
              return { ok: false, error: '启动器返回格式不对，请稍后再试。' };
            }
            return {
              ok: true,
              pid: body.pid ?? null,
              cmd: truncateString(body.cmd, 300),
            };
          }

          if (action === 'stop') {
            let response;
            try {
              response = await fetchJson(endpointUrl(launcherUrl, '/api/stop'), {
                method: 'POST',
                timeoutMs,
                signal: exec?.signal,
                service: 'launcher',
              });
            } catch (error) {
              return { ok: false, error: formatBridgeError(error) };
            }
            const body = response.body;
            if (!isRecord(body) || body.ok !== true) {
              if (isRecord(body) && body.ok === false) {
                return failureFromBody(body, '启动器没能停止家庭助手，请稍后再试。');
              }
              return { ok: false, error: '启动器返回格式不对，请稍后再试。' };
            }
            return {
              ok: true,
              note: truncateString(body.note ?? '已发送停止请求', 200),
            };
          }

          return { ok: false, error: 'action 必须是 state、start 或 stop。' };
        } catch (error) {
          return { ok: false, error: formatBridgeError(error) };
        }
      },
    },
  ];
}

export function apply(ctx, config = {}) {
  const runtime = resolveConfig(config);
  const disposers = [];
  ctx.effect(() => {
    const definitions = createToolDefinitions(runtime);
    for (const definition of definitions) {
      disposers.push(ctx.tools.register(definition));
    }
    return () => {
      for (const dispose of disposers.splice(0)) {
        try {
          if (typeof dispose === 'function') dispose();
        } catch {
          // Disposal is best-effort while the plugin fiber is tearing down.
        }
      }
    };
  }, 'assistant-plugin: tools');
}