# -*- coding: utf-8 -*-
"""手机网关自测：真起假手机、真起网关、真跑白名单导出。

用法：python phone/selftest.py
退出码：0=全部通过，1=有失败项。
测试产物只写 .dsh-dev/qa/mu-selftest/，不污染 data/phone/。
"""
from __future__ import annotations

import base64
import json
import shutil
import socket
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from phone.brief import build_brief
from phone.client import MuClient
from phone.config import config_from_dict, load_config
from phone.gateway import PhoneGateway
from phone.ingest import IngestResult, PhoneIngestor, normalize_item
from phone.store import PhoneStore
from phone.whitelist import FACE_DIM, VOICE_DIM, build_whitelists

TEST_ROOT = ROOT / '.dsh-dev' / 'qa' / 'mu-selftest'
JPEG_1X1 = base64.b64decode(
    '/9j/4AAQSkZJRgABAQEAYABgAAD/2wBDAP//////////////////////////////////////////'
    '////////////////////////////////////////////////////2wBDAf//////////////////'
    '////////////////////////////////////////////////////////////wAARCAABAAEDASIA'
    'AhEBAxEB/8QAFQABAQAAAAAAAAAAAAAAAAAAAAX/xAAUEAEAAAAAAAAAAAAAAAAAAAAA/9oA'
    'DAMBAAIQAD//2Q=='
)


def wait_until(predicate, timeout: float = 6.0, interval: float = 0.05):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if predicate():
                return True
        except Exception:
            pass
        time.sleep(interval)
    return False


def http_get_json(url: str):
    with urllib.request.urlopen(url, timeout=4.0) as resp:
        return json.loads(resp.read().decode('utf-8'))


def http_get_text(url: str) -> str:
    with urllib.request.urlopen(url, timeout=4.0) as resp:
        return resp.read().decode('utf-8', errors='replace')


def http_post_json(url: str, payload, method: str = 'POST'):
    data = json.dumps(payload, ensure_ascii=False).encode('utf-8')
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={'Content-Type': 'application/json; charset=utf-8'})
    try:
        with urllib.request.urlopen(req, timeout=4.0) as resp:
            return resp.status, json.loads(resp.read().decode('utf-8'))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            obj = json.loads(body)
        except Exception:
            obj = {'raw': body}
        return exc.code, obj


class FakePhone:
    def __init__(self):
        self.code = '123456'
        self.token = 'fake-token'
        self.pair_count = 0
        self.pair_requests = []
        self.requests = []
        self.items = []
        self.lock = threading.Lock()
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), FakePhoneHandler)
        self.server.fake = self
        self.port = int(self.server.server_address[1])
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def start(self):
        self.thread.start()
        return self

    def stop(self):
        try:
            self.server.shutdown()
        except Exception:
            pass
        try:
            self.server.server_close()
        except Exception:
            pass

    def set_items(self, items):
        with self.lock:
            self.items = [dict(x) for x in items]

    def snapshot_items(self):
        with self.lock:
            return [dict(x) for x in self.items]

    def recent(self, since: int):
        items = self.snapshot_items()
        picked = [x for x in items if int(x.get('seq') or 0) > since]
        latest = int(items[-1].get('seq') or 0) if items else int(since)
        return latest, picked

    def record_request(self, path, query):
        copied = {k: list(v) for k, v in query.items()}
        with self.lock:
            self.requests.append((path, copied))

    def snapshot_requests(self):
        with self.lock:
            return [{'path': p, 'query': {k: list(v) for k, v in q.items()}}
                    for p, q in self.requests]

    def pair(self, body):
        with self.lock:
            self.pair_count += 1
            self.pair_requests.append(dict(body) if isinstance(body, dict) else {})
            ok = isinstance(body, dict) and str(body.get('code') or '') == self.code
            token = self.token
        return ok, token

