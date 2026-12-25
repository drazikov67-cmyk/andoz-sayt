#!/usr/bin/env python3
"""ANDOZ do'koni: stdlib only. python3 server.py  (PORT env, default 8080)"""
import base64, hashlib, hmac, json, os, re, secrets, sqlite3, threading, time
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from http.cookies import SimpleCookie

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA = os.environ.get('DATA', os.path.join(ROOT, 'data'))
IMG = os.path.join(DATA, 'img')
LOCK = threading.Lock()
SESSIONS, FAILS = {}, []

def db():
    c = sqlite3.connect(os.path.join(DATA, 'shop.db'), timeout=10)
    c.row_factory = sqlite3.Row
    return c

# id, group, color, name_uz, name_ru, price, free_delivery, img, desc_uz, desc_ru
SEED = [
 ('portable-black','portable','black','Andoz portativ kofe apparati','Портативная кофемашина Andoz',1500000,1,'andoz-komplekt.jpg','',''),
 ('portable-green','portable','green','Andoz portativ kofe apparati','Портативная кофемашина Andoz',1500000,1,'andoz-olive.jpg','',''),
 ('portable-orange','portable','orange','Andoz portativ kofe apparati','Портативная кофемашина Andoz',1500000,1,'andoz-orange.jpg','',''),
 ('set','set','','Andoz barista set','Бариста-сет Andoz',2700000,1,'','Qora apparat, kofemolka va 250 g kofe doni.','Чёрная кофемашина, кофемолка и 250 г зернового кофе.'),
 ('grinder','grinder','','Andoz kofemolka','Кофемолка Andoz',900000,0,'andoz-kofemolka.jpg','',''),
 ('stand','stand','','Andoz stand','Подставка Andoz',200000,0,'andoz-stand.jpg','',''),
 ('cup','cup','','Metall chashka','Металлическая чашка',100000,0,'andoz-stakan.jpg','',''),
 ('basket','basket','','Portafiltr basket','Корзина для портафильтра',50000,0,'andoz-basket.jpg','',''),
 ('beans','beans','','Kofe doni 250 g, 100% arabika','Кофе в зёрнах 250 г, 100% арабика',130000,0,'','',''),
 ('capsule','capsule','','Nespresso kapsula 50/50, qizil (1 dona)','Капсула Nespresso 50/50, красная (1 шт.)',10000,0,'','',''),
 ('capsule-arabica','capsule','','Nespresso kapsula 100% arabika (1 dona)','Капсула Nespresso 100% арабика (1 шт.)',10000,0,'','',''),
]

def init():
    os.makedirs(IMG, exist_ok=True)
    with db() as c:
        c.executescript('''
        create table if not exists products(id text primary key, grp text, color text, name_uz text, name_ru text,
          price int, sale int default 0, stock int default 0, free int, img text, desc_uz text, desc_ru text);
        create table if not exists orders(id integer primary key, ts int, kind text, name text, phone text,
          address text, items text, total int, status text default 'new');
        create table if not exists settings(k text primary key, v text);''')
        for r in SEED:
            c.execute('insert or ignore into products(id,grp,color,name_uz,name_ru,price,free,img,desc_uz,desc_ru) values(?,?,?,?,?,?,?,?,?,?)', r)
        for i in ('set','beans','capsule'):
            c.execute("update products set img=? where id=? and img=''", (f'andoz-{i}.jpg', i))
        c.execute("update products set img='andoz-capsule-red.jpg' where id='capsule' and img in ('', 'andoz-capsule.jpg')")
        # bring rows created by the first install up to date without touching admin edits
        new = {r[0]: r for r in SEED}
        for col, at, old in (('name_uz', 3, 'Nespresso kapsula (1 dona)'), ('name_ru', 4, 'Капсула Nespresso (1 шт.)')):
            c.execute(f'update products set {col}=? where id=? and {col}=?', (new['capsule'][at], 'capsule', old))
        for col, at, old in (('desc_uz', 8, 'Apparat, kofemolka va 250 g kofe doni.'), ('desc_ru', 9, 'Кофемашина, кофемолка и 250 г зернового кофе.')):
            c.execute(f'update products set {col}=? where id=? and {col}=?', (new['set'][at], 'set', old))

