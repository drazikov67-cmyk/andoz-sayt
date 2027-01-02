#!/usr/bin/env python3
"""ANDOZ do'koni: stdlib only. python3 server.py  (PORT env, default 8080)"""
import base64, hashlib, hmac, json, os, queue, re, secrets, sqlite3, subprocess, threading, time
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
        for col, kind in (('token', 'text'), ('deadline', 'int'), ('receipt', 'text'), ('tg', 'text'), ('lang', 'text'), ('track', 'text'), ('loc', 'text'), ('msg', 'text'), ('src', 'text'), ('note', 'text')):
            if col not in have: c.execute(f'alter table orders add column {col} {kind}')
        cols = {r['name'] for r in c.execute('pragma table_info(products)')}
        for col, kind in (('hidden', 'int default 0'), ('photos', "text default ''"), ('pos', 'int default 999')):
            if col not in cols: c.execute(f'alter table products add column {col} {kind}')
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

def backup(now=None):
    """One copy of the database a day, the last 14 are kept."""
    d = os.path.join(DATA, 'backup')
    os.makedirs(d, mode=0o700, exist_ok=True)
    f = os.path.join(d, time.strftime('shop-%Y-%m-%d.db', time.gmtime((now or time.time()) + 5 * 3600)))
    if not os.path.exists(f):
        src, dst = sqlite3.connect(os.path.join(DATA, 'shop.db'), timeout=10), sqlite3.connect(f + '.tmp')
        try: src.backup(dst)
        finally: src.close(); dst.close()
        os.replace(f + '.tmp', f)
    for old in sorted(n for n in os.listdir(d) if n.endswith('.db'))[:-14]: os.remove(os.path.join(d, old))

def backup_worker():
    while True:
        try: backup()
        except Exception as e: print('backup failed', type(e).__name__, flush=True)
        time.sleep(3600)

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
        'check': "Ish vaqtida (10:00–18:00) tekshirib tasdiqlaymiz.",
        'when_early': "Bugun soat 10:00 dan keyin jo'natamiz.", 'when_today': "Bugun jo'natamiz.", 'when_tomorrow': "Ertaga soat 10:00 dan keyin jo'natamiz.",
        'ask_loc': "📍 Yetkazib berish uchun lokatsiyangizni yuboring (pastdagi tugma).", 'send_loc': "📍 Lokatsiyani yuborish", 'got_loc': "✅ Lokatsiya qabul qilindi. Rahmat!",
        'hello': "Assalomu alaykum! ANDOZ botiga xush kelibsiz. Do'konni quyidagi tugma bilan oching."},
 'ru': {'new': "✅ Заказ #{id} принят. Итого: {sum} сум.\nОплатите и загрузите чек в течение 1 часа.",
        'receipt': "🧾 Заказ #{id}: чек получен, проверяем оплату.",
        'paid': "💰 Заказ #{id}: оплата подтверждена. Скоро отправим.",
        'partial': "⚠️ Заказ #{id}: оплата неполная. Переведите остаток и загрузите чек в течение 24 часов.",
        'sent': "🚚 Заказ #{id} отправлен.", 'done': "🎉 Заказ #{id} доставлен. Спасибо!",
        'cancel': "Заказ #{id} отменён. Вопросы: +998881238888",
        'expired': "Заказ #{id}: срок оплаты истёк, бронь снята. Если вы перевели деньги: +998881238888",
        'open': "Открыть заказ", 'track': "Отслеживать курьера: ", 'shop': "Магазин",
        'check': "Проверим и подтвердим в рабочее время (10:00–18:00).",
        'when_early': "Отправим сегодня после 10:00.", 'when_today': "Отправим сегодня.", 'when_tomorrow': "Отправим завтра после 10:00.",
        'ask_loc': "📍 Отправьте локацию для доставки (кнопка ниже).", 'send_loc': "📍 Отправить локацию", 'got_loc': "✅ Локация получена. Спасибо!",
        'hello': "Здравствуйте! Добро пожаловать в бот ANDOZ. Откройте магазин кнопкой ниже."}}

def dispatch(now=None):
    """When a confirmed order leaves, by Tashkent time (UTC+5, no summer time)."""
    h = time.gmtime((now or time.time()) + 5 * 3600).tm_hour
    return 'early' if h < 10 else 'today' if h < 18 else 'tomorrow'

def map_link(loc):
    lat, lon = loc.split(',')
    return f'https://yandex.uz/maps/?pt={lon},{lat}&z=17&l=map'

