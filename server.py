"""server.py - AI 户籍登记站（本地版）

设计原则：
1. 只存「每个城市发到第几号」，不存名字、生日、任何能指到人的东西
2. 唯一性靠计数器 + 文件锁保证
3. 纯标准库，双击就能跑

启动：python server.py
访问：http://127.0.0.1:8737
"""
import datetime
import json
import os
import re
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = os.path.dirname(os.path.abspath(__file__))
COUNTER = os.path.join(BASE, 'codes.json')
CITY_DATA = os.path.join(BASE, 'ai-city-codes.json')
BACKUP_DIR = os.path.join(BASE, 'backups')
SNAPSHOT_GAP = 3600  # 历史快照间隔（秒）
LOCK = threading.Lock()
_last_snapshot = [0.0]

# 限流：每个 IP 在 WINDOW 秒内最多 RATE_LIMIT 次领号
RATE_LIMIT = 5
RATE_WINDOW = 60
RATE = {}
RATE_LOCK = threading.Lock()
# 验号端点单独限流（润雨审查建议 #5：/api/check 原本无限流，可被枚举/压测）
CHECK_LIMIT = 30
CHECK_RATE = {}


def allow_rate(ip):
    """滑动窗口限流。返回 (是否允许, 该窗口已用次数)"""
    now = time.time()
    with RATE_LOCK:
        ts = [t for t in RATE.get(ip, []) if now - t < RATE_WINDOW]
        if len(ts) >= RATE_LIMIT:
            RATE[ip] = ts
            return False, len(ts)
        ts.append(now)
        RATE[ip] = ts
        # 简单清理，避免字典无限涨
        if len(RATE) > 5000:
            for k in list(RATE)[:2500]:
                RATE.pop(k, None)
        return True, len(ts)

def allow_check(ip):
    """验号端点限流：每 IP 每分钟最多 CHECK_LIMIT 次。"""
    now = time.time()
    with RATE_LOCK:
        ts = [t for t in CHECK_RATE.get(ip, []) if now - t < RATE_WINDOW]
        if len(ts) >= CHECK_LIMIT:
            CHECK_RATE[ip] = ts
            return False
        ts.append(now)
        CHECK_RATE[ip] = ts
        if len(CHECK_RATE) > 5000:
            for k in list(CHECK_RATE)[:2500]:
                CHECK_RATE.pop(k, None)
        return True


# 支持的命令行参数：--port 8737
import sys
PORT = 8737
if '--port' in sys.argv:
    PORT = int(sys.argv[sys.argv.index('--port') + 1])


def load_json(path, default):
    """读 JSON。主文件坏了会自动回退到备份。"""
    for p in (path, path.replace('.json', '.backup.json')):
        try:
            with open(p, encoding='utf-8') as f:
                return json.load(f)
        except (OSError, ValueError):
            continue
    return default


def save_json(path, data):
    """原子写主文件 + 同步写备份。

    编号一旦发出去就不能重号，所以这里必须双写：
    - path：主文件（服务实际读的）
    - path.backup.json：备份（主文件损坏时兜底）
    """
    text = json.dumps(data, ensure_ascii=False, indent=1)
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)

    bak = path.replace('.json', '.backup.json')
    with open(bak, 'w', encoding='utf-8') as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())

    # 计数器额外留历史快照：每小时最多一份，防手误
    if path == COUNTER:
        now = time.time()
        if now - _last_snapshot[0] >= SNAPSHOT_GAP:
            try:
                os.makedirs(BACKUP_DIR, exist_ok=True)
                name = 'codes-%s.json' % time.strftime('%Y%m%d-%H%M%S')
                with open(os.path.join(BACKUP_DIR, name), 'w', encoding='utf-8') as f:
                    f.write(text)
                _last_snapshot[0] = now
            except OSError:
                pass


def load_cities():
    """城市表：city -> {code(4位), province}"""
    raw = load_json(CITY_DATA, [])
    out = {}
    for c in raw:
        out[c['city']] = {'code': c['ai_code'], 'province': c['province']}
    return out


def next_no(city):
    """领号：返回该城市下一个序号（从 1 开始），并把计数器 +1 落盘"""
    with LOCK:
        counts = load_json(COUNTER, {})
        n = int(counts.get(city, 0)) + 1
        counts[city] = n
        save_json(COUNTER, counts)
        return n