class FakePhoneHandler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.0'

    def log_message(self, fmt, *args):
        return

    @property
    def fake(self) -> FakePhone:
        return self.server.fake  # type: ignore[attr-defined]

    def _send_json(self, status: int, obj):
        data = json.dumps(obj, ensure_ascii=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _authorized(self, query) -> bool:
        code = (query.get('code') or [''])[0]
        token = (query.get('token') or [''])[0]
        return bool((code and code == self.fake.code)
                    or (token and token == self.fake.token))

    def do_GET(self):
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        self.fake.record_request(parsed.path, query)
        if parsed.path == '/api/v1/hello':
            self._send_json(200, {
                'id': 'fake-node-1',
                'name': '假手机（自测）',
                'version': 1,
                'caps': {
                    'camera': {'canStream': True},
                    'stream': {'kind': 'mjpeg', 'available': True,
                               'pathStill': '/api/v1/live.jpg'},
                    'ai': {
                        'aiEnabled': True,
                        'captureMode': 'both',
                        'models': {'yolo': True, 'face': True, 'voiceprint': True},
                        'whitelist': {'faces': 1, 'voices': 1},
                        'provides': ['video', 'audio', 'personCount', 'faceCount',
                                     'faceName', 'speakerPrint', 'speakerName'],
                    },
                },
            })
            return
        if parsed.path in ('/api/v1/ai', '/api/v1/ai/recent', '/api/v1/live.jpg'):
            if not self._authorized(query):
                self._send_json(401, {'error': '配对码错误或缺失'})
                return
            if parsed.path == '/api/v1/ai':
                self._send_json(200, {
                    'summary': '画面里 1 个人、1 张脸',
                    'personCount': 1,
                    'faceCount': 1,
                    'faceName': '本人',
                    'speakerName': None,
                    'captureMode': 'both',
                    'aiEnabled': True,
                    'updatedAt': int(time.time() * 1000),
                })
                return
            if parsed.path == '/api/v1/ai/recent':
                try:
                    since = int((query.get('since') or ['0'])[0])
                except Exception:
                    since = 0
                latest, items = self.fake.recent(since)
                self._send_json(200, {'latest': latest, 'count': len(items),
                                      'items': items})
                return
            data = JPEG_1X1
            self.send_response(200)
            self.send_header('Content-Type', 'image/jpeg')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        self._send_json(404, {'error': '没有这个接口'})

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path == '/api/v1/pair':
            try:
                length = int(self.headers.get('Content-Length') or 0)
            except Exception:
                length = 0
            raw = self.rfile.read(length) if length > 0 else b''
            try:
                body = json.loads(raw.decode('utf-8-sig')) if raw else {}
            except Exception:
                body = {}
            ok, token = self.fake.pair(body)
            if ok:
                self._send_json(200, {'token': token})
            else:
                self._send_json(403, {'error': '配对码错误'})
            return
        self._send_json(404, {'error': '没有这个接口'})

def test_client(fake: FakePhone):
    fake.set_items([
        {'seq': 1, 'time': 1797000764514, 'kind': 'video',
         'fileName': 'Event_1.mp4', 'durationMs': 9000,
         'personCount': 1, 'faceCount': 1, 'faceName': '本人'},
        {'seq': 2, 'time': 1797000881924, 'kind': 'audio',
         'fileName': 'Event_2.m4a', 'durationMs': 3000,
         'speakerName': '陌生人'},
        {'seq': 3, 'time': 1797001041523, 'kind': 'video',
         'fileName': 'Event_x.mp4', 'durationMs': 9390,
         'personCount': 0, 'faceCount': 2, 'faceName': '本人'},
    ])
    client = MuClient('127.0.0.1', fake.port, code=fake.code, timeout=2.0)
    hello = client.hello()
    provides = (((hello.get('caps') or {}).get('ai') or {}).get('provides') or [])
    assert 'personCount' in provides and 'faceName' in provides and 'speakerName' in provides
    ai = client.ai()
    assert ai.get('faceName') == '本人' and ai.get('personCount') == 1
    recent0 = client.recent(0)
    assert int(recent0.get('latest')) == 3 and len(recent0.get('items') or []) == 3
    recent2 = client.recent(2)
    assert int(recent2.get('latest')) == 3
    assert [x.get('seq') for x in recent2.get('items') or []] == [3]
    jpg = client.live_jpg()
    assert jpg[:2] == b'\xff\xd8' and len(jpg) > 20


def test_pure_ingest(tmp: Path):
    store = PhoneStore(tmp / 'ingest')
    ingestor = PhoneIngestor(store, {'本人': 'administrator'})
    raw = {'seq': 9, 'time': 1797001041523, 'kind': 'video',
           'personCount': None, 'faceCount': None,
           'faceName': '本人', 'speakerName': '陌生人'}
    item = normalize_item(raw)
    assert item['personCount'] is None and item['faceCount'] is None
    first = ingestor.ingest_item(raw, source='test')
    second = ingestor.ingest_item(dict(raw), source='test')
    assert first.duplicate is False
    assert second.duplicate is True
    assert store.size() == 1
    saved = store.recent(1)[0]
    assert saved['faceName'] == 'administrator'
    assert saved['speakerName'] == '不认识的人'

    # 三种 body 形态都能入库（用不同 seq，避免去重挡住）
    assert len(ingestor.ingest_payload({'seq': 20, 'time': 1, 'kind': 'video'})) == 1
    assert len(ingestor.ingest_payload({'items': [{'seq': 21, 'time': 2}]})) == 1
    assert len(ingestor.ingest_payload([{'seq': 22, 'time': 3}])) == 1
    assert store.size() == 4


def test_brief_pure():
    from phone.brief import _map_name
    assert _map_name('陌生人') == '不认识的人'
    assert build_brief([]) == ''
    now = int(time.time() * 1000)
    events = [
        {'seq': 1, 'time': now - 20 * 60 * 1000, 'kind': 'video',
         'personCount': 0, 'faceCount': 2, 'faceName': 'administrator'},
        {'seq': 2, 'time': now - 18 * 60 * 1000, 'kind': 'video',
         'personCount': 0, 'faceCount': 2, 'faceName': 'administrator'},
        {'seq': 3, 'time': now - 5 * 60 * 1000, 'kind': 'audio',
         'speakerName': '不认识的人'},
        {'seq': 4, 'time': now - 4 * 60 * 1000, 'kind': 'video',
         'personCount': None, 'faceCount': None, 'faceName': '陌生人'},
    ]
    text = build_brief(events, window_hours=12, max_items=6)
    assert '相似度' not in text
    assert 'administrator' in text
    assert '没认出是谁' in text
    assert '陌生人' not in text
    assert '有声音但没听出是谁' in text
    assert '–' in text  # 两条同结论在 10 分钟内合并成区间
    # max_items 截断提示
    many = []
    base = now - 11 * 3600 * 1000
    for i in range(8):
        many.append({'seq': 100 + i, 'time': base + i * 3600 * 1000,
                     'kind': 'video', 'personCount': 1, 'faceCount': 0,
                     'faceName': ''})
    short = build_brief(many, window_hours=12, max_items=3)
    assert '另有 5 条更早的记录' in short


def test_context_builder():
    from Controller.context_builder import ContextBuilder
    builder = ContextBuilder()
    snapshot = {
        'present_persons': [],
        'speaker': None,
        'last_user_utterance': '今天有人来吗？',
    }
    baseline = builder._build_scene_description(dict(snapshot), vision=False,
                                                camera=True)
    empty = builder._build_scene_description(dict(snapshot, phone_brief=''),
                                             vision=False, camera=True)
    assert empty == baseline
    with_brief = builder._build_scene_description(
        dict(snapshot, phone_brief='今天 09:12–09:14 有人来过（认出：administrator）'),
        vision=False, camera=True)
    line = '- 家里（手机那边）：今天 09:12–09:14 有人来过（认出：administrator）'
    assert line in with_brief
    assert with_brief.count('- 家里（手机那边）：') == 1
    assert '相似度' not in with_brief
    # 电话参数默认不改变行为；显式打开时把手机快照放进 extra_urls
    from Controller.controller import Controller, ControllerConfig
    cfg_off = ControllerConfig(webui_enabled=False, tts_enabled=False, llm_enabled=False)
    ctrl_off = Controller(cfg_off)
    cap_off = ctrl_off._make_vision_capture()
    assert cap_off.extra_urls == []
    cfg_on = ControllerConfig(webui_enabled=False, tts_enabled=False, llm_enabled=False,
                              phone_vision=True,
                              phone_snapshot_url='http://127.0.0.1:9/snapshot.jpg')
    ctrl_on = Controller(cfg_on)
    cap_on = ctrl_on._make_vision_capture()
    assert cap_on.extra_urls == ['http://127.0.0.1:9/snapshot.jpg']

def test_gateway(tmp: Path, fake: FakePhone):
    fake.set_items([])
    cfg = config_from_dict({
        'enabled': True,
        'listen': '127.0.0.1',
        'port': 0,
        'push_port': 0,
        'phone': {'host': '127.0.0.1', 'port': fake.port,
                  'code': fake.code, 'token': ''},
        'poll_ai_sec': 0.1,
        'poll_recent_sec': 0.1,
        'discover': False,
        'context': {'window_hours': 12, 'max_items': 6},
    })
    gateway = PhoneGateway(cfg, data_dir=tmp / 'gateway',
                           listen_port=0, push_port=0)
    gateway.start()
    panel = f'http://127.0.0.1:{gateway.panel_port}'
    push = f'http://127.0.0.1:{gateway.push_listen_port}'
    try:
        assert wait_until(lambda: gateway.node_state().get('online'), timeout=6.0)
        # 面板与空 brief
        html = http_get_text(panel + '/')
        assert '手机' in html and '手机网关' in html
        brief0 = http_get_json(panel + '/brief')
        assert brief0.get('ok') is True and brief0.get('text') == ''

        sample = {
            'seq': 3, 'time': int(time.time() * 1000), 'kind': 'video',
            'fileName': 'Event_x.mp4', 'durationMs': 9390,
            'aiLabel': '画面静止 9%；人 0 个 0%；脸 2 张 · 认识：本人（0.70）',
            'personCount': 0, 'faceCount': 2, 'faceName': '本人',
        }
        status1, resp1 = http_post_json(push + '/ai', sample)
        assert status1 == 200 and resp1.get('ok') is True
        assert resp1.get('duplicate') is False
        assert wait_until(lambda: gateway.store.size() == 1, timeout=4.0)
        status2, resp2 = http_post_json(push + '/ai', sample)
        assert status2 == 200 and resp2.get('ok') is True
        assert resp2.get('duplicate') is True
        time.sleep(0.3)
        assert gateway.store.size() == 1, '重复 POST 必须只记一条'

        state1 = http_get_json(panel + '/state')
        assert len(state1.get('recent') or []) == 1
        assert state1['counters']['received_pushed'] == 2
        assert state1['counters']['duplicates'] >= 1
        assert state1['whitelist'] == {'faces': 0, 'voices': 0}
        brief1 = http_get_json(panel + '/brief')
        text1 = brief1.get('text') or ''
        assert '相似度' not in text1
        assert ('administrator' in text1) or ('本人' in text1), text1

        # 拉取两条新记录 -> 游标前进，state 计数正确
        fake.set_items([
            {'seq': 10, 'time': 1797002000000, 'kind': 'video',
             'fileName': 'Event_10.mp4', 'personCount': 1, 'faceCount': 1,
             'faceName': '本人'},
            {'seq': 11, 'time': 1797002060000, 'kind': 'audio',
             'fileName': 'Event_11.m4a', 'speakerName': '陌生人'},
        ])
        assert wait_until(lambda: gateway.store.size() == 3, timeout=6.0)
        state2 = http_get_json(panel + '/state')
        assert state2['counters']['pulled'] == 2, state2['counters']
        assert gateway.store.get_cursor() == 11

        # 手机重启，seq 归零：latest(2) < since(11) -> 游标归零重拉，新数据不能丢
        fake.set_items([
            {'seq': 1, 'time': 1797003000000, 'kind': 'video',
             'fileName': 'Event_new_1.mp4', 'personCount': 1, 'faceCount': 0},
            {'seq': 2, 'time': 1797003060000, 'kind': 'audio',
             'fileName': 'Event_new_2.m4a', 'speakerName': '陌生人'},
        ])
        assert wait_until(lambda: gateway.store.size() == 5, timeout=8.0), \
            f'重置后应有 5 条，实际 {gateway.store.size()}'
        assert gateway.store.get_cursor() == 2
        assert wait_until(lambda: any(
            x.get('fileName') == 'Event_new_1.mp4' for x in gateway.store.recent(20)
        ), timeout=2.0)
    finally:
        gateway.stop()


def test_status_link(tmp: Path, fake: FakePhone):
    """MU v2.2：/status 自动配置、自动配对、token 持久与优先、share:false 暂停。"""
    fake.code = '123456'
    fake.token = 'fake-token'
    with fake.lock:
        fake.pair_count = 0
        fake.pair_requests = []
        fake.requests = []
    fake.set_items([
        {'seq': 41, 'time': 1797004000000, 'kind': 'video',
         'fileName': 'Event_41.mp4', 'personCount': 1, 'faceCount': 1,
         'faceName': '本人'},
    ])
    data_dir = tmp / 'status-link'
    cfg = config_from_dict({
        'enabled': True,
        'listen': '127.0.0.1',
        'port': 0,
        'push_port': 0,
        'phone': {'host': '', 'port': 8899, 'code': '', 'token': ''},
        'poll_ai_sec': 0.1,
        'poll_recent_sec': 0.1,
        'discover': False,
        'context': {'window_hours': 12, 'max_items': 6},
    })
    gateway = PhoneGateway(cfg, data_dir=data_dir, listen_port=0, push_port=0)
    gateway.start()
    try:
        push = f'http://127.0.0.1:{gateway.push_listen_port}'
        panel = f'http://127.0.0.1:{gateway.panel_port}'

        # 1) share:true → 自动改地址 + 自动配对 + 写 phone_link.json
        http_code, resp = http_post_json(push + '/status', {
            't': 'mu-status', 'share': True, 'port': fake.port,
            'code': fake.code, 'id': 'fake-node-1', 'name': '假手机（自测）',
            'ts': int(time.time() * 1000),
        })
        assert http_code == 200 and resp.get('ok') is True, resp
        assert resp.get('share') is True and resp.get('paired') is True, resp
        assert resp.get('host') == '127.0.0.1', resp
        assert int(resp.get('port') or 0) == fake.port, resp
        assert fake.pair_count == 1, f'应自动配对 1 次，实际 {fake.pair_count}'

        # 2) 等 1-2 个轮询周期：拉取带 token=、不带 code=，state 在线且无需配对码
        assert wait_until(lambda: gateway.node_state().get('online'), timeout=6.0)
        assert wait_until(lambda: any(
            r['path'] == '/api/v1/ai/recent'
            and r['query'].get('token') == ['fake-token']
            for r in fake.snapshot_requests()
        ), timeout=6.0), fake.snapshot_requests()
        assert wait_until(lambda: gateway.store.get_cursor() == 41, timeout=4.0)
        state = http_get_json(panel + '/state')
        assert state['node']['online'] is True, state['node']
        assert state['node']['share_on'] is True, state['node']
        assert state['needs_code'] is False, state
        assert state['node']['host'] == '127.0.0.1', state['node']
        assert int(state['node']['port']) == fake.port, state['node']
        ai_reqs = [r for r in fake.snapshot_requests()
                   if r['path'] in ('/api/v1/ai', '/api/v1/ai/recent')]
        assert ai_reqs, '轮询没有发出 /api/v1/ai 请求'
        assert all('code' not in r['query'] for r in ai_reqs), ai_reqs
        assert all(r['query'].get('token') == ['fake-token'] for r in ai_reqs), ai_reqs

        link_path = data_dir / 'phone_link.json'
        assert link_path.is_file(), 'phone_link.json 没生成'
        link = json.loads(link_path.read_bytes().decode('utf-8'))
        assert link['host'] == '127.0.0.1' and int(link['port']) == fake.port, link
        assert link['code'] == fake.code and link['token'] == 'fake-token', link
    finally:
        gateway.stop()

    # 3) 重启网关（同一 data 目录、配置仍是空 host/code）：从 phone_link.json 恢复 token；
    #    手机换了配对码也不影响（token 仍有效），不需要再次配对。
    fake.code = '654321'
    with fake.lock:
        before_pair = fake.pair_count
        fake.requests = []
    gateway2 = PhoneGateway(cfg, data_dir=data_dir, listen_port=0, push_port=0)
    gateway2.start()
    try:
        push2 = f'http://127.0.0.1:{gateway2.push_listen_port}'
        panel2 = f'http://127.0.0.1:{gateway2.panel_port}'
        assert wait_until(lambda: gateway2.node_state().get('online'), timeout=6.0)
        assert wait_until(lambda: any(
            r['path'] == '/api/v1/ai'
            and r['query'].get('token') == ['fake-token']
            for r in fake.snapshot_requests()
        ), timeout=6.0), fake.snapshot_requests()
        assert fake.pair_count == before_pair,             f'重启后不应再配对：{before_pair} -> {fake.pair_count}'
        reqs2 = [r for r in fake.snapshot_requests()
                 if r['path'] in ('/api/v1/ai', '/api/v1/ai/recent')]
        assert reqs2 and all('code' not in r['query'] for r in reqs2), reqs2
        state2 = http_get_json(panel2 + '/state')
        assert state2['needs_code'] is False and state2['node']['online'] is True

        # 4) share:false → share_on=false、online=false、暂停后台拉取
        http_off, resp_off = http_post_json(push2 + '/status', {
            't': 'mu-status', 'share': False,
            'id': 'fake-node-1', 'ts': int(time.time() * 1000),
        })
        assert http_off == 200 and resp_off.get('ok') is True, resp_off
        state_off = http_get_json(panel2 + '/state')
        assert state_off['node']['share_on'] is False, state_off['node']
        assert state_off['node']['online'] is False, state_off['node']
        time.sleep(0.4)
        with fake.lock:
            fake.requests = []
        time.sleep(0.6)
        after_off = [r for r in fake.snapshot_requests()
                     if r['path'] in ('/api/v1/ai', '/api/v1/ai/recent')]
        assert after_off == [], f'共享关闭后还在拉取：{after_off}'

        # 5) 不是 mu-status 的负载被拒（400）
        http_bad, resp_bad = http_post_json(push2 + '/status', {'t': 'other'})
        assert http_bad == 400 and resp_bad.get('ok') is False, (http_bad, resp_bad)

        # 6) 再次 share:true 恢复；手机清了配对并换新码/新 token：
        #    旧 token 401 → 用新码自动重新配对一次 → 重试成功
        fake.code = '777777'
        fake.token = 'fake-token-2'
        with fake.lock:
            before_repair = fake.pair_count
            fake.requests = []
        http_on, resp_on = http_post_json(push2 + '/status', {
            't': 'mu-status', 'share': True, 'port': fake.port,
            'code': fake.code, 'id': 'fake-node-1', 'name': '假手机（自测）',
            'ts': int(time.time() * 1000),
        })
        assert http_on == 200 and resp_on.get('share') is True, resp_on
        state_on = http_get_json(panel2 + '/state')
        assert state_on['node']['share_on'] is True, state_on['node']
        assert wait_until(lambda: fake.pair_count == before_repair + 1, timeout=6.0),             f'401 后应重新配对 1 次：{before_repair} -> {fake.pair_count}'
        assert wait_until(lambda: any(
            r['path'] in ('/api/v1/ai', '/api/v1/ai/recent')
            and r['query'].get('token') == ['fake-token-2']
            for r in fake.snapshot_requests()
        ), timeout=6.0), fake.snapshot_requests()
        link2 = json.loads((data_dir / 'phone_link.json').read_bytes().decode('utf-8'))
        assert link2['token'] == 'fake-token-2', link2
    finally:
        gateway2.stop()
        fake.set_items([])


def _check_emb_file(path: Path, dim: int, expected_count: int):
    data = json.loads(path.read_bytes().decode('utf-8'))
    assert isinstance(data, list), f'{path.name} 顶层不是 list'
    assert len(data) == expected_count, f'{path.name} 人数 {len(data)} != {expected_count}'
    for i, item in enumerate(data):
        assert isinstance(item, dict) and set(item.keys()) == {'name', 'embedding'}
        assert isinstance(item['name'], str) and item['name']
        emb = item['embedding']
        assert isinstance(emb, list) and len(emb) == dim, \
            f'{path.name} 第 {i + 1} 条维度 {len(emb)} != {dim}'
        norm = sum(float(x) * float(x) for x in emb) ** 0.5
        assert 0.9999 <= norm <= 1.0001, \
            f'{path.name} 第 {i + 1} 条 L2={norm:.6f}'


class StubController:
    """假 Controller：同时接 /api/speak 与 /api/notice，可按模式造 ok / 409 busy / 500。"""

    def __init__(self):
        self.speak_mode = "ok"
        self.notice_mode = "ok"
        self.records = []
        self.lock = threading.Lock()
        self._notice_seq = 0
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), StubControllerHandler)
        self.server.stub = self
        self.port = int(self.server.server_address[1])
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def start(self):
        self.thread.start()
        return self

    def stop(self):
        try:
            self.server.shutdown()
        except Exception:
            pass
        try:
            self.server.server_close()
        except Exception:
            pass

    def reset(self):
        with self.lock:
            self.records = []
            self.speak_mode = "ok"
            self.notice_mode = "ok"

    def snapshot(self):
        with self.lock:
            return [dict(x) for x in self.records]

    def handle(self, path, body):
        with self.lock:
            self.records.append({"path": path, "body": body})
            speak_mode = self.speak_mode
            notice_mode = self.notice_mode
            nid = 0
            if path == "/api/notice" and notice_mode == "ok":
                self._notice_seq += 1
                nid = self._notice_seq
        if path == "/api/speak":
            if speak_mode == "busy":
                return 409, {"ok": False, "busy": True}
            if speak_mode == "fail":
                return 500, {"ok": False, "error": "假 Controller 故障"}
            return 200, {"ok": True, "sentences": 2}
        if path == "/api/notice":
            if notice_mode == "fail":
                return 500, {"ok": False, "error": "假 Controller 写不进去"}
            return 200, {"ok": True, "id": nid}
        return 404, {"ok": False, "error": "没有这个接口"}


class StubControllerHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, fmt, *args):
        return

    @property
    def stub(self) -> StubController:
        return self.server.stub  # type: ignore[attr-defined]

    def do_POST(self):
        parsed = urlparse(self.path)
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except Exception:
            length = 0
        raw = self.rfile.read(length) if length > 0 else b""
        try:
            body = json.loads(raw.decode("utf-8-sig")) if raw else {}
        except Exception:
            body = {}
        status, obj = self.stub.handle(parsed.path, body if isinstance(body, dict) else {})
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class _FakeResp:
    def __init__(self, status, obj):
        self.status = status
        self._data = json.dumps(obj, ensure_ascii=False).encode("utf-8")

    def read(self, n=-1):
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class _FakeOpener:
    """替换 urllib.request.urlopen：记录请求并按设定返回/抛错。"""

    def __init__(self):
        self.calls = []
        self.status = 200
        self.body = {"ok": True, "sentences": 2, "id": 7}
        self.raise_exc = None

    def __call__(self, req, timeout=None):
        body = {}
        if getattr(req, "data", None):
            try:
                body = json.loads(req.data.decode("utf-8"))
            except Exception:
                body = {}
        self.calls.append({"url": req.full_url, "body": body, "timeout": timeout})
        if self.raise_exc is not None:
            raise self.raise_exc
        return _FakeResp(self.status, self.body)