def save_location(c, o, lat, lon):
    lat, lon = float(lat), float(lon)
    if not (-90 <= lat <= 90 and -180 <= lon <= 180): raise Err(400, 'location')
    loc = f'{lat:.6f},{lon:.6f}'
    if loc == o['loc']: return
    c.execute('update orders set loc=? where id=?', (loc, o['id']))
    c.commit()
    if o['msg']: sync_card(o['id'])
    else: notify(f"📍 Buyurtma #{o['id']} lokatsiyasi: {o['name']}, {o['phone']}\n{map_link(loc)}")

def location(d):
    with LOCK, db() as c:
        o = find(c, d.get('id'), d.get('t'))
        if o['kind'] != 'shop' or o['status'] not in ('new', 'partial', 'paid'): raise Err(409, 'closed')
        save_location(c, o, d['lat'], d['lon'])
        return view(c, find(c, o['id'], o['token']))

def web_button(text_, url):
    return {'inline_keyboard': [[{'text': text_, 'web_app': {'url': url}}]]}

def tell(c, o, event):
    """Status message to the customer, if their Telegram is linked to this order."""
    token = setting(c, 'tg_token')
    if not token or not o['tg'] or o['kind'] != 'shop': return
    t = CUSTOMER['ru' if o['lang'] == 'ru' else 'uz']
    msg = t[event].format(id=o['id'], sum=f"{o['total']:,}".replace(',', ' '))
    if event in ('paid', 'receipt'): msg += '\n' + t['when_' + dispatch()] if event == 'paid' else '\n' + t['check']
    if event == 'sent' and o['track']: msg += '\n' + t['track'] + o['track']
    markup = web_button(t['open'], f"{SITE}/#o-{o['id']}-{o['token']}")
    ask = event in ('receipt', 'paid') and not o['loc']
    def run():   # one after the other, so the location request stays the last message
        try:
            tg(token, 'sendMessage', chat_id=o['tg'], text=msg, reply_markup=markup)
            if ask: tg(token, 'sendMessage', chat_id=o['tg'], text=t['ask_loc'], reply_markup={'keyboard': [[{'text': t['send_loc'], 'request_location': True}]], 'resize_keyboard': True, 'one_time_keyboard': True})
        except Err: print('telegram send failed', flush=True)
    threading.Thread(target=run, daemon=True).start()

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

# ---- Owner's buttons inside the bot ----
STATUS_UZ = {'new': "🆕 Yangi, to'lov kutilmoqda", 'partial': "⚠️ To'lov chala", 'paid': "💰 To'langan", 'sent': "🚚 Yo'lda",
             'done': "✅ Yetkazildi", 'cancel': "❌ Bekor qilingan", 'expired': "⌛ Muddati tugagan"}
BUTTON = {'paid': "💰 To'lov keldi", 'partial': "⚠️ Chala to'lov", 'sent': "🚚 Yo'lga chiqdi", 'done': "✅ Yetkazildi"}
NEXT = {'new': ('paid', 'partial'), 'partial': ('paid',), 'paid': ('sent',), 'sent': ('done',), 'expired': ('paid',)}
LIST = '📋 Buyurtmalar'
OWNER_KEYS = {'keyboard': [[{'text': LIST}]], 'resize_keyboard': True, 'is_persistent': True}

def next_steps(o):
    if o['kind'] == 'shop': return NEXT.get(o['status'], ())
    return () if o['status'] in ('done', 'cancel') else ('done',)

def panel_button():
    return [{'text': '📊 Panelni ochish', 'url': SITE + '/admin'}]

def buttons(o):
    steps = next_steps(o)
    if o['status'] in ('done', 'cancel'): return {'inline_keyboard': [panel_button()]}
    rows = [[{'text': BUTTON[x], 'callback_data': f"s:{o['id']}:{x}"} for x in steps]] if steps else []
    rows.append([{'text': '❌ Bekor qilish', 'callback_data': f"c:{o['id']}"}])
    rows.append(panel_button())
    return {'inline_keyboard': rows}

def card(o):
    head = ''
    if o['status'] == 'new':
        head = '🧾 Chek yuklandi. Bank ilovasida tekshiring.' if o['receipt'] else '🛒 Yangi buyurtma' if o['kind'] == 'shop' else "🤝 Yangi B2B so'rov"
    kind = 'Buyurtma' if o['kind'] == 'shop' else "B2B so'rov"
    msg = (head + '\n' if head else '') + f"{kind} #{o['id']} — {STATUS_UZ.get(o['status'], o['status'])}"
    if o['receipt']: msg += '\n🧾 Chek yuklangan'
    if o['track']: msg += '\n📍 ' + o['track']
    if o['src']: msg += '\n🔗 Qayerdan: ' + o['src']
    return msg + '\n' + about(o)

