#!/usr/bin/env python3
"""ANDOZ do'koni: stdlib only. python3 server.py  (PORT env, default 8080)"""
import base64, hashlib, hmac, json, os, re, secrets, sqlite3, threading, time
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from http.cookies import SimpleCookie
from urllib.parse import parse_qsl
from urllib.request import Request, urlopen

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA = os.environ.get('DATA', os.path.join(ROOT, 'data'))
IMG = os.path.join(DATA, 'img')
REC = os.path.join(DATA, 'receipts')
PAY_TIME, HOLD_TIME = 3600, 86400   # pay within 1 h; a part payment holds the goods 24 h
RELEASED = ('cancel', 'expired')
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
    os.makedirs(REC, exist_ok=True)
    with db() as c:
        c.executescript('''
        create table if not exists products(id text primary key, grp text, color text, name_uz text, name_ru text,
          price int, sale int default 0, stock int default 0, free int, img text, desc_uz text, desc_ru text);
        create table if not exists orders(id integer primary key, ts int, kind text, name text, phone text,
          address text, items text, total int, status text default 'new');
        create table if not exists settings(k text primary key, v text);''')
        have = {r['name'] for r in c.execute('pragma table_info(orders)')}
        for col, kind in (('token', 'text'), ('deadline', 'int'), ('receipt', 'text'), ('tg', 'text'), ('lang', 'text'), ('track', 'text')):
            if col not in have: c.execute(f'alter table orders add column {col} {kind}')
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

TG_API = os.environ.get('TG_API', 'https://api.telegram.org')
SITE = os.environ.get('SITE', 'https://andozcoffee.uz')

def tg(token, method, **data):
    """One Telegram call. Errors never carry the token."""
    try:
        r = urlopen(Request(f'{TG_API}/bot{token}/{method}', data=json.dumps(data).encode(), headers={'Content-Type': 'application/json'}), timeout=15)
        return json.load(r)['result']
    except Exception:
        raise Err(400, 'telegram') from None

def send_tg(token, chat, msg, **extra):
    """Best effort and in the background: a Telegram problem must never break an order."""
    def run():
        try: tg(token, 'sendMessage', chat_id=chat, text=msg[:4000], **extra)
        except Err: print('telegram send failed', flush=True)
    threading.Thread(target=run, daemon=True).start()

def notify(msg):
    with db() as c: token, chat = setting(c, 'tg_token'), setting(c, 'tg_chat')
    if token and chat: send_tg(token, chat, msg)

CUSTOMER = {
 'uz': {'new': "✅ Buyurtma #{id} qabul qilindi. Jami: {sum} so'm.\n1 soat ichida to'lab, chekni yuklang.",
        'receipt': "🧾 Buyurtma #{id}: chek qabul qilindi, to'lov tekshirilmoqda.",
        'paid': "💰 Buyurtma #{id}: to'lov tasdiqlandi. Tez orada yo'lga chiqadi.",
        'partial': "⚠️ Buyurtma #{id}: to'lov chala. 24 soat ichida qolganini o'tkazib, chekni yuklang.",
        'sent': "🚚 Buyurtma #{id} yo'lga chiqdi.", 'done': "🎉 Buyurtma #{id} yetkazildi. Rahmat!",
        'cancel': "Buyurtma #{id} bekor qilindi. Savol bo'lsa: +998881238888",
        'expired': "Buyurtma #{id}: to'lov muddati tugadi, bron bekor qilindi. Pul o'tkazgan bo'lsangiz: +998881238888",
        'open': "Buyurtmani ko'rish", 'track': "Kuryerni kuzatish: ", 'shop': "Do'kon",
        'hello': "Assalomu alaykum! ANDOZ botiga xush kelibsiz. Do'konni quyidagi tugma bilan oching."},
 'ru': {'new': "✅ Заказ #{id} принят. Итого: {sum} сум.\nОплатите и загрузите чек в течение 1 часа.",
        'receipt': "🧾 Заказ #{id}: чек получен, проверяем оплату.",
        'paid': "💰 Заказ #{id}: оплата подтверждена. Скоро отправим.",
        'partial': "⚠️ Заказ #{id}: оплата неполная. Переведите остаток и загрузите чек в течение 24 часов.",
        'sent': "🚚 Заказ #{id} отправлен.", 'done': "🎉 Заказ #{id} доставлен. Спасибо!",
        'cancel': "Заказ #{id} отменён. Вопросы: +998881238888",
        'expired': "Заказ #{id}: срок оплаты истёк, бронь снята. Если вы перевели деньги: +998881238888",
        'open': "Открыть заказ", 'track': "Отслеживать курьера: ", 'shop': "Магазин",
        'hello': "Здравствуйте! Добро пожаловать в бот ANDOZ. Откройте магазин кнопкой ниже."}}