def setting(c, k, d=''):
    r = c.execute('select v from settings where k=?', (k,)).fetchone()
    return r['v'] if r else d

def put(c, k, v):
    c.execute('insert into settings values(?,?) on conflict(k) do update set v=excluded.v', (k, v))

def pwhash(p, salt):
    return hashlib.pbkdf2_hmac('sha256', p.encode(), bytes.fromhex(salt), 200000).hex()

def text(v, n=200):
    return str(v or '').strip()[:n]

def money(v):
    v = int(v)
    if not 0 <= v <= 10**9: raise ValueError
    return v

class Err(Exception):
    def __init__(self, code, key, **extra): self.code, self.body = code, {'error': key, **extra}

def order(d):
    name, phone, addr = text(d.get('name')), text(d.get('phone'), 30), text(d.get('address'), 400)
    kind = 'b2b' if d.get('kind') == 'b2b' else 'shop'
    if not name or len(re.sub(r'\D', '', phone)) < 9 or (kind == 'shop' and not addr): raise Err(400, 'fields')
    with LOCK, db() as c:
        lines, total = [], 0
        if kind == 'shop':
            items = d.get('items')
            if not isinstance(items, dict) or not items: raise Err(400, 'empty')
            for pid, q in items.items():
                if type(q) is not int or q < 1: raise Err(400, 'qty')
                p = c.execute('select * from products where id=?', (pid,)).fetchone()
                if not p: raise Err(400, 'qty')
                if q > p['stock']: raise Err(409, 'stock', id=pid, left=p['stock'])
                price = p['sale'] or p['price']
                c.execute('update products set stock=stock-? where id=?', (q, pid))
                lines.append({'id': pid, 'name': p['name_uz'] + (f" ({p['color']})" if p['color'] else ''), 'qty': q, 'price': price})
                total += q * price
        n = c.execute('insert into orders(ts,kind,name,phone,address,items,total) values(?,?,?,?,?,?,?)',
            (int(time.time()), kind, name, phone, addr, json.dumps(lines, ensure_ascii=False), total)).lastrowid
        return {'id': n, 'total': total, 'card': setting(c, 'card'), 'holder': setting(c, 'holder')}