def send_photo(token, chat, path, caption, markup):
    mark = secrets.token_hex(16)
    body = b''.join(f'--{mark}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
                    for k, v in (('chat_id', chat), ('caption', caption[:1024]), ('reply_markup', json.dumps(markup))))
    with open(path, 'rb') as h:
        body += f'--{mark}\r\nContent-Disposition: form-data; name="photo"; filename="{os.path.basename(path)}"\r\n\r\n'.encode() + h.read()
    body += f'\r\n--{mark}--\r\n'.encode()
    r = urlopen(Request(f'{TG_API}/bot{token}/sendPhoto', data=body, headers={'Content-Type': 'multipart/form-data; boundary=' + mark}), timeout=30)
    return json.load(r)['result']

# ---- One message per order in the owner's chat; it is edited, never repeated ----
CARDS = queue.Queue()   # one worker, so an order's card is always sent before it is edited

def sync_card(oid, create=False):
    CARDS.put((int(oid), create))

def card_worker():
    while True:
        oid, create = CARDS.get()
        try: draw_card(oid, create)
        except Exception as e: print('card failed', type(e).__name__, flush=True)
        finally: CARDS.task_done()

def draw_card(oid, create):
    with db() as c:
        o, token, chat = by_id(c, oid), setting(c, 'tg_token'), setting(c, 'tg_chat')
    if not o or not token or not chat: return
    where, mid, shown = ((o['msg'] or '') + '::').split(':')[:3]
    have = where == chat and mid.isdigit()
    if not have and not create: return
    receipt, msg, markup = o['receipt'] or '', card(o), buttons(o)
    if have and shown == receipt:
        try:
            if shown: tg(token, 'editMessageCaption', chat_id=chat, message_id=int(mid), caption=msg[:1024], reply_markup=markup)
            else: tg(token, 'editMessageText', chat_id=chat, message_id=int(mid), text=msg[:4000], reply_markup=markup)
        except Err: pass   # nothing changed, or the message is too old to edit
        return
    # first message, or a receipt arrived: send it (so the owner is alerted), then drop the old one
    sent, shown = None, ''
    if receipt:
        try: sent, shown = send_photo(token, chat, os.path.join(REC, receipt), msg, markup), receipt
        except Exception: print('telegram photo failed', flush=True)
    if not sent:
        try: sent = tg(token, 'sendMessage', chat_id=chat, text=msg[:4000], reply_markup=markup)
        except Err: return print('telegram send failed', flush=True)
    with db() as c: c.execute('update orders set msg=? where id=?', (f"{chat}:{sent['message_id']}:{shown}", oid))
    if have:
        try: tg(token, 'deleteMessage', chat_id=chat, message_id=int(mid))
        except Err: pass

def set_status(c, o, s, track=''):
    if s not in ('paid', 'partial', 'sent', 'done', 'cancel') or o['status'] == 'cancel': raise Err(400, 'status')
    if s == 'partial' and o['status'] not in ('new', 'partial', 'expired'): raise Err(400, 'status')
    if s == 'cancel' and o['status'] not in RELEASED: stock_back(c, o)
    if s != 'cancel' and o['status'] == 'expired':   # paid late: reserve again
        for l in json.loads(o['items']):
            if not c.execute('update products set stock=stock-? where id=? and stock>=?', (l['qty'], l['id'], l['qty'])).rowcount: raise Err(409, 'stock')
    deadline = int(time.time()) + HOLD_TIME if s == 'partial' else o['deadline']
    track = track or o['track']
    if track and not track.startswith('https://'): raise Err(400, 'track')
    c.execute('update orders set status=?, deadline=?, track=? where id=?', (s, deadline, track, o['id']))
    c.commit()
    sync_card(o['id'])
    if s != o['status']: tell(c, c.execute('select * from orders where id=?', (o['id'],)).fetchone(), s)

def by_id(c, oid):
    return c.execute('select * from orders where id=?', (int(oid),)).fetchone()