def web_button(text_, url):
    return {'inline_keyboard': [[{'text': text_, 'web_app': {'url': url}}]]}

def tell(c, o, event):
    """Status message to the customer, if their Telegram is linked to this order."""
    token = setting(c, 'tg_token')
    if not token or not o['tg'] or o['kind'] != 'shop': return
    t = CUSTOMER['ru' if o['lang'] == 'ru' else 'uz']
    msg = t[event].format(id=o['id'], sum=f"{o['total']:,}".replace(',', ' '))
    if event == 'sent' and o['track']: msg += '\n' + t['track'] + o['track']
    send_tg(token, o['tg'], msg, reply_markup=web_button(t['open'], f"{SITE}/#o-{o['id']}-{o['token']}"))

def init_data_user(c, data):
    """Telegram id from the Mini App launch data, only if Telegram's signature over it is valid."""
    token = setting(c, 'tg_token')
    try:
        d = dict(parse_qsl(str(data), keep_blank_values=True))
        sig = d.pop('hash')
        key = hmac.new(b'WebAppData', token.encode(), hashlib.sha256).digest()
        good = hmac.new(key, '\n'.join(f'{k}={v}' for k, v in sorted(d.items())).encode(), hashlib.sha256).hexdigest()
        if not token or not hmac.compare_digest(good, sig) or time.time() - int(d['auth_date']) > 7 * 86400: return None
        return str(int(json.loads(d['user'])['id']))
    except (KeyError, ValueError, TypeError): return None

def update(u):
    """One update from our Telegram webhook."""
    with LOCK, db() as c:
        token = setting(c, 'tg_token')
        member, m = u.get('my_chat_member'), u.get('message') or {}
        chat = (member or m).get('chat') or {}
        if chat.get('type') in ('group', 'supergroup'):
            # only remembered here; the admin has to press the button to use it
            put(c, 'tg_group', str(chat['id'])); put(c, 'tg_group_title', str(chat.get('title', ''))[:80])
            return
        words = str(m.get('text', '')).split()
        if chat.get('type') != 'private' or not words or words[0] != '/start': return
        arg, cid = words[1] if len(words) > 1 else '', str(chat['id'])
        code = setting(c, 'tg_code')
        if code and hmac.compare_digest(arg.encode(), code.encode()):
            put(c, 'tg_chat', cid); put(c, 'tg_title', f"shaxsiy: {chat.get('first_name', '')}"[:80])
            c.execute("delete from settings where k='tg_code'")
            c.commit()
            return send_tg(token, cid, "✅ ANDOZ sayti ulandi. Buyurtmalar shu yerga keladi.")
        linked = re.fullmatch(r'o(\d+)_([\w-]+)', arg)
        if linked:
            try: o = find(c, linked[1], linked[2])
            except Err: o = None
            if o and o['kind'] == 'shop':
                c.execute('update orders set tg=? where id=?', (cid, o['id']))
                c.commit()
                o = find(c, o['id'], o['token'])
                return tell(c, o, o['status'] if o['status'] != 'new' else 'receipt' if o['receipt'] else 'new')
        lang = 'ru' if (m.get('from') or {}).get('language_code') == 'ru' else 'uz'
        t = CUSTOMER[lang]
    def run():
        try:   # also replaces whatever button and keyboard an older service left in this chat
            tg(token, 'setChatMenuButton', chat_id=int(cid), menu_button={'type': 'web_app', 'text': t['shop'], 'web_app': {'url': SITE}})
            tg(token, 'sendMessage', chat_id=cid, text='☕ ANDOZ', reply_markup={'remove_keyboard': True})
            tg(token, 'sendMessage', chat_id=cid, text=t['hello'], reply_markup=web_button(t['shop'], SITE))
        except Err: print('telegram send failed', flush=True)
    threading.Thread(target=run, daemon=True).start()

def about(o):
    lines = ''.join(f"\n• {l['name']} × {l['qty']}" for l in json.loads(o['items']))
    return f"{o['name']}, {o['phone']}\n{o['address']}{lines}" + (f"\nJami: {o['total']:,} so'm".replace(',', ' ') if o['kind'] == 'shop' else '')