def _stranger_item(seq=1, faceCount=1, faceName="不认识的人", speakerName=None):
    return {"seq": seq, "time": seq * 1000, "kind": "video",
            "faceCount": faceCount, "faceName": faceName,
            "speakerName": speakerName, "personCount": None}


def _ing(seq=1, faceCount=1, faceName="不认识的人", speakerName=None, kind="video"):
    item = _stranger_item(seq=seq, faceCount=faceCount, faceName=faceName,
                          speakerName=speakerName)
    item["kind"] = kind
    return IngestResult(item=item, duplicate=False, accepted=True)


def test_stranger_pure(tmp: Path):
    from phone.config import STRANGER_DEFAULTS, validate_stranger_update
    from phone.stranger import StrangerAlerter, evaluate_trigger, in_quiet_window, FALLBACK_TEMPLATE

    # ---- AC-D1 配置默认 / 非法回默认 / to_public_dict ----
    cfg = config_from_dict({}, source_path=str(tmp / "stranger-not-used.json"))
    s = cfg.stranger
    assert s["mode"] == "off" and s["cooldown_sec"] == 60, s
    assert s["quiet_enabled"] is True and s["quiet_start"] == "23:00" and s["quiet_end"] == "07:00"
    assert s["stranger_voice"] is False and s["place"] == "客厅"
    assert s["controller_url"] == "http://127.0.0.1:8095"
    assert cfg.to_public_dict()["stranger"]["mode"] == "off"

    bad = config_from_dict({"stranger": {
        "mode": "loud", "cooldown_sec": "abc", "quiet_enabled": "maybe",
        "quiet_start": "25:99", "quiet_end": "7:5", "stranger_voice": "maybe",
        "place": "   ", "controller_url": "ftp://x",
    }}, source_path=str(tmp / "x.json")).stranger
    assert bad["mode"] == "off" and bad["cooldown_sec"] == 60, bad
    assert bad["quiet_enabled"] is True and bad["quiet_start"] == "23:00" and bad["quiet_end"] == "07:00"
    assert bad["stranger_voice"] is False and bad["place"] == "客厅"
    assert bad["controller_url"] == "http://127.0.0.1:8095"

    good = config_from_dict({"stranger": {
        "mode": "speak", "cooldown_sec": 12.5, "quiet_enabled": False,
        "quiet_start": "7:05", "quiet_end": "22:30", "stranger_voice": True,
        "place": " 书房 ", "controller_url": "http://127.0.0.1:9000/",
    }}, source_path=str(tmp / "x.json")).stranger
    assert good["mode"] == "speak" and good["cooldown_sec"] == 12.5, good
    assert good["quiet_enabled"] is False and good["quiet_start"] == "07:05"
    assert good["quiet_end"] == "22:30" and good["stranger_voice"] is True
    assert good["place"] == "书房" and good["controller_url"] == "http://127.0.0.1:9000"

    # ---- POST /stranger 的严格校验 ----
    for bad_patch in ({}, {"mode": "loud"}, {"mode": "notify", "cooldown_sec": -1},
                      {"mode": "notify", "quiet_start": "99:00"},
                      {"mode": "notify", "quiet_enabled": "yes"},
                      {"mode": "notify", "stranger_voice": 1},
                      {"mode": "notify", "place": ""},
                      {"mode": "notify", "controller_url": "http://127.0.0.1:1"},
                      {"mode": "notify", "unknown_key": 1}):
        try:
            validate_stranger_update(bad_patch, STRANGER_DEFAULTS)
            raise AssertionError(f"必须拒绝：{bad_patch}")
        except ValueError:
            pass
    try:
        validate_stranger_update({"mode": "notify", "controller_url": "http://127.0.0.1:1"},
                                 STRANGER_DEFAULTS)
        raise AssertionError("必须拒绝 controller_url")
    except ValueError as exc:
        assert "不支持的字段" in str(exc) and "controller_url" in str(exc), str(exc)
    merged = validate_stranger_update({"mode": "notify", "cooldown_sec": 5,
                                       "quiet_start": "23:30"}, STRANGER_DEFAULTS)
    assert merged["mode"] == "notify" and merged["cooldown_sec"] == 5
    assert merged["quiet_start"] == "23:30" and merged["place"] == "客厅"

    # ---- AC-D2 判定规则 ----
    assert evaluate_trigger({"faceCount": 1, "faceName": None}) == (True, "face_name_missing")
    assert evaluate_trigger({"faceCount": 2, "faceName": ""}) == (True, "face_name_missing")
    assert evaluate_trigger({"faceCount": 1, "faceName": "不认识的人"}) == (True, "face_name_unknown")
    assert evaluate_trigger({"faceCount": 1, "faceName": "张三"})[0] is False
    assert evaluate_trigger({"faceCount": 0, "faceName": "不认识的人"})[0] is False
    assert evaluate_trigger({"faceCount": None, "faceName": "不认识的人"})[0] is False
    assert evaluate_trigger({"faceCount": "1", "faceName": "不认识的人"})[0] is False
    assert evaluate_trigger({"faceCount": 0, "personCount": 3, "aiLabel": "有人"})[0] is False
    assert evaluate_trigger({"faceCount": 0, "speakerName": "不认识的人"}, stranger_voice=False)[0] is False
    assert evaluate_trigger({"faceCount": 0, "speakerName": "不认识的人"}, stranger_voice=True) == (True, "voice_unknown")
    assert evaluate_trigger({"faceCount": 1, "faceName": "不认识的人",
                             "speakerName": "不认识的人"}, stranger_voice=True) == (True, "face_name_unknown")

    # ---- AC-D3 安静时段（本机本地时间；含起点不含终点；跨零点；start==end 不静音）----
    def lts(h, m, sec=0):
        return time.mktime((2026, 12, 18, h, m, sec, 0, 0, -1))

    assert not in_quiet_window(lts(22, 59, 59), True, "23:00", "07:00")
    assert in_quiet_window(lts(23, 0, 0), True, "23:00", "07:00")
    assert in_quiet_window(lts(23, 1, 0), True, "23:00", "07:00")
    assert in_quiet_window(lts(0, 30, 0), True, "23:00", "07:00")
    assert in_quiet_window(lts(6, 59, 59), True, "23:00", "07:00")
    assert not in_quiet_window(lts(7, 0, 0), True, "23:00", "07:00")
    assert not in_quiet_window(lts(7, 1, 0), True, "23:00", "07:00")
    assert not in_quiet_window(lts(12, 59, 59), True, "13:00", "14:00")
    assert in_quiet_window(lts(13, 0, 0), True, "13:00", "14:00")
    assert in_quiet_window(lts(13, 59, 59), True, "13:00", "14:00")
    assert not in_quiet_window(lts(14, 0, 0), True, "13:00", "14:00")
    assert not in_quiet_window(lts(23, 30, 0), False, "23:00", "07:00")
    assert not in_quiet_window(lts(23, 30, 0), True, "00:00", "00:00")

    # ---- 模板轮换 / 占位 / 热读 / 缺失兜底 ----
    base = tmp / "stranger-pure"
    shutil.rmtree(base, ignore_errors=True)
    base.mkdir(parents=True, exist_ok=True)
    tpl = base / "stranger.md"
    tpl.write_bytes(("# 注释行\n\n提醒A：{place}来了人。\n提醒B：{place}请注意。\n").encode("utf-8"))
    opener = _FakeOpener()
    cfg_on = dict(STRANGER_DEFAULTS, mode="notify", controller_url="http://127.0.0.1:65530",
                  cooldown_sec=60, quiet_enabled=False, place="书房")
    al = StrangerAlerter(cfg_on, data_dir=base / "data", template_path=tpl, opener=opener)
    r1 = al.on_items([_ing(1)], now_fn=lambda: 1000.0)
    assert len(r1) == 1 and r1[0]["result"] == "notified", r1
    assert opener.calls[-1]["url"] == "http://127.0.0.1:65530/api/notice"
    assert opener.calls[-1]["body"] == {"text": "提醒A：书房来了人。", "source": "stranger"}
    assert opener.calls[-1]["timeout"] == 1.5
    r2 = al.on_items([_ing(2)], now_fn=lambda: 1060.0)
    assert r2[0]["text"] == "提醒B：书房请注意。", r2[0]
    r3 = al.on_items([_ing(3)], now_fn=lambda: 1120.0)
    assert r3[0]["text"] == "提醒A：书房来了人。", r3[0]
    tpl.write_bytes("新文案：{place}有陌生人。\n".encode("utf-8"))
    r4 = al.on_items([_ing(4)], now_fn=lambda: 1180.0)
    assert r4[0]["text"] == "新文案：书房有陌生人。", r4[0]
    al.template_path = base / "missing.md"
    r5 = al.on_items([_ing(5)], now_fn=lambda: 1240.0)
    assert r5[0]["text"] == FALLBACK_TEMPLATE.replace("{place}", "书房"), r5[0]
    # 仓库自带的模板必须是真的多行文案（不能把 \n 写成字面量）
    real_tpl = ROOT / "config" / "prompts" / "stranger.md"
    assert real_tpl.is_file(), real_tpl
    al_real = StrangerAlerter(dict(cfg_on, mode="notify", cooldown_sec=0),
                              data_dir=base / "data-real", opener=_FakeOpener())
    assert al_real.template_path == real_tpl
    r_real = al_real.on_items([_ing(80)], now_fn=lambda: 1500.0)
    assert "\\n" not in r_real[0]["text"] and "#" not in r_real[0]["text"], r_real[0]
    assert "书房" in r_real[0]["text"], r_real[0]

    # ---- 冷却 59.9 / 60.0 边界；handed_to_tts ----
    opener_s = _FakeOpener()
    opener_s.body = {"ok": True, "sentences": 2}
    al_s = StrangerAlerter(dict(cfg_on, mode="speak", cooldown_sec=60),
                           data_dir=base / "data-speak", template_path=tpl, opener=opener_s)
    rr = al_s.on_items([_ing(10)], now_fn=lambda: 2000.0)
    assert rr[0]["result"] == "handed_to_tts" and rr[0]["detail"] == "sentences=2", rr[0]
    assert opener_s.calls[-1]["url"].endswith("/api/speak")
    assert opener_s.calls[-1]["body"]["source"] == "stranger"
    rr = al_s.on_items([_ing(11)], now_fn=lambda: 2059.9)
    assert rr[0]["result"] == "skipped_cooldown", rr[0]
    rr = al_s.on_items([_ing(12)], now_fn=lambda: 2060.0)
    assert rr[0]["result"] == "handed_to_tts", rr[0]

    # ---- busy（409）不更新冷却基准 ----
    opener_b = _FakeOpener()
    opener_b.status = 409
    opener_b.body = {"ok": False, "busy": True}
    al_b = StrangerAlerter(dict(cfg_on, mode="speak"), data_dir=base / "data-busy",
                           template_path=tpl, opener=opener_b)
    rr = al_b.on_items([_ing(20)], now_fn=lambda: 3000.0)
    assert rr[0]["result"] == "skipped_busy", rr[0]
    opener_b.status = 200
    opener_b.body = {"ok": True, "sentences": 1}
    rr = al_b.on_items([_ing(21)], now_fn=lambda: 3001.0)
    assert rr[0]["result"] == "handed_to_tts", rr[0]

    # ---- failed 更新冷却基准 ----
    opener_f = _FakeOpener()
    opener_f.raise_exc = urllib.error.URLError("connection refused")
    al_f = StrangerAlerter(dict(cfg_on, mode="notify", cooldown_sec=60),
                           data_dir=base / "data-fail", template_path=tpl, opener=opener_f)
    rr = al_f.on_items([_ing(30)], now_fn=lambda: 4000.0)
    assert rr[0]["result"] == "failed" and "连不上 Controller" in rr[0]["detail"], rr[0]
    opener_f.raise_exc = None
    rr = al_f.on_items([_ing(31)], now_fn=lambda: 4059.9)
    assert rr[0]["result"] == "skipped_cooldown", rr[0]

    # ---- skipped_quiet 不更新冷却基准 ----
    opener_q = _FakeOpener()
    al_q = StrangerAlerter(dict(cfg_on, mode="notify", cooldown_sec=60, quiet_enabled=True,
                                quiet_start="23:00", quiet_end="23:01"),
                           data_dir=base / "data-quiet", template_path=tpl, opener=opener_q)
    rr = al_q.on_items([_ing(40)], now_fn=lambda: lts(23, 0, 30))
    assert rr[0]["result"] == "skipped_quiet", rr[0]
    rr = al_q.on_items([_ing(41)], now_fn=lambda: lts(23, 1, 0))
    assert rr[0]["result"] == "notified", rr[0]

    # ---- mode=off 什么都不做 ----
    off_dir = base / "data-off"
    opener_o = _FakeOpener()
    al_off = StrangerAlerter(dict(cfg_on, mode="off"), data_dir=off_dir,
                             template_path=tpl, opener=opener_o)
    assert al_off.on_items([_ing(50)], now_fn=lambda: 5000.0) == []
    assert opener_o.calls == []
    assert not (off_dir / "stranger_alerts.jsonl").exists()
    st_off = al_off.state()
    assert st_off["mode"] == "off" and st_off["recent_alerts"] == [] and st_off["last_alert"] is None

    # ---- 重复 / 未 accepted 不触发；多条目按规则各自算 ----
    opener_m = _FakeOpener()
    al_m = StrangerAlerter(dict(cfg_on, mode="notify", cooldown_sec=0),
                           data_dir=base / "data-multi", template_path=tpl, opener=opener_m)
    assert al_m.on_items([IngestResult(item=_ing(60).item, duplicate=True, accepted=False)]) == []
    assert al_m.on_items([IngestResult(item=_ing(61).item, duplicate=True, accepted=True)]) == []
    two = [_ing(62), _ing(63)]
    rr = al_m.on_items(two, now_fn=lambda: 6000.0)
    assert [x["result"] for x in rr] == ["notified", "notified"], rr
    assert len(opener_m.calls) == 2

    # ---- stranger_voice 开关 ----
    voice_item = _ing(70, faceCount=0, faceName=None, speakerName="不认识的人", kind="audio")
    al_v0 = StrangerAlerter(dict(cfg_on, mode="notify", stranger_voice=False),
                            data_dir=base / "data-v0", template_path=tpl, opener=_FakeOpener())
    assert al_v0.on_items([voice_item], now_fn=lambda: 7000.0) == []
    al_v1 = StrangerAlerter(dict(cfg_on, mode="notify", stranger_voice=True),
                            data_dir=base / "data-v1", template_path=tpl, opener=_FakeOpener())
    rr = al_v1.on_items([voice_item], now_fn=lambda: 7000.0)
    assert rr[0]["reason"] == "voice_unknown", rr[0]

    # ---- 审计字段 / recent 上限 20 / last_alert ----
    audit_path = base / "data" / "stranger_alerts.jsonl"
    lines = [json.loads(x) for x in audit_path.read_text(encoding="utf-8").splitlines() if x.strip()]
    assert lines, "审计文件应有记录"
    for rec in lines:
        assert set(rec.keys()) >= {"ts", "mode", "result", "reason", "text", "trigger", "detail"}, rec
        assert set(rec["trigger"].keys()) >= {"seq", "kind", "faceCount", "faceName", "speakerName", "personCount"}
    al_many = StrangerAlerter(dict(cfg_on, mode="notify", cooldown_sec=0),
                              data_dir=base / "data-many", template_path=tpl, opener=_FakeOpener())
    for i in range(25):
        al_many.on_items([_ing(100 + i)], now_fn=lambda i=i: 8000.0 + i)
    st_many = al_many.state()
    assert len(st_many["recent_alerts"]) == 20, len(st_many["recent_alerts"])
    assert st_many["last_alert"]["trigger"]["seq"] == 124
    assert st_many["cooldown"] == 0 and st_many["place"] == "书房"
    assert st_many["quiet"]["enabled"] is False
    print("    → 陌生人纯逻辑：配置/判定/安静时段/冷却/模板/审计 全部通过")