def pressed(c, token, q):
    """A button under an order. Only presses from the owner's own chat count."""
    m = q.get('message') or {}
    chat, mid = str((m.get('chat') or {}).get('id', '')), m.get('message_id')
    def answer(msg='', alert=False):
        def run():
            try: tg(token, 'answerCallbackQuery', callback_query_id=q.get('id'), text=msg, show_alert=alert)
            except Err: pass
        threading.Thread(target=run, daemon=True).start()
    if not chat or chat != setting(c, 'tg_chat'): return answer()
    part = str(q.get('data', '')).split(':')
    if len(part) < 2 or not part[1].isdigit(): return answer()
    expire(c)
    c.commit()
    o = by_id(c, part[1])
    if not o: return answer('Buyurtma topilmadi', True)
    note, alert, markup = '', False, None
    if not o['msg'] and mid:
        c.execute('update orders set msg=? where id=?', (f"{chat}:{mid}:{(o['receipt'] or '') if 'photo' in m else ''}", o['id']))
        c.commit()
        o = by_id(c, o['id'])
    if part[0] == 'c' and o['status'] not in ('done', 'cancel'):
        markup = {'inline_keyboard': [[{'text': f"Ha, #{o['id']} bekor qilinsin", 'callback_data': f"x:{o['id']}"}],
                                      [{'text': "Yo'q, qaytish", 'callback_data': f"k:{o['id']}"}]]}
    elif part[0] == 's' and len(part) == 3 and part[2] in next_steps(o) or part[0] == 'x' and o['status'] not in ('done', 'cancel'):
        s = 'cancel' if part[0] == 'x' else part[2]
        try:
            set_status(c, o, s)
            note = STATUS_UZ[s]
            o = by_id(c, o['id'])
        except Err: note, alert = "Bajarilmadi: omborda tovar yetmaydi", True
    elif part[0] == 's': note, alert = f"Holati o'zgargan: {STATUS_UZ.get(o['status'])}", True
    answer(note, alert)
    msg, markup = card(o), markup or buttons(o)
    def run():
        try:
            if 'photo' in m: tg(token, 'editMessageCaption', chat_id=chat, message_id=mid, caption=msg[:1024], reply_markup=markup)
            else: tg(token, 'editMessageText', chat_id=chat, message_id=mid, text=msg[:4000], reply_markup=markup)
        except Err: pass   # nothing changed, or the message is too old to edit
    threading.Thread(target=run, daemon=True).start()

def owner_message(c, token, cid, m):
    """The list of open orders, and a courier link sent as a reply to an order. True if handled."""
    said = str(m.get('text', '')).strip()
    reply = m.get('reply_to_message') or {}
    num = re.search(r'#(\d+)', str(reply.get('text') or reply.get('caption') or ''))
    link = re.search(r'https://\S+', said)
    if num and link:
        o = by_id(c, num[1])
        if not o or o['status'] in ('done', 'cancel'): return True
        c.execute('update orders set track=? where id=?', (link[0][:300], o['id']))
        c.commit()
        sync_card(o['id'])
        o = by_id(c, o['id'])
        if o['status'] == 'sent': tell(c, o, 'sent')
        send_tg(token, cid, f"📍 #{o['id']}: kuryer havolasi saqlandi." + ('' if o['status'] == 'sent' else " \"Yo'lga chiqdi\" bosilganda mijozga boradi."))
        return True
    if said != LIST and said.split('@')[0] not in ('/buyurtmalar', '/start'): return False
    expire(c)
    c.commit()
    n = dict(c.execute("select status, count(*) from orders where status in ('new','partial','paid','sent') group by status").fetchall())
    summary = (f"📋 Ochiq buyurtmalar\n🆕 Yangi: {n.get('new', 0) + n.get('partial', 0)}\n"
               f"💰 To'langan (jo'natish kerak): {n.get('paid', 0)}\n🚚 Yo'lda: {n.get('sent', 0)}")
    def run():
        try:
            if said != LIST: tg(token, 'sendMessage', chat_id=cid, text="Buyurtmalar tugmasi pastda.", reply_markup=OWNER_KEYS)
            tg(token, 'sendMessage', chat_id=cid, text=summary, reply_markup={'inline_keyboard': [panel_button()]})
        except Err: print('telegram send failed', flush=True)
    threading.Thread(target=run, daemon=True).start()
    return True

def hook_up(token, secret):
    tg(token, 'setWebhook', url=SITE + '/tg', secret_token=secret, allowed_updates=['message', 'my_chat_member', 'callback_query'])

def refresh_bot():
    """After an update: ask Telegram for button presses too, and give the owner the list button once."""
    try:
        with db() as c: token, secret, chat, seen = (setting(c, k) for k in ('tg_token', 'tg_secret', 'tg_chat', 'tg_keys'))
        if not token or not secret: return
        hook_up(token, secret)
        if chat and seen != '1':
            tg(token, 'sendMessage', chat_id=chat, text="Endi buyurtmalarni shu yerdan boshqarasiz. Pastdagi «📋 Buyurtmalar» tugmasini bosing.", reply_markup=OWNER_KEYS)
            with db() as c: put(c, 'tg_keys', '1')
    except Err: print('telegram setup failed', flush=True)