def connect(c, d):
    pasted = text(d.get('token'), 2000)
    found = re.search(r'\d{6,}:[\w-]{30,}', pasted)   # the whole BotFather message may be pasted
    token = found[0] if found else '' if pasted else setting(c, 'tg_token')
    if not token: raise Err(400, 'token')
    try: bot = tg(token, 'getMe')['username']
    except Err: raise Err(400, 'deadtoken') from None
    secret = setting(c, 'tg_secret') or secrets.token_hex(24)
    put(c, 'tg_token', token); put(c, 'tg_bot', bot); put(c, 'tg_secret', secret)
    c.commit()
    tg(token, 'setWebhook', url=SITE + '/tg', secret_token=secret, allowed_updates=['message', 'my_chat_member'])
    tg(token, 'setChatMenuButton', menu_button={'type': 'web_app', 'text': "Do'kon", 'web_app': {'url': SITE}})
    if d.get('mode') == 'me':
        if not setting(c, 'tg_title').startswith('shaxsiy'):
            code = secrets.token_hex(8)
            put(c, 'tg_code', code)
            return {'link': f'https://t.me/{bot}?start={code}'}
    elif setting(c, 'tg_group'):
        put(c, 'tg_chat', setting(c, 'tg_group')); put(c, 'tg_title', setting(c, 'tg_group_title'))
    elif setting(c, 'tg_title').startswith('shaxsiy') or not setting(c, 'tg_chat'): raise Err(400, 'nogroup')
    tg(token, 'sendMessage', chat_id=setting(c, 'tg_chat'), text="✅ ANDOZ sayti ulandi. Buyurtmalar shu yerga keladi.")
    return {'ok': 1, 'title': setting(c, 'tg_title')}

def stock_back(c, o):
    for l in json.loads(o['items']): c.execute('update products set stock=stock+? where id=?', (l['qty'], l['id']))

def expire(c):
    """Release goods nobody paid for. An unchecked receipt is never released automatically."""
    for o in c.execute("select * from orders where deadline < ? and (status='partial' or (status='new' and receipt is null))", (int(time.time()),)).fetchall():
        stock_back(c, o)
        c.execute("update orders set status='expired' where id=?", (o['id'],))
        tell(c, o, 'expired')

def find(c, oid, token):
    o = c.execute('select * from orders where id=?', (oid,)).fetchone()
    if not o or not o['token'] or not hmac.compare_digest(o['token'].encode(), str(token or '').encode()): raise Err(404, 'order')
    return o

def view(c, o):
    left = max(0, o['deadline'] - int(time.time())) if o['deadline'] else 0
    return {'id': o['id'], 't': o['token'], 'kind': o['kind'], 'total': o['total'], 'status': o['status'], 'left': left,
            'receipt': bool(o['receipt']), 'track': o['track'], 'linked': bool(o['tg']), 'bot': setting(c, 'tg_bot'),
            'card': setting(c, 'card'), 'holder': setting(c, 'holder')}

def my_orders(d):
    """The customer's own orders: those this device holds a token for, plus those of their signed Telegram id."""
    refs = d.get('refs') if isinstance(d.get('refs'), list) else []
    with LOCK, db() as c:
        expire(c)
        c.commit()
        found = {}
        for r in refs[:30]:
            try: o = find(c, int(r['id']), r['t'])
            except (Err, KeyError, TypeError, ValueError): continue
            found[o['id']] = o
        uid = init_data_user(c, d.get('tg'))
        if uid:
            for o in c.execute("select * from orders where tg=? and kind='shop' order by id desc limit 30", (uid,)).fetchall():
                if o['token']: found[o['id']] = o
        return [{'id': o['id'], 't': o['token'], 'ts': o['ts'], 'total': o['total'], 'status': o['status'], 'receipt': bool(o['receipt']),
                 'items': [{'name': l['name'], 'qty': l['qty']} for l in json.loads(o['items'])]}
                for o in sorted(found.values(), key=lambda o: -o['id']) if o['kind'] == 'shop']

def image(data, limit):
    raw = base64.b64decode(data)
    ext = 'jpg' if raw[:3] == b'\xff\xd8\xff' else 'png' if raw[:8] == b'\x89PNG\r\n\x1a\n' else None
    if not ext or len(raw) > limit: raise Err(400, 'photo')
    return raw, ext

def receipt(d):
    raw, ext = image(d['data'], 3_000_000)
    with LOCK, db() as c:
        expire(c)
        c.commit()
        o = find(c, d.get('id'), d.get('t'))
        if o['kind'] != 'shop' or o['status'] not in ('new', 'partial'): raise Err(409, 'closed')
        name = f"{o['id']}-{secrets.token_hex(12)}.{ext}"
        with open(os.path.join(REC, name), 'wb') as h: h.write(raw)
        if o['receipt']:
            try: os.remove(os.path.join(REC, o['receipt']))
            except OSError: pass
        c.execute("update orders set receipt=?, status='new' where id=?", (name, o['id']))
        c.commit()
        tell(c, o, 'receipt')
        notify(f"🧾 Buyurtma #{o['id']}: chek yuklandi. Bank ilovasida tekshiring.\n{about(o)}\nhttps://andozcoffee.uz/admin")
        return view(c, find(c, o['id'], o['token']))