def test_stranger_gateway(tmp: Path, stub: StubController):
    import hashlib
    stub.reset()
    base = tmp / "stranger-gw"
    shutil.rmtree(base, ignore_errors=True)
    base.mkdir(parents=True, exist_ok=True)
    cfg_path = base / "phone.json"
    cfg_obj = {
        "enabled": True,
        "listen": "127.0.0.1",
        "port": 8099,
        "push_port": 8930,
        "phone": {"host": "", "port": 8899, "code": "", "token": ""},
        "poll_ai_sec": 0.1,
        "poll_recent_sec": 0.1,
        "discover": False,
        "vision": {"enabled": True, "prefer_phone": True},
        "context": {"window_hours": 12, "max_items": 6},
        "stranger": {
            "mode": "off",
            "cooldown_sec": 60,
            "quiet_enabled": False,
            "quiet_start": "23:00",
            "quiet_end": "07:00",
            "stranger_voice": False,
            "place": "客厅",
            "controller_url": f"http://127.0.0.1:{stub.port}",
        },
    }
    cfg_text = json.dumps(cfg_obj, ensure_ascii=False, indent=2).replace("\n", "\r\n")
    cfg_path.write_bytes(cfg_text.encode("utf-8"))
    orig_bytes = cfg_path.read_bytes()
    orig_sha = hashlib.sha256(orig_bytes).hexdigest()

    cfg = load_config(cfg_path)
    data_dir = base / "data"
    gw = PhoneGateway(cfg, data_dir=data_dir, listen_port=0, push_port=0)
    gw.start()
    panel = f"http://127.0.0.1:{gw.panel_port}"
    push = f"http://127.0.0.1:{gw.push_listen_port}"
    try:
        html = http_get_text(panel + "/")
        assert "陌生人提醒" in html and "只提醒" in html and "语音播报" in html
        st0 = http_get_json(panel + "/state")
        assert "stranger" in st0
        assert st0["stranger"]["mode"] == "off"
        assert st0["stranger"]["recent_alerts"] == []
        for key in ("ok", "ts", "node", "ai", "ai_fetched_at", "recent", "whitelist",
                    "counters", "last_error", "needs_code", "hint", "config"):
            assert key in st0, key

        # 默认 off：不发任何 Controller 请求、不写审计
        code, resp = http_post_json(push + "/ai", _stranger_item(seq=1))
        assert code == 200 and resp.get("ok") is True, (code, resp)
        time.sleep(0.25)
        assert stub.snapshot() == [], stub.snapshot()
        assert not (data_dir / "stranger_alerts.jsonl").exists()

        # 推送端口不认 /stranger；面板端口校验（偶发 WinError 10053 连接中止时重试 1 次）
        code, resp = None, None
        for _try in range(2):
            try:
                code, resp = http_post_json(push + "/stranger", {"mode": "notify"})
                break
            except (ConnectionAbortedError, ConnectionResetError, ConnectionError):
                if _try == 1:
                    raise
        assert code == 404, (code, resp)
        assert http_post_json(panel + "/stranger", {"mode": "bogus"})[0] == 400
        assert http_post_json(panel + "/stranger", {})[0] == 400
        assert http_post_json(panel + "/stranger", ["not", "object"])[0] == 400
        assert http_post_json(panel + "/stranger", {"mode": "notify", "quiet_start": "99:00"})[0] == 400
        # 白名单外字段（如 controller_url）必须 400，且不能改到内部配置
        code_uf, resp_uf = http_post_json(panel + "/stranger", {
            "mode": "notify", "controller_url": "http://127.0.0.1:1"})
        assert code_uf == 400 and resp_uf.get("ok") is False, (code_uf, resp_uf)
        assert "不支持的字段" in str(resp_uf.get("error")) and "controller_url" in str(resp_uf.get("error")), resp_uf
        assert gw.state()["stranger"]["controller_url"] == f"http://127.0.0.1:{stub.port}"

        # 切 speak：写回临时配置（保留其它键 / CRLF / 无结尾换行）并热生效
        code, resp = http_post_json(panel + "/stranger", {"mode": "speak"})
        assert code == 200 and resp.get("ok") is True, resp
        assert resp["stranger"]["mode"] == "speak"
        raw = cfg_path.read_bytes()
        assert b"\r\n" in raw and not raw.endswith(b"\n")
        saved = json.loads(raw.decode("utf-8"))
        assert saved["stranger"]["mode"] == "speak"
        assert saved["enabled"] is True and saved["phone"]["port"] == 8899
        assert saved["context"] == {"window_hours": 12, "max_items": 6}
        assert gw.state()["stranger"]["mode"] == "speak"
        assert gw._public_config()["port"] == 8099

        # speak 动作 → handed_to_tts
        code, resp = http_post_json(push + "/ai", _stranger_item(seq=2))
        assert code == 200
        time.sleep(0.25)
        recs = stub.snapshot()
        assert len(recs) == 1 and recs[0]["path"] == "/api/speak", recs
        assert recs[0]["body"] == {"text": "提醒：客厅有一位我不认识的人。", "source": "stranger"}, recs[0]
        st = http_get_json(panel + "/state")
        last = st["stranger"]["last_alert"]
        assert last["result"] == "handed_to_tts" and last["reason"] == "face_name_unknown", last
        assert last["trigger"]["seq"] == 2 and last["trigger"]["faceCount"] == 1
        assert last["trigger"]["faceName"] == "不认识的人"
        assert len(st["stranger"]["recent_alerts"]) == 1
        audit_path = data_dir / "stranger_alerts.jsonl"
        assert audit_path.is_file()
        audit = [json.loads(x) for x in audit_path.read_text(encoding="utf-8").splitlines() if x.strip()]
        assert len(audit) == 1 and audit[0]["result"] == "handed_to_tts"

        # 60 秒内再触发 → skipped_cooldown，不再调 Controller
        http_post_json(push + "/ai", _stranger_item(seq=3))
        time.sleep(0.25)
        assert len(stub.snapshot()) == 1
        st = http_get_json(panel + "/state")
        assert st["stranger"]["last_alert"]["result"] == "skipped_cooldown"
        audit = [json.loads(x) for x in audit_path.read_text(encoding="utf-8").splitlines() if x.strip()]
        assert [x["result"] for x in audit] == ["handed_to_tts", "skipped_cooldown"], audit

        # 切 notify + cooldown 0：保留其余字段
        code, resp = http_post_json(panel + "/stranger", {"mode": "notify", "cooldown_sec": 0})
        assert code == 200 and resp["stranger"]["mode"] == "notify"
        assert resp["stranger"]["cooldown"] == 0 and resp["stranger"]["place"] == "客厅"
        http_post_json(push + "/ai", {"seq": 4, "time": 4000, "kind": "video",
                                      "faceCount": 1, "faceName": ""})
        time.sleep(0.25)
        recs = stub.snapshot()
        assert recs[-1]["path"] == "/api/notice", recs
        assert recs[-1]["body"]["source"] == "stranger"
        st = http_get_json(panel + "/state")
        assert st["stranger"]["last_alert"]["result"] == "notified"
        assert st["stranger"]["last_alert"]["reason"] == "face_name_missing"

        # stranger_voice=false 不触发陌生声音；true 触发 voice_unknown
        before_calls = len(stub.snapshot())
        http_post_json(push + "/ai", {"seq": 5, "time": 5000, "kind": "audio",
                                      "faceCount": 0, "speakerName": "陌生人"})
        time.sleep(0.25)
        assert len(stub.snapshot()) == before_calls
        code, resp = http_post_json(panel + "/stranger", {"mode": "notify", "stranger_voice": True})
        assert code == 200 and resp["stranger"]["stranger_voice"] is True
        http_post_json(push + "/ai", {"seq": 6, "time": 6000, "kind": "audio",
                                      "faceCount": 0, "speakerName": "陌生人"})
        time.sleep(0.25)
        st = http_get_json(panel + "/state")
        assert st["stranger"]["last_alert"]["reason"] == "voice_unknown", st["stranger"]["last_alert"]

        # 一个 payload 多条各自按规则算（已认出名字的不算）
        before_calls = len(stub.snapshot())
        http_post_json(push + "/ai", {"items": [
            {"seq": 7, "time": 7000, "kind": "video", "faceCount": 1, "faceName": "陌生人"},
            {"seq": 8, "time": 8000, "kind": "video", "faceCount": 1, "faceName": "张三"},
            {"seq": 9, "time": 9000, "kind": "video", "faceCount": 1, "faceName": "陌生人"},
        ]})
        time.sleep(0.25)
        assert len(stub.snapshot()) == before_calls + 2, stub.snapshot()[before_calls:]

        # 安静时段：用当前本地分钟做静音窗 → skipped_quiet 且不调 Controller
        now = time.localtime()
        q_start = f"{now.tm_hour:02d}:{now.tm_min:02d}"
        end_min = (now.tm_hour * 60 + now.tm_min + 2) % 1440
        q_end = f"{end_min // 60:02d}:{end_min % 60:02d}"
        code, resp = http_post_json(panel + "/stranger", {"mode": "notify",
                                                          "quiet_enabled": True,
                                                          "quiet_start": q_start,
                                                          "quiet_end": q_end,
                                                          "cooldown_sec": 0})
        assert code == 200 and resp["stranger"]["quiet"]["now"] is True, resp
        before_calls = len(stub.snapshot())
        http_post_json(push + "/ai", _stranger_item(seq=10))
        time.sleep(0.25)
        assert len(stub.snapshot()) == before_calls
        st = http_get_json(panel + "/state")
        assert st["stranger"]["last_alert"]["result"] == "skipped_quiet"

        # Controller 回 500 → failed，不崩，网关其它接口照常
        http_post_json(panel + "/stranger", {"mode": "notify", "quiet_enabled": False,
                                             "cooldown_sec": 0})
        stub.notice_mode = "fail"
        http_post_json(push + "/ai", _stranger_item(seq=11))
        time.sleep(0.25)
        st = http_get_json(panel + "/state")
        assert st["stranger"]["last_alert"]["result"] == "failed", st["stranger"]["last_alert"]
        assert "假 Controller" in st["stranger"]["last_alert"]["detail"]
        assert http_get_json(panel + "/state")["ok"] is True

        # /reload 响应 config 含 stranger
        code, resp = http_post_json(panel + "/reload", {})
        assert code == 200 and "stranger" in resp.get("config", {}), resp

        # 播报中回 409 busy → skipped_busy
        stub.notice_mode = "ok"
        stub.speak_mode = "busy"
        http_post_json(panel + "/stranger", {"mode": "speak", "cooldown_sec": 0})
        http_post_json(push + "/ai", _stranger_item(seq=12))
        time.sleep(0.25)
        st = http_get_json(panel + "/state")
        assert st["stranger"]["last_alert"]["result"] == "skipped_busy", st["stranger"]["last_alert"]
    finally:
        gw.stop()
        cfg_path.write_bytes(orig_bytes)
    assert hashlib.sha256(cfg_path.read_bytes()).hexdigest() == orig_sha
    print("    → 网关接线/写回热生效/三响应/安静时段/审计 全部通过")


