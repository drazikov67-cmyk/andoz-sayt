#!/usr/bin/env python3
"""Shoxona Hadya do'koni: stdlib only. python3 server.py  (PORT env, default 8080)"""
import base64, hashlib, hmac, json, os, queue, re, secrets, sqlite3, threading, time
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

PHONE = '+998999982442'
# id, name, price (0 = not set yet), img, description, who it is for
SEED = [
 ('o2',"Oilaviy salomatlik O₂ to'plami",'o2.jpg',"Vodorodli suv tayyorlash uchun to'plam, premium qutida.",'ota,yaqin'),
 ('zerda','ZERDA Premium aqlli idish','zerda.jpg','Vodorodli suv tayyorlovchi aqlli idish.','ustoz,yaqin'),
 ('vanna','Oyoqlar uchun gidro vanna','vanna.jpg','Uyda oyoqlar uchun iliq suvli massaj.','ota'),
 ('massaj',"Premium massaj to'plami",'massaj.jpg',"Ota-onangizga mehr va e'tibor ifodasi.",'ota'),
 ('baxila','Baxila kiydirish apparati','baxila.jpg',"Gigiyena va tozalik sovg'asi.",'ustoz,yaqin'),
 ('andoz','ANDOZ portativ espresso apparati','andoz.jpg',"Yo'lda ham espresso.",'ustoz,yaqin'),
]
TAGS = ('ota', 'ustoz', 'yaqin')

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
        for col, kind in (('hidden', 'int default 0'), ('photos', "text default ''"), ('tags', "text default ''"), ('inside', "text default ''")):
            if col not in cols: c.execute(f'alter table products add column {col} {kind}')
        for pid, name, img, desc, tags in SEED:
            c.execute('insert or ignore into products(id,grp,color,name_uz,name_ru,price,free,img,desc_uz,desc_ru,tags) values(?,?,?,?,?,0,0,?,?,?,?)',
                      (pid, pid, '', name, name, img, desc, desc, tags))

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

def tags(d):
    return ','.join(t for t in TAGS if d.get('tag_' + t))

class Err(Exception):
    def __init__(self, code, key, **extra): self.code, self.body = code, {'error': key, **extra}

TG_API = os.environ.get('TG_API', 'https://api.telegram.org')
SITE = os.environ.get('SITE', 'https://shoxonahadya.uz')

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

def owners(c):
    """Every chat that gets the orders: the connected one plus people added next to it."""
    return [x for x in dict.fromkeys([setting(c, 'tg_chat'), *setting(c, 'tg_more').split(',')]) if x]

def notify(msg):
    with db() as c: token, chats = setting(c, 'tg_token'), owners(c)
    for chat in chats if token else []: send_tg(token, chat, msg)

def cards(o):
    """orders.msg: 'chat:message_id:receipt' for each owner, joined with ';'."""
    return {p[0]: (p[1], p[2]) for p in ((e + '::').split(':') for e in (o['msg'] or '').split(';')) if p[0]}

def keep_card(oid, chat, mid, shown):
    with db() as c:
        have = cards(by_id(c, oid))
        have[chat] = (str(mid), shown)
        c.execute('update orders set msg=? where id=?', (';'.join(f'{k}:{v[0]}:{v[1]}' for k, v in have.items()), oid))

CUSTOMER = {'uz': {
        'new': "✅ Buyurtma #{id} qabul qilindi. Jami: {sum} so'm.\n1 soat ichida to'lab, chekni yuklang.",
        'receipt': "🧾 Buyurtma #{id}: chek qabul qilindi, to'lov tekshirilmoqda.",
        'paid': "💰 Buyurtma #{id}: to'lov tasdiqlandi. Tez orada yo'lga chiqadi.",
        'partial': "⚠️ Buyurtma #{id}: to'lov chala. 24 soat ichida qolganini o'tkazib, chekni yuklang.",
        'sent': "🚚 Buyurtma #{id} yo'lga chiqdi.", 'done': "🎉 Buyurtma #{id} yetkazildi. Rahmat!",
        'cancel': "Buyurtma #{id} bekor qilindi. Savol bo'lsa: " + PHONE,
        'expired': "Buyurtma #{id}: to'lov muddati tugadi, bron bekor qilindi. Pul o'tkazgan bo'lsangiz: " + PHONE,
        'open': "Buyurtmani ko'rish", 'track': "Kuryerni kuzatish: ", 'shop': "Do'kon",
        'hello': "Assalomu alaykum! Shoxona Hadya botiga xush kelibsiz. Do'konni quyidagi tugma bilan oching."}}

def map_link(loc):
    lat, lon = loc.split(',')
    return f'https://yandex.uz/maps/?pt={lon},{lat}&z=17&l=map'

def web_button(text_, url):
    return {'inline_keyboard': [[{'text': text_, 'web_app': {'url': url}}]]}