class H(BaseHTTPRequestHandler):
    timeout = 30
    def send(self, code, body, ctype='application/json', headers=()):
        if not isinstance(body, bytes): body = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        for k, v in (('Content-Type', ctype), ('Content-Length', str(len(body))), ('X-Content-Type-Options', 'nosniff'), ('X-Frame-Options', 'DENY'), *headers):
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def admin(self):
        t = SimpleCookie(self.headers.get('Cookie', '')).get('s')
        return bool(t) and SESSIONS.get(t.value, 0) > time.time()

    def do_GET(self):
        path = self.path.split('?')[0]
        if path == '/api/products':
            with db() as c: return self.send(200, [dict(r) for r in c.execute('select * from products')])
        if path == '/api/admin':
            with db() as c:
                if not setting(c, 'pw'): return self.send(200, {'setup': True})
                if not self.admin(): return self.send(401, {'error': 'auth'})
                return self.send(200, {'products': [dict(r) for r in c.execute('select * from products')],
                    'orders': [dict(r) for r in c.execute('select * from orders order by id desc limit 200')],
                    'card': setting(c, 'card'), 'holder': setting(c, 'holder')})
        m = re.fullmatch(r'/img/([\w-]+\.(?:jpg|png|webp))', path)
        f = os.path.join(IMG, m[1]) if m else {'/': 'index.html', '/admin': 'admin.html'}.get(path)
        if f and not m: f = os.path.join(ROOT, 'static', f)
        if not f or not os.path.isfile(f): return self.send(404, b'404', 'text/plain')
        ct = {'html': 'text/html; charset=utf-8', 'jpg': 'image/jpeg', 'png': 'image/png', 'webp': 'image/webp'}[f.rsplit('.', 1)[1]]
        with open(f, 'rb') as h: self.send(200, h.read(), ct)

    def do_POST(self):
        try:
            # JSON only, so other sites cannot post forms with the admin cookie
            if not self.headers.get('Content-Type', '').startswith('application/json'): raise Err(415, 'type')
            n = int(self.headers.get('Content-Length', 0))
            if not 0 < n <= (6_000_000 if self.admin() else 20_000): raise Err(413, 'size')
            d = json.loads(self.rfile.read(n))
            p = self.path
            if p == '/api/order': return self.send(200, order(d))
            if p == '/api/login':
                pw = str(d.get('password', ''))
                with LOCK, db() as c:
                    FAILS[:] = [t for t in FAILS if t > time.time() - 600]
                    if len(FAILS) >= 10: raise Err(429, 'wait')
                    if not setting(c, 'pw'):
                        if len(pw) < 8: raise Err(400, 'short')
                        salt = secrets.token_hex(16); put(c, 'pw', salt + ':' + pwhash(pw, salt))
                    salt, h = setting(c, 'pw').split(':')
                if not hmac.compare_digest(h, pwhash(pw, salt)):
                    FAILS.append(time.time()); raise Err(401, 'bad')
                t = secrets.token_urlsafe(32); SESSIONS[t] = time.time() + 7 * 86400
                secure = '; Secure' if self.headers.get('X-Forwarded-Proto') == 'https' else ''
                return self.send(200, {'ok': 1}, headers=[('Set-Cookie', f's={t}; HttpOnly; SameSite=Strict; Path=/; Max-Age=604800{secure}')])
            if not self.admin(): raise Err(401, 'auth')
            with LOCK, db() as c:
                if p == '/api/admin/product':
                    price, sale, stock = money(d['price']), money(d.get('sale') or 0), money(d['stock'])
                    if sale >= price > 0: raise Err(400, 'sale')
                    c.execute('update products set price=?,sale=?,stock=?,name_uz=?,name_ru=?,desc_uz=?,desc_ru=? where id=?',
                        (price, sale, stock, text(d['name_uz']), text(d['name_ru']), text(d['desc_uz'], 2000), text(d['desc_ru'], 2000), d['id']))
                elif p == '/api/admin/photo':
                    raw = base64.b64decode(d['data'])
                    ext = 'jpg' if raw[:3] == b'\xff\xd8\xff' else 'png' if raw[:8] == b'\x89PNG\r\n\x1a\n' else None
                    if not ext or not c.execute('select 1 from products where id=?', (d['id'],)).fetchone(): raise Err(400, 'photo')
                    name = f"{d['id']}-{secrets.token_hex(4)}.{ext}"
                    with open(os.path.join(IMG, name), 'wb') as h: h.write(raw)
                    c.execute('update products set img=? where id=?', (name, d['id']))
                elif p == '/api/admin/settings':
                    put(c, 'card', text(d.get('card'), 40)); put(c, 'holder', text(d.get('holder'), 80))
                elif p == '/api/admin/order':
                    o = c.execute('select * from orders where id=?', (d['id'],)).fetchone()
                    s = d.get('status')
                    if not o or s not in ('paid', 'sent', 'cancel') or o['status'] == 'cancel': raise Err(400, 'status')
                    if s == 'cancel':
                        for l in json.loads(o['items']): c.execute('update products set stock=stock+? where id=?', (l['qty'], l['id']))
                    c.execute('update orders set status=? where id=?', (s, o['id']))
                else: raise Err(404, 'path')
            self.send(200, {'ok': 1})
        except Err as e: self.send(e.code, e.body)
        except (ValueError, KeyError, TypeError, AttributeError, sqlite3.Error): self.send(400, {'error': 'bad'})

init()
if __name__ == '__main__':
    ThreadingHTTPServer((os.environ.get('HOST', '127.0.0.1'), int(os.environ.get('PORT', 8080))), H).serve_forever()