def update(u):
    """One update from our Telegram webhook."""
    with LOCK, db() as c:
        token = setting(c, 'tg_token')
        if u.get('callback_query'): return pressed(c, token, u['callback_query'])
        member, m = u.get('my_chat_member'), u.get('message') or {}
        chat = (member or m).get('chat') or {}
        if m and str(chat.get('id')) == setting(c, 'tg_chat') and owner_message(c, token, str(chat['id']), m): return
        if chat.get('type') in ('group', 'supergroup'):
            # only remembered here; the admin has to press the button to use it
            put(c, 'tg_group', str(chat['id'])); put(c, 'tg_group_title', str(chat.get('title', ''))[:80])
            return
        if chat.get('type') == 'private' and m.get('location'):
            cid = str(chat['id'])
            o = c.execute("select * from orders where kind='shop' and tg=? and status in ('new','partial','paid','sent') order by id desc", (cid,)).fetchone()
            if not o: return
            save_location(c, o, m['location'].get('latitude'), m['location'].get('longitude'))
            t = CUSTOMER['ru' if o['lang'] == 'ru' else 'uz']
            return send_tg(token, cid, t['got_loc'], reply_markup=OWNER_KEYS if cid == setting(c, 'tg_chat') else {'remove_keyboard': True})
        words = str(m.get('text', '')).split()
        if chat.get('type') != 'private' or not words or words[0] != '/start': return
        arg, cid = words[1] if len(words) > 1 else '', str(chat['id'])
        code = setting(c, 'tg_code')
        if code and hmac.compare_digest(arg.encode(), code.encode()):
            put(c, 'tg_chat', cid); put(c, 'tg_title', f"shaxsiy: {chat.get('first_name', '')}"[:80])
            c.execute("delete from settings where k='tg_code'")
            c.commit()
            return send_tg(token, cid, "✅ ANDOZ sayti ulandi. Buyurtmalar shu yerga keladi.", reply_markup=OWNER_KEYS)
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
    lines = ''.join(f"\n• {l['name']} × {l['qty']}" + (f"\n  🎁 + {l['gift']} ta kapsula sovg'a" if l.get('gift') else '') for l in json.loads(o['items']))
    where = o['address'] + (f"\n📍 {map_link(o['loc'])}" if o['loc'] else '')
    if o['note']: lines += '\n📝 ' + o['note']
    return f"{o['name']}, {o['phone']}\n{where}{lines}" + (f"\nJami: {o['total']:,} so'm".replace(',', ' ') if o['kind'] == 'shop' else '')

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
    hook_up(token, secret)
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
        c.commit()
        sync_card(o['id'])
        tell(c, o, 'expired')

def find(c, oid, token):
    o = c.execute('select * from orders where id=?', (oid,)).fetchone()
    if not o or not o['token'] or not hmac.compare_digest(o['token'].encode(), str(token or '').encode()): raise Err(404, 'order')
    return o

def view(c, o):
    left = max(0, o['deadline'] - int(time.time())) if o['deadline'] else 0
    return {'id': o['id'], 't': o['token'], 'kind': o['kind'], 'total': o['total'], 'status': o['status'], 'left': left,
            'receipt': bool(o['receipt']), 'loc': bool(o['loc']), 'track': o['track'], 'linked': bool(o['tg']), 'bot': setting(c, 'tg_bot'),
            'card': setting(c, 'card'), 'holder': setting(c, 'holder'),
            'items': [{k: l[k] for k in ('id', 'name', 'qty', 'price', 'gift') if k in l} for l in json.loads(o['items'])]}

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
                 'items': [{'id': l['id'], 'name': l['name'], 'qty': l['qty']} for l in json.loads(o['items'])]}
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
        sync_card(o['id'], True)
        return view(c, find(c, o['id'], o['token']))

SOURCES = ('Instagram', 'Facebook', 'Telegram', 'TikTok', 'YouTube', 'Google', 'Yandex', 'Boshqa sayt')
MAX_UNPAID, MAX_HOUR = 2, 5   # per customer: unpaid orders at once; orders per network address per hour
ORDERS_BY_IP = {}

def order(d, ip=''):
    name, phone, addr = text(d.get('name')), text(d.get('phone'), 30), text(d.get('address'), 400)
    kind = 'b2b' if d.get('kind') == 'b2b' else 'shop'
    loc = None
    if kind == 'shop' and d.get('lat') is not None:
        try: lat, lon = float(d['lat']), float(d['lon'])
        except (KeyError, TypeError, ValueError): raise Err(400, 'fields') from None
        if not (-90 <= lat <= 90 and -180 <= lon <= 180): raise Err(400, 'fields')
        loc, addr = f'{lat:.6f},{lon:.6f}', addr or 'Lokatsiya yuborilgan'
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
                if not p or p['hidden']: raise Err(400, 'qty')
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
        src = d.get('src') if d.get('src') in SOURCES else "To'g'ridan-to'g'ri"
        if d.get('tg') and init_data_user(c, d.get('tg')) and d.get('src') not in SOURCES: src = 'Telegram'
        c.execute('update orders set tg=?, lang=?, src=?, loc=? where id=?', (init_data_user(c, d.get('tg')), 'ru' if d.get('lang') == 'ru' else 'uz', src, loc, n))
        c.commit()
        o = find(c, n, token)
        tell(c, o, 'new')
        sync_card(n, True)
        return view(c, o)