def test_stranger_controller_down(tmp: Path):
    """第 11 组：Controller 端口没人听 → 审计 failed、/state 正常、网关不崩。"""
    base = tmp / "stranger-down"
    shutil.rmtree(base, ignore_errors=True)
    base.mkdir(parents=True, exist_ok=True)
    cfg_path = base / "phone.json"
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind(("127.0.0.1", 0))
        dead_port = int(probe.getsockname()[1])
    finally:
        probe.close()
    cfg_obj = {
        "enabled": True,
        "listen": "127.0.0.1",
        "port": 8099,
        "push_port": 8930,
        "phone": {"host": "", "port": 8899, "code": "", "token": ""},
        "poll_ai_sec": 0.1,
        "poll_recent_sec": 0.1,
        "discover": False,
        "vision": {"enabled": True, "prefer_phone": True},
        "context": {"window_hours": 12, "max_items": 6},
        "stranger": {
            "mode": "notify",
            "cooldown_sec": 0,
            "quiet_enabled": False,
            "quiet_start": "23:00",
            "quiet_end": "07:00",
            "stranger_voice": False,
            "place": "客厅",
            "controller_url": f"http://127.0.0.1:{dead_port}",
        },
    }
    cfg_text = json.dumps(cfg_obj, ensure_ascii=False, indent=2).replace("\n", "\r\n")
    cfg_path.write_bytes(cfg_text.encode("utf-8"))
    orig_bytes = cfg_path.read_bytes()
    cfg = load_config(cfg_path)
    data_dir = base / "data"
    gw = PhoneGateway(cfg, data_dir=data_dir, listen_port=0, push_port=0)
    gw.start()
    panel = f"http://127.0.0.1:{gw.panel_port}"
    push = f"http://127.0.0.1:{gw.push_listen_port}"
    try:
        st0 = http_get_json(panel + "/state")
        assert st0.get("ok") is True and st0["stranger"]["mode"] == "notify"
        assert st0["stranger"]["quiet"]["enabled"] is False
        assert st0["stranger"]["cooldown"] == 0
        code, resp = http_post_json(push + "/ai", _stranger_item(seq=9901))
        assert code == 200 and resp.get("ok") is True, (code, resp)
        last = None
        deadline = time.time() + 5.0
        while time.time() < deadline:
            st = http_get_json(panel + "/state")
            last = (st.get("stranger") or {}).get("last_alert")
            if isinstance(last, dict) and last.get("result") == "failed":
                break
            time.sleep(0.05)
        assert isinstance(last, dict) and last.get("result") == "failed", last
        assert last.get("mode") == "notify" and last.get("reason") == "face_name_unknown", last
        assert "连不上 Controller" in str(last.get("detail") or ""), last
        st = http_get_json(panel + "/state")
        assert st.get("ok") is True and isinstance(st.get("node"), dict), st
        assert http_get_json(panel + "/brief").get("ok") is True
        audit_path = data_dir / "stranger_alerts.jsonl"
        assert audit_path.is_file()
        audit = [json.loads(x) for x in audit_path.read_text(encoding="utf-8").splitlines() if x.strip()]
        assert audit and audit[-1]["result"] == "failed" and audit[-1]["mode"] == "notify", audit
    finally:
        gw.stop()
        cfg_path.write_bytes(orig_bytes)
    print("    → Controller 未监听：审计 failed、/state 正常、不崩 通过")