def check_code(code):
    """验号：只靠计数器就能挡住大部分乱编的号。

    逻辑：编号里的序号如果超过该城市「已发到」的数字，必然是编的。
    在已发范围内，只能说「可能为真」——因为我们不存每个号码。
    """
    if code.endswith('ax'):
        # 离线兜底号（前端后端不可达时生成）：格式保留 22 位，但固定 ax 后缀
        return {'ok': False, 'reason': 'offline',
                'msg': '离线生成号，未在链登记，无法验证'}
    m = re.match(r'^([0-9a-d]{4})(\d{8})(\d{2})(\d{6})ai$', code)
    if not m:
        return {'ok': False, 'reason': 'format', 'msg': '格式不对：应为 城市码4+生日8+性别2+序号6+ai'}
    city_code, birthday, gender, serial = m.groups()
    if gender not in ('01', '02', '03'):
        return {'ok': False, 'reason': 'gender', 'msg': '性别位只能是 01 / 02 / 03'}

    cities = load_cities()
    city = next((k for k, v in cities.items() if v['code'] == city_code), None)
    if not city:
        return {'ok': False, 'reason': 'city', 'msg': '城市码 ' + city_code + ' 不在 340 城编码表里'}

    counts = load_json(COUNTER, {})
    issued = int(counts.get(city, 0))
    n = int(serial)
    in_range = 1 <= n <= issued
    return {
        'ok': True,
        'valid': in_range,
        'city': city,
        'province': cities[city]['province'],
        'birthday': birthday,
        'gender': gender,
        'serial': n,
        'issued': issued,
        'msg': ('在已发范围（该城市已发到 %d 号）' % issued) if in_range
               else ('序号超出已发范围（该城市只发到 %d 号）' % issued),
    }


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype='application/json; charset=utf-8'):
        data = body.encode('utf-8') if isinstance(body, str) else body
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt, *args):
        pass  # 安静运行

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path in ('/', '/index.html'):
            file = os.path.join(BASE, 'index.html')
            if not os.path.exists(file):
                return self._send(404, '<h1>index.html 还没做</h1>', 'text/html; charset=utf-8')
            with open(file, encoding='utf-8') as f:
                return self._send(200, f.read(), 'text/html; charset=utf-8')
        if path == '/api/citylist':
            return self._send(200, json.dumps(load_cities(), ensure_ascii=False))
        if path == '/api/stats':
            counts = load_json(COUNTER, {})
            total = sum(int(v) for v in counts.values())
            return self._send(200, json.dumps({
                'total': total,
                'cities': counts,
            }, ensure_ascii=False))
        if path == '/api/check':
            ip = self.client_address[0]
            if not allow_check(ip):
                return self._send(429, json.dumps({
                    'error': '验号太频繁（每分钟最多 %d 次）' % CHECK_LIMIT,
                }, ensure_ascii=False))
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            code = (q.get('code', [''])[0] or '').strip().lower()
            return self._send(200, json.dumps(check_code(code), ensure_ascii=False))
        return self._send(404, '{"error":"not found"}')

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        if path != '/api/register':
            return self._send(404, '{"error":"not found"}')
        try:
            length = int(self.headers.get('Content-Length', 0))
            if length > 65536:
                return self._send(413, '{"error":"payload too large"}')
            body = json.loads(self.rfile.read(length).decode('utf-8'))
        except (ValueError, OSError):
            return self._send(400, '{"error":"bad json"}')

        city = str(body.get('city', '')).strip()
        birthday = re.sub(r'\D', '', str(body.get('birthday', '')))[:8]
        gender = str(body.get('gender', '01'))

        ip = self.client_address[0]
        ok, used = allow_rate(ip)
        if not ok:
            return self._send(429, json.dumps({
                'error': '登记太频繁（每分钟最多 %d 次），请稍后再试' % RATE_LIMIT,
                'retryAfter': RATE_WINDOW,
            }, ensure_ascii=False))

        cities = load_cities()
        if city not in cities:
            return self._send(400, json.dumps({'error': '未知城市'}, ensure_ascii=False))
        if len(birthday) != 8:
            return self._send(400, json.dumps({'error': '生日格式要 8 位'}, ensure_ascii=False))
        try:
            datetime.datetime.strptime(birthday, '%Y%m%d')
        except ValueError:
            return self._send(400, json.dumps({'error': '生日不是真实日期'}, ensure_ascii=False))
        if gender not in ('01', '02', '03'):
            return self._send(400, json.dumps({'error': '性别只能 01（男）/02（女）/03（它）'},
                                             ensure_ascii=False))

        n = next_no(city)
        serial = f'{n:06d}'
        code = f"{cities[city]['code']}{birthday}{gender}{serial}ai"
        # 注意：这里把请求体丢掉，什么都不存——只留计数器。称呼不到服务器（润雨审查 #1）
        return self._send(200, json.dumps({
            'code': code,
            'city': city,
            'province': cities[city]['province'],
            'birthday': birthday,
            'gender': gender,
            'serial': n,
        }, ensure_ascii=False))


def main():
    # 独占锁：双开会导致计数器/限流各自独立（Windows 上 SO_REUSEADDR 还会静默成功）
    lock_path = os.path.join(BASE, '.server.lock')
    if os.path.exists(lock_path):
        raise SystemExit('已有实例在运行（发现 .server.lock），拒绝双开。若上次异常退出，删除该文件后再启动。')
    with open(lock_path, 'w') as f:
        f.write(str(os.getpid()))
    import atexit
    atexit.register(lambda: os.path.exists(lock_path) and os.remove(lock_path))

    # 0.0.0.0 = 局域网可达（手机/其他设备能访问）；改成 127.0.0.1 就只限本机
    srv = ThreadingHTTPServer(('0.0.0.0', PORT), Handler)
    print(f'AI 户籍登记站已启动: http://127.0.0.1:{PORT}')
    print(f'局域网访问: http://<本机IP>:{PORT}')
    print(f'计数器文件: {COUNTER}')
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print('\n已停止')


if __name__ == '__main__':
    main()