MEDIA_TYPES = {'mp4': 'video/mp4', 'webm': 'video/webm', 'jpg': 'image/jpeg', 'png': 'image/png'}
MAX_VIDEO, MAX_REVIEWS = 600_000_000, 12
VIDEO = {'busy': False, 'error': False}

def media_dir():
    d = os.path.join(os.path.dirname(IMG), 'media')
    os.makedirs(d, exist_ok=True)
    return d

def media():
    """Admin uploads for the home page: one video and up to MAX_REVIEWS review screenshots."""
    d = media_dir()
    names = sorted(os.listdir(d), key=lambda n: os.path.getmtime(os.path.join(d, n)))
    return {'video': next((n for n in reversed(names) if re.fullmatch(r'video-\w+\.(mp4|webm)', n)), None),
            'reviews': [n for n in names if re.fullmatch(r'review-\w+\.(jpg|png)', n)], **VIDEO}

def shrink_video(src):
    """Any phone video -> small MP4 (long side up to 1280, first 3 minutes) that every browser plays.
    Runs at the lowest priority on one thread, so the other services on the server come first."""
    d = media_dir()
    out = os.path.join(d, 'shrink.tmp')
    try:
        subprocess.run(['nice', '-n', '19', 'ffmpeg', '-loglevel', 'error', '-nostdin', '-y', '-filter_threads', '1', '-threads', '1',
            # the upload is checked to be MP4/MOV or WebM; never let it open anything but local files
            '-protocol_whitelist', 'file', '-i', src, '-t', '180', '-map', '0:v:0', '-map', '0:a:0?', '-map_metadata', '-1',
            '-vf', 'fps=30,scale=1280:1280:force_original_aspect_ratio=decrease:force_divisible_by=2,format=yuv420p',
            '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '27', '-maxrate', '1600k', '-bufsize', '3200k', '-filter_threads', '1', '-threads', '1',
            '-c:a', 'aac', '-b:a', '96k', '-ac', '2', '-movflags', '+faststart', '-f', 'mp4', out], check=True, timeout=1800)
        old = media()['video']
        os.replace(out, os.path.join(d, f'video-{secrets.token_hex(4)}.mp4'))
        if old: os.remove(os.path.join(d, old))
    except Exception as e:
        VIDEO['error'] = True
        print('video failed', type(e).__name__, flush=True)
    finally:
        VIDEO['busy'] = False
        for f in (src, out):
            if os.path.exists(f): os.remove(f)

def save_video(stream, n):
    if VIDEO['busy']: raise Err(409, 'busy')
    VIDEO.update(busy=True, error=False)
    tmp, left, head, ok = os.path.join(media_dir(), 'upload.tmp'), n, b'', False
    try:
        with open(tmp, 'wb') as h:
            while left:
                part = stream.read(min(left, 65536))
                if not part: raise Err(400, 'video')
                if len(head) < 12: head += part[:12]
                h.write(part); left -= len(part)
        if head[4:8] != b'ftyp' and head[:4] != b'\x1aE\xdf\xa3': raise Err(400, 'video')
        threading.Thread(target=shrink_video, args=(tmp,), daemon=True).start()
        ok = True
    finally:
        if not ok:
            VIDEO['busy'] = False
            if os.path.exists(tmp): os.remove(tmp)