def tell(c, o, event):
    """Status message to the customer, if their Telegram is linked to this order."""
    token = setting(c, 'tg_token')
    if not token or not o['tg']: return
    t = CUSTOMER['uz']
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

# ---- Owner's buttons inside the bot ----
STATUS_UZ = {'new': "🆕 Yangi, to'lov kutilmoqda", 'partial': "⚠️ To'lov chala", 'paid': "💰 To'langan", 'sent': "🚚 Yo'lda",
             'done': "✅ Yetkazildi", 'cancel': "❌ Bekor qilingan", 'expired': "⌛ Muddati tugagan"}
BUTTON = {'paid': "💰 To'lov keldi", 'partial': "⚠️ Chala to'lov", 'sent': "🚚 Yo'lga chiqdi", 'done': "✅ Yetkazildi"}
NEXT = {'new': ('paid', 'partial'), 'partial': ('paid',), 'paid': ('sent',), 'sent': ('done',), 'expired': ('paid',)}
LIST = '📋 Buyurtmalar'
OWNER_KEYS = {'keyboard': [[{'text': LIST}]], 'resize_keyboard': True, 'is_persistent': True}

def next_steps(o):
    return NEXT.get(o['status'], ())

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
        head = '🧾 Chek yuklandi. Bank ilovasida tekshiring.' if o['receipt'] else '🎁 Yangi buyurtma'
    kind = 'Buyurtma'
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
        o, token, chats = by_id(c, oid), setting(c, 'tg_token'), owners(c)
    if not o or not token: return
    for chat in chats: draw_for(o, oid, token, chat, create)

def draw_for(o, oid, token, chat, create):
    mid, shown = cards(o).get(chat, ('', ''))
    have = mid.isdigit()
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
    keep_card(oid, chat, sent['message_id'], shown)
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
    if not chat or chat not in owners(c): return answer()
    part = str(q.get('data', '')).split(':')
    if len(part) < 2 or not part[1].isdigit(): return answer()
    expire(c)
    c.commit()
    o = by_id(c, part[1])
    if not o: return answer('Buyurtma topilmadi', True)
    note, alert, markup = '', False, None
    if chat not in cards(o) and mid:
        c.commit()
        keep_card(o['id'], chat, mid, (o['receipt'] or '') if 'photo' in m else '')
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
        if m and str(chat.get('id')) in owners(c) and not str(m.get('text', '')).startswith('/start ') and owner_message(c, token, str(chat['id']), m): return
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
            return send_tg(token, cid, "✅ Shoxona Hadya sayti ulandi. Buyurtmalar shu yerga keladi.", reply_markup=OWNER_KEYS)
        add = setting(c, 'tg_add')
        if add and hmac.compare_digest(arg.encode(), add.encode()):
            if cid not in owners(c): put(c, 'tg_more', ','.join(filter(None, [setting(c, 'tg_more'), cid])))
            c.execute("delete from settings where k='tg_add'")
            c.commit()
            return send_tg(token, cid, "✅ Siz qo'shildingiz. Yangi buyurtmalar sizga ham keladi.", reply_markup=OWNER_KEYS)
        linked = re.fullmatch(r'o(\d+)_([\w-]+)', arg)
        if linked:
            try: o = find(c, linked[1], linked[2])
            except Err: o = None
            if o and o['kind'] == 'shop':
                c.execute('update orders set tg=? where id=?', (cid, o['id']))
                c.commit()
                o = find(c, o['id'], o['token'])
                return tell(c, o, o['status'] if o['status'] != 'new' else 'receipt' if o['receipt'] else 'new')
        t = CUSTOMER['uz']
    def run():
        try:   # also replaces whatever button and keyboard an older service left in this chat
            tg(token, 'setChatMenuButton', chat_id=int(cid), menu_button={'type': 'web_app', 'text': t['shop'], 'web_app': {'url': SITE}})
            tg(token, 'sendMessage', chat_id=cid, text='🎁 Shoxona Hadya', reply_markup={'remove_keyboard': True})
            tg(token, 'sendMessage', chat_id=cid, text=t['hello'], reply_markup=web_button(t['shop'], SITE))
        except Err: print('telegram send failed', flush=True)
    threading.Thread(target=run, daemon=True).start()

