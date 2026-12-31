# Egasi yuborgan rasmlar va 3 ta yangi tovar. Qayta ishga tushsa ham zarar qilmaydi.
import os, shutil, sqlite3
DATA = os.environ['DATA']
c = sqlite3.connect(os.path.join(DATA, 'shop.db'), timeout=10)
NEW = [
 ('oyoq', 'Oyoq massajori', "Hamyonbop variant.\nOta-onangizga mehr: uyda oyoq massaji.", 'ota'),
 ('oyoq6', '6 funksiyali oyoq massajori', "Premium variant, 6 funksiyali.\nOta-onangiz uchun e'tiborli sovg'a.", 'ota'),
 ('quti', "Bayram sovg'a qutisi", "Bayram uchun bezakli sovg'a qutisi, qizil va yashil rangda.\nQutini ochmaguncha, ichidagi sir sizniki.", 'ota,ustoz,yaqin'),
]
for pid, name, desc, tags in NEW:
    c.execute("insert or ignore into products(id,grp,color,name_uz,name_ru,price,stock,free,img,desc_uz,desc_ru,tags) values(?,?,'',?,?,0,0,0,'',?,?,?)",
              (pid, pid, name, name, desc, desc, tags))
for pid in ('o2', 'zerda', 'vanna', 'massaj', 'baxila', 'andoz', 'oyoq', 'oyoq6', 'quti'):
    f = pid + '-post.jpg'
    shutil.copy(os.path.join('img', f), os.path.join(DATA, 'img', f))
    c.execute('update products set img=? where id=?', (f, pid))
c.execute("update products set desc_uz=desc_uz||? where id='baxila' and desc_uz not like '%100 dona%'", ("\nSovg'aga 100 dona baxila.",))
c.commit()
print(len(c.execute('select id from products').fetchall()), 'products,', c.execute("select count(*) from products where img like '%-post.jpg'").fetchone()[0], 'photos set')
