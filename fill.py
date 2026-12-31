# Instagramdagi postlardan olingan ta'riflar. Faqat hali tahrirlanmagan matnni almashtiradi.
import sqlite3, server
D = {
 'o2': "«Oilaviy salomatlik» to'plami, premium sovg'a qadog'ida.\n\nIchida:\n• vodorodli suv generator-butilkasi\n• ingalatsiya trubkasi\n• bo'yinga osiladigan portativ havo filtri\n\nOta-ona va faol insonlar uchun sovg'a.\n1 yil kafolat.",
 'massaj': "Zerda «HADIYA» massaj to'plami: 5 xil massaj apparati bitta nafis qadoqda.\n\nTug'ilgan kun, bayram yoki shunchaki xursand qilish uchun. Ota-onangizga mehr va e'tibor ifodasi.\n1 yil kafolat.",
 'vanna': "Oyoqlar uchun gidromassaj vannasi: uyda iliq suvli massaj.\n\nOta-onangizga mehr, e'tibor va yoqimli dam olish hadya qiling.",
}
old = {r[0]: r[3] for r in server.SEED}
c = sqlite3.connect('/var/lib/shoxona/shop.db', timeout=10)
n = sum(c.execute('update products set desc_uz=? where id=? and desc_uz=?', (t, i, old[i])).rowcount for i, t in D.items())
if not c.execute("select v from settings where k='delivery' and v<>''").fetchone():
    c.execute("delete from settings where k='delivery'")
    c.execute("insert into settings(k,v) values('delivery',?)", ("Yetkazib berish va servis bepul.",))
c.commit()
print('descriptions updated:', n, '| delivery:', c.execute("select v from settings where k='delivery'").fetchone()[0])