MAX_UNPAID, MAX_HOUR = 2, 5   # per customer: unpaid orders at once; orders per network address per hour
ORDERS_BY_IP = {}

def order(d, ip=''):
    name, phone, addr = text(d.get('name')), text(d.get('phone'), 30), text(d.get('address'), 400)
    kind = 'b2b' if d.get('kind') == 'b2b' else 'shop'
    if not name or len(re.sub(r'\D', '', phone)) < 9 or (kind == 'shop' and not addr): raise Err(400, 'fields')
    with LOCK, db() as c:
        expire(c)
        c.commit()
        # one prankster must not be able to reserve the whole stock
        recent = [t for t in ORDERS_BY_IP.get(ip, []) if t > time.time() - 3600]
        if len(recent) >= MAX_HOUR: raise Err(429, 'many')
        if kind == 'shop':
            uid, tail = init_data_user(c, d.get('tg')), re.sub(r'\D', '', phone)[-9:]
            unpaid = [o for o in c.execute("select phone, tg from orders where kind='shop' and status in ('new','partial')").fetchall()
                      if re.sub(r'\D', '', o['phone'] or '')[-9:] == tail or (uid and o['tg'] == uid)]
            if len(unpaid) >= MAX_UNPAID: raise Err(429, 'many')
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
        now, token = int(time.time()), secrets.token_urlsafe(16)
        n = c.execute('insert into orders(ts,kind,name,phone,address,items,total,token,deadline) values(?,?,?,?,?,?,?,?,?)',
            (now, kind, name, phone, addr, json.dumps(lines, ensure_ascii=False), total, token, now + PAY_TIME if kind == 'shop' else None)).lastrowid
        c.commit()
        ORDERS_BY_IP[ip] = recent + [time.time()]
        c.execute('update orders set tg=?, lang=? where id=?', (init_data_user(c, d.get('tg')), 'ru' if d.get('lang') == 'ru' else 'uz', n))
        c.commit()
        o = find(c, n, token)
        tell(c, o, 'new')
        notify((f'🛒 Yangi buyurtma #{n}' if kind == 'shop' else f'🤝 B2B so\'rov #{n}') + '\n' + about(o) + '\nhttps://andozcoffee.uz/admin')
        return view(c, o)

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
            with LOCK, db() as c:
                expire(c)
                return self.send(200, [dict(r) for r in c.execute('select * from products')])
        if path == '/api/order':
            q = dict(parse_qsl(self.path.partition('?')[2]))
            try:
                with LOCK, db() as c:
                    expire(c)
                    c.commit()
                    return self.send(200, view(c, find(c, q.get('id'), q.get('t'))))
            except Err as e: return self.send(e.code, e.body)
        m = re.fullmatch(r'/receipt/([\w-]+\.(?:jpg|png))', path)
        if m:
            f = os.path.join(REC, m[1])
            if not self.admin() or not os.path.isfile(f): return self.send(404, b'404', 'text/plain')
            with open(f, 'rb') as h: return self.send(200, h.read(), 'image/png' if f.endswith('png') else 'image/jpeg', [('Cache-Control', 'private, no-store')])
        if path == '/api/admin':
            with LOCK, db() as c:
                expire(c)
                c.commit()
                if not setting(c, 'pw'): return self.send(200, {'setup': True})
                if not self.admin(): return self.send(401, {'error': 'auth'})
                return self.send(200, {'products': [dict(r) for r in c.execute('select * from products')],
                    'orders': [dict(r) for r in c.execute('select * from orders order by id desc limit 200')],
                    'card': setting(c, 'card'), 'holder': setting(c, 'holder'),
                    'telegram': setting(c, 'tg_title') if setting(c, 'tg_chat') else None})
        m = re.fullmatch(r'/img/([\w-]+\.(?:jpg|png|webp))', path)
        f = os.path.join(IMG, m[1]) if m else {'/': 'index.html', '/admin': 'admin.html'}.get(path)
        if f and not m: f = os.path.join(ROOT, 'static', f)
        if not f or not os.path.isfile(f): return self.send(404, b'404', 'text/plain')
        ct = {'html': 'text/html; charset=utf-8', 'jpg': 'image/jpeg', 'png': 'image/png', 'webp': 'image/webp'}[f.rsplit('.', 1)[1]]
        with open(f, 'rb') as h: self.send(200, h.read(), ct, [('Cache-Control', 'public, max-age=604800' if m else 'no-cache')])

    def do_POST(self):
        try:
            # JSON only, so other sites cannot post forms with the admin cookie
            if not self.headers.get('Content-Type', '').startswith('application/json'): raise Err(415, 'type')
            n = int(self.headers.get('Content-Length', 0))
            if self.path == '/tg':
                with db() as c: secret = setting(c, 'tg_secret')
                got = self.headers.get('X-Telegram-Bot-Api-Secret-Token', '')
                if not secret or not hmac.compare_digest(got.encode(), secret.encode()) or not 0 < n <= 200_000: raise Err(403, 'no')
                try: update(json.loads(self.rfile.read(n)))
                except Exception as e: print('update failed', type(e).__name__, flush=True)   # never make Telegram retry
                return self.send(200, {'ok': 1})
            if not 0 < n <= (6_000_000 if self.admin() else 4_100_000 if self.path == '/api/receipt' else 20_000): raise Err(413, 'size')
            d = json.loads(self.rfile.read(n))
            p = self.path
            if p == '/api/order': return self.send(200, order(d, self.headers.get('X-Forwarded-For', self.client_address[0]).split(',')[-1].strip()))
            if p == '/api/myorders': return self.send(200, my_orders(d))
            if p == '/api/receipt': return self.send(200, receipt(d))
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
                    raw, ext = image(d['data'], 5_000_000)
                    if not c.execute('select 1 from products where id=?', (d['id'],)).fetchone(): raise Err(400, 'photo')
                    name = f"{d['id']}-{secrets.token_hex(4)}.{ext}"
                    with open(os.path.join(IMG, name), 'wb') as h: h.write(raw)
                    c.execute('update products set img=? where id=?', (name, d['id']))
                elif p == '/api/admin/password':
                    FAILS[:] = [t for t in FAILS if t > time.time() - 600]
                    if len(FAILS) >= 10: raise Err(429, 'wait')
                    salt, h = setting(c, 'pw').split(':')
                    if not hmac.compare_digest(h, pwhash(str(d.get('old', '')), salt)):
                        FAILS.append(time.time()); raise Err(400, 'oldpw')
                    new = str(d.get('new', ''))
                    if len(new) < 8: raise Err(400, 'short')
                    salt = secrets.token_hex(16); put(c, 'pw', salt + ':' + pwhash(new, salt))
                    keep = SimpleCookie(self.headers.get('Cookie', ''))['s'].value   # sign out every other device
                    for t in [t for t in SESSIONS if t != keep]: del SESSIONS[t]
                elif p == '/api/admin/telegram':
                    return self.send(200, connect(c, d))
                elif p == '/api/admin/settings':
                    put(c, 'card', text(d.get('card'), 40)); put(c, 'holder', text(d.get('holder'), 80))
                elif p == '/api/admin/order':
                    o = c.execute('select * from orders where id=?', (d['id'],)).fetchone()
                    s = d.get('status')
                    if not o or s not in ('paid', 'partial', 'sent', 'done', 'cancel') or o['status'] == 'cancel': raise Err(400, 'status')
                    if s == 'partial' and o['status'] not in ('new', 'partial', 'expired'): raise Err(400, 'status')
                    if s == 'cancel' and o['status'] not in RELEASED: stock_back(c, o)
                    if s != 'cancel' and o['status'] == 'expired':   # paid late: reserve again
                        for l in json.loads(o['items']):
                            if not c.execute('update products set stock=stock-? where id=? and stock>=?', (l['qty'], l['id'], l['qty'])).rowcount: raise Err(409, 'stock')
                    deadline = int(time.time()) + HOLD_TIME if s == 'partial' else o['deadline']
                    track = text(d.get('track'), 300) or o['track']
                    if track and not track.startswith('https://'): raise Err(400, 'track')
                    c.execute('update orders set status=?, deadline=?, track=? where id=?', (s, deadline, track, o['id']))
                    c.commit()
                    if s != o['status']: tell(c, c.execute('select * from orders where id=?', (o['id'],)).fetchone(), s)
                else: raise Err(404, 'path')
            self.send(200, {'ok': 1})
        except Err as e: self.send(e.code, e.body)
        except (ValueError, KeyError, TypeError, AttributeError, sqlite3.Error): self.send(400, {'error': 'bad'})

init()
if __name__ == '__main__':
    ThreadingHTTPServer((os.environ.get('HOST', '127.0.0.1'), int(os.environ.get('PORT', 8080))), H).serve_forever()