class H(BaseHTTPRequestHandler):
    timeout = 30
    def send(self, code, body, ctype='application/json', headers=()):
        if not isinstance(body, bytes): body = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        for k, v in (('Content-Type', ctype), ('Content-Length', str(len(body))), ('X-Content-Type-Options', 'nosniff'), ('X-Frame-Options', 'DENY'), *headers):
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def send_media(self, name):
        f = os.path.join(media_dir(), name)
        if not os.path.isfile(f): return self.send(404, b'404', 'text/plain')
        size = os.path.getsize(f)
        a, b, code = 0, size - 1, 200
        # iPhone plays video only when the server answers byte ranges
        r = re.fullmatch(r'bytes=(\d*)-(\d*)', self.headers.get('Range', ''))
        if r and (r[1] or r[2]):
            if r[1]: a, b = int(r[1]), min(int(r[2] or size - 1), size - 1)
            else: a = max(0, size - int(r[2]))
            if a > b: return self.send(416, b'', 'text/plain', [('Content-Range', f'bytes */{size}')])
            code = 206
        self.send_response(code)
        for k, v in (('Content-Type', MEDIA_TYPES[name.rsplit('.', 1)[1]]), ('Content-Length', str(b - a + 1)), ('Accept-Ranges', 'bytes'),
                     ('Cache-Control', 'public, max-age=604800'), ('X-Content-Type-Options', 'nosniff'), *([('Content-Range', f'bytes {a}-{b}/{size}')] if code == 206 else [])):
            self.send_header(k, v)
        self.end_headers()
        try:
            with open(f, 'rb') as h:
                h.seek(a); left = b - a + 1
                while left:
                    part = h.read(min(left, 65536))
                    if not part: break
                    self.wfile.write(part); left -= len(part)
        except (BrokenPipeError, ConnectionResetError): pass

    def admin(self):
        t = SimpleCookie(self.headers.get('Cookie', '')).get('s')
        return bool(t) and SESSIONS.get(t.value, (0, ''))[0] > time.time()

    def owner(self):
        return self.admin() and SESSIONS[SimpleCookie(self.headers.get('Cookie', ''))['s'].value][1] == 'owner'

    def do_GET(self):
        path = self.path.split('?')[0]
        if path == '/api/media': return self.send(200, media())
        m = re.fullmatch(r'/media/((?:video|review)-\w+\.(?:mp4|webm|jpg|png))', path)
        if m: return self.send_media(m[1])
        if path == '/api/products':
            with LOCK, db() as c:
                expire(c)
                return self.send(200, [dict(r) for r in c.execute('select * from products where not ifnull(hidden,0) order by pos, rowid')])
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
                orders = [{k: r[k] for k in r.keys() if k not in ('token', 'msg')} for r in c.execute('select * from orders order by id desc limit 2000')]
                if not self.owner(): return self.send(200, {'role': 'seller', 'products': [], 'orders': orders})
                return self.send(200, {'role': 'owner', 'products': [dict(r) for r in c.execute('select * from products order by pos, rowid')],
                    'orders': orders, 'card': setting(c, 'card'), 'holder': setting(c, 'holder'), 'seller': bool(setting(c, 'pw2')),
                    'telegram': setting(c, 'tg_title') if setting(c, 'tg_chat') else None})
        m = re.fullmatch(r'/img/([\w-]+\.(?:jpg|png|webp))', path)
        f = os.path.join(IMG, m[1]) if m else {'/': 'index.html', '/admin': 'admin.html'}.get(path)
        if f and not m: f = os.path.join(ROOT, 'static', f)
        if not f or not os.path.isfile(f): return self.send(404, b'404', 'text/plain')
        ct = {'html': 'text/html; charset=utf-8', 'jpg': 'image/jpeg', 'png': 'image/png', 'webp': 'image/webp'}[f.rsplit('.', 1)[1]]
        with open(f, 'rb') as h: self.send(200, h.read(), ct, [('Cache-Control', 'public, max-age=604800' if m else 'no-cache')])

    def do_POST(self):
        try:
            if self.path == '/api/admin/video':
                # raw file body; other sites cannot send it (SameSite=Strict cookie)
                n = int(self.headers.get('Content-Length', 0))
                if not self.owner(): raise Err(401, 'auth')
                if not self.headers.get('Content-Type', '').startswith(('video/', 'application/octet-stream')): raise Err(415, 'video')
                if not 0 < n <= MAX_VIDEO: raise Err(413, 'size')
                save_video(self.rfile, n)
                return self.send(200, {'ok': 1})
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
            if p == '/api/location': return self.send(200, location(d))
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
                role = 'owner' if hmac.compare_digest(h, pwhash(pw, salt)) else ''
                if not role:
                    with db() as c: second = setting(c, 'pw2')
                    if second and hmac.compare_digest(second.split(':')[1], pwhash(pw, second.split(':')[0])): role = 'seller'
                if not role:
                    FAILS.append(time.time()); raise Err(401, 'bad')
                t = secrets.token_urlsafe(32); SESSIONS[t] = (time.time() + 7 * 86400, role)
                secure = '; Secure' if self.headers.get('X-Forwarded-Proto') == 'https' else ''
                return self.send(200, {'ok': 1}, headers=[('Set-Cookie', f's={t}; HttpOnly; SameSite=Strict; Path=/; Max-Age=604800{secure}')])
            if not self.admin(): raise Err(401, 'auth')
            if p not in ('/api/admin/order', '/api/admin/orderedit') and not self.owner(): raise Err(403, 'owner')
            with LOCK, db() as c:
                if p == '/api/admin/newproduct':
                    name, price, stock = text(d.get('name_uz')), money(d['price']), money(d['stock'])
                    if not name or not price: raise Err(400, 'name')
                    pid = 'p' + secrets.token_hex(4)
                    c.execute('insert into products(id,grp,color,name_uz,name_ru,price,stock,free,img,desc_uz,desc_ru) values(?,?,?,?,?,?,?,?,?,?,?)',
                        (pid, pid, '', name, text(d.get('name_ru')) or name, price, stock, 1 if d.get('free') else 0, '', text(d.get('desc_uz'), 2000), text(d.get('desc_ru'), 2000) or text(d.get('desc_uz'), 2000)))
                    c.commit()
                    return self.send(200, {'ok': 1, 'id': pid})
                elif p == '/api/admin/sort':
                    for n, i in enumerate(d['ids']): c.execute('update products set pos=? where id=?', (n, str(i)))
                elif p == '/api/admin/hide':
                    c.execute('update products set hidden=? where id=?', (1 if d.get('hidden') else 0, d['id']))
                elif p == '/api/admin/photo-delete':
                    r = c.execute('select photos from products where id=?', (d['id'],)).fetchone()
                    if not r: raise Err(400, 'photo')
                    c.execute('update products set photos=? where id=?', (','.join(x for x in (r['photos'] or '').split(',') if x and x != d.get('name')), d['id']))
                elif p == '/api/admin/orderedit':
                    o = by_id(c, d['id'])
                    address = text(d.get('address'), 400)
                    if not o or not address: raise Err(400, 'fields')
                    c.execute('update orders set address=?, note=? where id=?', (address, text(d.get('note'), 300), o['id']))
                    c.commit()
                    sync_card(o['id'])
                elif p == '/api/admin/seller':
                    pw = str(d.get('password', ''))
                    if pw:
                        if len(pw) < 8: raise Err(400, 'short')
                        salt, h = setting(c, 'pw').split(':')
                        if hmac.compare_digest(h, pwhash(pw, salt)): raise Err(400, 'same')
                        salt = secrets.token_hex(16); put(c, 'pw2', salt + ':' + pwhash(pw, salt))
                    else: c.execute("delete from settings where k='pw2'")
                    for t in [t for t, v in SESSIONS.items() if v[1] == 'seller']: del SESSIONS[t]
                elif p == '/api/admin/product':
                    price, sale, stock = money(d['price']), money(d.get('sale') or 0), money(d['stock'])
                    if sale >= price > 0: raise Err(400, 'sale')
                    c.execute('update products set price=?,sale=?,stock=?,name_uz=?,name_ru=?,desc_uz=?,desc_ru=? where id=?',
                        (price, sale, stock, text(d['name_uz']), text(d['name_ru']), text(d['desc_uz'], 2000), text(d['desc_ru'], 2000), d['id']))
                elif p == '/api/admin/photo':
                    raw, ext = image(d['data'], 5_000_000)
                    r = c.execute('select img, photos from products where id=?', (d['id'],)).fetchone()
                    if not r: raise Err(400, 'photo')
                    extra = [x for x in (r['photos'] or '').split(',') if x]
                    add = d.get('add') and r['img']
                    if add and len(extra) >= 8: raise Err(400, 'full')
                    name = f"{d['id']}-{secrets.token_hex(4)}.{ext}"
                    with open(os.path.join(IMG, name), 'wb') as h: h.write(raw)
                    if add: c.execute('update products set photos=? where id=?', (','.join(extra + [name]), d['id']))
                    else: c.execute('update products set img=? where id=?', (name, d['id']))
                elif p == '/api/admin/review':
                    raw, ext = image(d['data'], 4_000_000)
                    if len(media()['reviews']) >= MAX_REVIEWS: raise Err(400, 'full')
                    with open(os.path.join(media_dir(), f'review-{secrets.token_hex(4)}.{ext}'), 'wb') as h: h.write(raw)
                elif p == '/api/admin/media-delete':
                    m = media()
                    if d.get('name') not in [m['video'], *m['reviews']] or not d.get('name'): raise Err(400, 'photo')
                    os.remove(os.path.join(media_dir(), d['name']))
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
                    if not o: raise Err(400, 'status')
                    set_status(c, o, d.get('status'), text(d.get('track'), 300))
                else: raise Err(404, 'path')
            self.send(200, {'ok': 1})
        except Err as e: self.send(e.code, e.body)
        except (ValueError, KeyError, TypeError, AttributeError, sqlite3.Error): self.send(400, {'error': 'bad'})

init()
threading.Thread(target=card_worker, daemon=True).start()
if __name__ == '__main__':
    threading.Thread(target=refresh_bot, daemon=True).start()
    threading.Thread(target=backup_worker, daemon=True).start()
    ThreadingHTTPServer((os.environ.get('HOST', '127.0.0.1'), int(os.environ.get('PORT', 8080))), H).serve_forever()