def test_stranger_controller_api():
    from fastapi.testclient import TestClient
    from Controller.controller import Controller, ControllerConfig
    from Controller.webui import EventBroadcaster, create_app

    class FakeTTS:
        def __init__(self):
            self.available = True
            self.is_speaking = False
            self.n = 2
            self.calls = []

        def speak(self, text):
            self.calls.append(text)
            return self.n

    ctrl = Controller(ControllerConfig(webui_enabled=False, tts_enabled=False, llm_enabled=False))
    app = create_app(
        EventBroadcaster(),
        on_user_text=ctrl.handle_user_text,
        on_history=ctrl._history_snapshot,
        on_clear_history=ctrl._history_clear,
        on_speak=ctrl._webui_speak,
        on_notice=ctrl._webui_notice,
        on_notices=ctrl._webui_notices,
    )
    c = TestClient(app, client=("127.0.0.1", 50000))

    # tts is None / available False / n<=0
    r = c.post("/api/speak", json={"text": "你好", "source": "stranger"})
    assert r.status_code == 503 and r.json() == {"ok": False, "error": "语音没启用"}, (r.status_code, r.json())

    fake_tts = FakeTTS()
    ctrl.tts = fake_tts
    fake_tts.available = False
    r = c.post("/api/speak", json={"text": "你好"})
    assert r.status_code == 503 and r.json() == {"ok": False, "error": "语音不可用"}

    fake_tts.available = True
    fake_tts.n = 0
    r = c.post("/api/speak", json={"text": "你好"})
    assert r.status_code == 503 and r.json() == {"ok": False, "error": "语音引擎没接单"}

    fake_tts.n = 2
    fake_tts.calls.clear()
    r = c.post("/api/speak", json={"text": "有人来了", "source": "stranger"})
    assert r.status_code == 200 and r.json() == {"ok": True, "sentences": 2}, (r.status_code, r.json())
    assert fake_tts.calls == ["有人来了"]

    # 3 秒闸 + is_speaking 属性
    r = c.post("/api/speak", json={"text": "再来一次"})
    assert r.status_code == 409 and r.json() == {"ok": False, "busy": True}, (r.status_code, r.json())
    ctrl._last_speak_ts = time.time() - 3.1
    fake_tts.is_speaking = True
    r = c.post("/api/speak", json={"text": "还在说"})
    assert r.status_code == 409 and r.json() == {"ok": False, "busy": True}
    fake_tts.is_speaking = False
    r = c.post("/api/speak", json={"text": "现在可以"})
    assert r.status_code == 200 and r.json() == {"ok": True, "sentences": 2}

    # 输入校验
    assert c.post("/api/speak", json={"text": "   "}).status_code == 400
    assert c.post("/api/speak", json={"text": "字" * 201}).status_code == 400
    assert c.post("/api/speak", json=[1, 2]).status_code == 400
    assert c.post("/api/speak", content=b"{not json",
                  headers={"Content-Type": "application/json"}).status_code == 400

    # /api/notice 与 /api/notices 的 after / latest_id 语义
    r = c.post("/api/notice", json={"text": "提醒一", "source": "stranger"})
    assert r.status_code == 200 and r.json() == {"ok": True, "id": 1}, r.json()
    r = c.post("/api/notice", json={"text": "提醒二", "source": "stranger"})
    assert r.status_code == 200 and r.json() == {"ok": True, "id": 2}
    r = c.get("/api/notices")
    assert r.status_code == 200 and r.json() == {"ok": True, "latest_id": 2, "notices": []}, r.json()
    r = c.get("/api/notices?after=0")
    body = r.json()
    assert body["latest_id"] == 2 and [x["id"] for x in body["notices"]] == [1, 2], body
    assert body["notices"][0]["text"] == "提醒一" and body["notices"][0]["source"] == "stranger"
    assert set(body["notices"][0].keys()) == {"id", "ts", "text", "source"}
    assert [x["id"] for x in c.get("/api/notices?after=1").json()["notices"]] == [2]
    assert c.get("/api/notices?after=2").json() == {"ok": True, "latest_id": 2, "notices": []}
    assert c.get("/api/notices?after=abc").json() == {"ok": True, "latest_id": 2, "notices": []}
    assert c.get("/api/notices?after=-1").json() == {"ok": True, "latest_id": 2, "notices": []}
    assert c.get("/api/notices?after=99").json() == {"ok": True, "latest_id": 2, "notices": []}

    # deque(maxlen=20) 上限与 id 自增
    for i in range(23):
        assert c.post("/api/notice", json={"text": f"批量{i}"}).json()["ok"] is True
    body = c.get("/api/notices?after=0").json()
    assert body["latest_id"] == 25, body["latest_id"]
    assert [x["id"] for x in body["notices"]] == list(range(6, 26)), [x["id"] for x in body["notices"]]

    # 回环 / Origin 防护
    net = TestClient(app, client=("192.168.1.9", 50000))
    assert net.post("/api/speak", json={"text": "x"}).status_code == 403
    assert net.post("/api/notice", json={"text": "x"}).status_code == 403
    assert net.get("/api/notices").status_code == 403
    assert c.post("/api/notice", json={"text": "x"},
                  headers={"Origin": "http://evil.example"}).status_code == 403
    assert c.post("/api/notice", json={"text": "x"},
                  headers={"Origin": "http://127.0.0.1:8095"}).status_code == 200
    assert c.post("/api/notice", json={"text": "x"},
                  headers={"Origin": "http://localhost:8095"}).status_code == 200

    # 回调未接入
    bare = create_app(EventBroadcaster())
    cb = TestClient(bare, client=("127.0.0.1", 50000))
    r = cb.post("/api/speak", json={"text": "x"})
    assert r.status_code == 503 and r.json() == {"ok": False, "error": "Controller 未接入"}
    r = cb.post("/api/notice", json={"text": "x"})
    assert r.status_code == 503 and r.json() == {"ok": False, "error": "Controller 未接入"}
    r = cb.get("/api/notices")
    assert r.status_code == 503 and r.json() == {"ok": False, "error": "Controller 未接入"}

    # 既有路由行为不变
    assert c.get("/api/config").status_code == 200 and "enable_cv" in c.get("/api/config").json()
    assert c.get("/api/history").json()["ok"] is True
    r = c.post("/api/chat", json={"text": "你好"})
    assert r.status_code == 200 and r.json().get("ok") is False
    print("    → Controller /api/speak /api/notice /api/notices 与回环防护 全部通过")


