# Katalogda yozuvsiz rasm, poster esa tovar ichida. Qayta ishga tushsa ham zarar qilmaydi.
import os, shutil, sqlite3
DATA = os.environ['DATA']
c = sqlite3.connect(os.path.join(DATA, 'shop.db'), timeout=10)
n = 0
for pid, img, photos in c.execute('select id, img, photos from products').fetchall():
    if img != pid + '-post.jpg': continue
    f = pid + '-clean.jpg'
    shutil.copy(os.path.join('img', f), os.path.join(DATA, 'img', f))
    extra = [x for x in (photos or '').split(',') if x and x != img]
    c.execute('update products set img=?, photos=? where id=?', (f, ','.join([img] + extra), pid)); n += 1
c.commit()
print(n, 'photos changed')