def about(o):
    lines = ''.join(f"\n• {l['name']} × {l['qty']}" for l in json.loads(o['items']))
    where = o['address'] + (f"\n📍 {map_link(o['loc'])}" if o['loc'] else '')
    if o['note']: lines += '\n💌 ' + o['note']
    return f"{o['name']}, {o['phone']}\n{where}{lines}" + f"\nJami: {o['total']:,} so'm".replace(',', ' ')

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
    if d.get('mode') == 'add':
        if not setting(c, 'tg_title').startswith('shaxsiy'): raise Err(400, 'first')
        code = secrets.token_hex(8)
        put(c, 'tg_add', code)
        return {'link': f'https://t.me/{bot}?start={code}'}
    if d.get('mode') == 'drop':
        c.execute("delete from settings where k in ('tg_more','tg_add')")
        return {'ok': 1}
    if d.get('mode') == 'me':
        if not setting(c, 'tg_title').startswith('shaxsiy'):
            code = secrets.token_hex(8)
            put(c, 'tg_code', code)
            return {'link': f'https://t.me/{bot}?start={code}'}
    elif setting(c, 'tg_group'):
        put(c, 'tg_chat', setting(c, 'tg_group')); put(c, 'tg_title', setting(c, 'tg_group_title'))
        c.execute("delete from settings where k in ('tg_more','tg_add')")
    elif setting(c, 'tg_title').startswith('shaxsiy') or not setting(c, 'tg_chat'): raise Err(400, 'nogroup')
    tg(token, 'sendMessage', chat_id=setting(c, 'tg_chat'), text="✅ Shoxona Hadya sayti ulandi. Buyurtmalar shu yerga keladi.")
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
            'receipt': bool(o['receipt']), 'track': o['track'], 'linked': bool(o['tg']), 'bot': setting(c, 'tg_bot'),
            'card': setting(c, 'card'), 'holder': setting(c, 'holder'),
            'items': [{k: l[k] for k in ('id', 'name', 'qty', 'price') if k in l} for l in json.loads(o['items'])]}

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
    name, phone, addr = text(d.get('name'), 80), text(d.get('phone'), 30), text(d.get('address'), 400)
    wish, kind = text(d.get('wish'), 300), 'shop'
    if not name or len(re.sub(r'\D', '', phone)) < 9 or not addr: raise Err(400, 'fields')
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
                if not price: raise Err(400, 'qty')
                c.execute('update products set stock=stock-? where id=?', (q, pid))
                lines.append({'id': pid, 'name': p['name_uz'] + '', 'qty': q, 'price': price})
                total += q * price
        now, token = int(time.time()), secrets.token_urlsafe(16)
        n = c.execute('insert into orders(ts,kind,name,phone,address,items,total,token,deadline) values(?,?,?,?,?,?,?,?,?)',
            (now, kind, name, phone, addr, json.dumps(lines, ensure_ascii=False), total, token, now + PAY_TIME if kind == 'shop' else None)).lastrowid
        c.commit()
        ORDERS_BY_IP[ip] = recent + [time.time()]
        src = d.get('src') if d.get('src') in SOURCES else "To'g'ridan-to'g'ri"
        if d.get('tg') and init_data_user(c, d.get('tg')) and d.get('src') not in SOURCES: src = 'Telegram'
        c.execute('update orders set tg=?, lang=?, src=?, note=? where id=?', (init_data_user(c, d.get('tg')), 'uz', src, wish, n))
        c.commit()
        o = find(c, n, token)
        tell(c, o, 'new')
        sync_card(n, True)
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
        return bool(t) and SESSIONS.get(t.value, (0, ''))[0] > time.time()

    def owner(self):
        return self.admin() and SESSIONS[SimpleCookie(self.headers.get('Cookie', ''))['s'].value][1] == 'owner'

    def do_GET(self):
        path = self.path.split('?')[0]
        if path == '/api/info':
            with db() as c: return self.send(200, {k: setting(c, k) for k in ('card', 'holder', 'delivery')})
        if path == '/api/products':
            with LOCK, db() as c:
                expire(c)
                return self.send(200, [dict(r) for r in c.execute('select * from products where not ifnull(hidden,0)')])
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
                return self.send(200, {'role': 'owner', 'products': [dict(r) for r in c.execute('select * from products')],
                    'orders': orders, 'card': setting(c, 'card'), 'holder': setting(c, 'holder'), 'delivery': setting(c, 'delivery'), 'seller': bool(setting(c, 'pw2')),
                    'telegram': setting(c, 'tg_title') if setting(c, 'tg_chat') else None,
                    'more': len([x for x in setting(c, 'tg_more').split(',') if x])})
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
                    c.execute('update products set tags=?, inside=? where id=?', (tags(d), text(d.get('inside'), 2000), pid))
                    c.commit()
                    return self.send(200, {'ok': 1, 'id': pid})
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
                        (price, sale, stock, text(d['name_uz']), text(d['name_uz']), text(d['desc_uz'], 2000), text(d['desc_uz'], 2000), d['id']))
                    c.execute('update products set tags=?, inside=? where id=?', (tags(d), text(d.get('inside'), 2000), d['id']))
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
                elif p == '/api/admin/delivery':
                    put(c, 'delivery', text(d.get('delivery'), 600))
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