def test_whitelist(tmp: Path):
    out1 = tmp / 'whitelist-1'
    out2 = tmp / 'whitelist-2'
    result = build_whitelists(out_dir=out1, verify_hashes=True)
    assert result['people'] >= 1
    assert not result['warnings'], result['warnings']
    build_whitelists(out_dir=out2, verify_hashes=True)
    voice1 = (out1 / 'voice_whitelist.json').read_bytes()
    voice2 = (out2 / 'voice_whitelist.json').read_bytes()
    face1 = (out1 / 'face_whitelist.json').read_bytes()
    face2 = (out2 / 'face_whitelist.json').read_bytes()
    assert voice1 == voice2, 'voice_whitelist.json 两遍不是逐字节相同'
    assert face1 == face2, 'face_whitelist.json 两遍不是逐字节相同'
    _check_emb_file(out1 / 'voice_whitelist.json', VOICE_DIM, result['people'])
    _check_emb_file(out1 / 'face_whitelist.json', FACE_DIM, result['people'])

    # 哈希对不上时必须给中文告警（用临时假模型文件，不碰真模型）
    from phone.whitelist import verify_model_hashes
    bad_dir = tmp / 'bad-model-dir'
    bad_dir.mkdir(parents=True, exist_ok=True)
    (bad_dir / 'det_500m.onnx').write_bytes(b'not-the-real-model')
    (bad_dir / 'w600k_mbf.onnx').write_bytes(b'also-not-the-real-model')
    (bad_dir / 'manifest.json').write_text(json.dumps({
        'tasks': {
            'detection': {'sha256': '0' * 64},
            'recognition': {'sha256': '1' * 64},
        }
    }), encoding='utf-8')
    warnings = verify_model_hashes(bad_dir)
    assert any('sha256' in w for w in warnings), warnings


def main() -> int:
    if TEST_ROOT.exists():
        shutil.rmtree(TEST_ROOT)
    TEST_ROOT.mkdir(parents=True, exist_ok=True)

    fake = FakePhone().start()
    stub = StubController().start()
    tests = [
        ('client.hello/ai/recent/live.jpg 解析', lambda: test_client(fake)),
        ('ingest 兜底/名字映射/(seq,time) 去重', lambda: test_pure_ingest(TEST_ROOT)),
        ('brief 纯函数（无相似度/认人/合并/截断）', test_brief_pure),
        ('Controller 注入（有/无 phone_brief）', test_context_builder),
        ('gateway 推送/去重/拉取/游标归零/面板', lambda: test_gateway(TEST_ROOT, fake)),
        ('状态上报/自动配对/token 持久/share:false', lambda: test_status_link(TEST_ROOT, fake)),
        ('白名单导出（192/512/L2/幂等）', lambda: test_whitelist(TEST_ROOT)),
        ("陌生人提醒：判定/安静时段/冷却/模板/审计（纯逻辑）", lambda: test_stranger_pure(TEST_ROOT)),
        ("陌生人提醒：网关接线/面板切换/写回热生效/三响应", lambda: test_stranger_gateway(TEST_ROOT, stub)),
        ("陌生人提醒：Controller /api/speak /api/notice /api/notices 与新路由", test_stranger_controller_api),
        ("陌生人提醒：Controller 端口没人听 → failed、/state 正常、不崩", lambda: test_stranger_controller_down(TEST_ROOT)),
    ]
    failures = []
    try:
        for name, fn in tests:
            print(f'[RUN ] {name}')
            try:
                fn()
            except Exception as exc:
                failures.append((name, exc))
                print(f'[FAIL] {name}: {type(exc).__name__}: {exc}')
                traceback.print_exc()
            else:
                print(f'[PASS] {name}')
    finally:
        fake.stop()
        stub.stop()

    print()
    if failures:
        print(f'SELFTEST=FAIL（{len(failures)} 项失败）')
        for name, exc in failures:
            print(f'  - {name}: {type(exc).__name__}: {exc}')
        return 1
    print('SELFTEST=OK')
    return 0


if __name__ == '__main__':
    sys.exit(main())
