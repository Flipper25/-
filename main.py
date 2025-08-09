import os, time, threading, sqlite3
from pathlib import Path
import requests
import telebot
from telebot import types
from dotenv import load_dotenv

load_dotenv('.env')

BOT_TOKEN = os.getenv('TELEGRAM_BOT_TOKEN')
ADMIN_ID = int(os.getenv('ADMIN_ID','0'))
CRYPTOPAY_TOKEN = os.getenv('CRYPTOPAY_TOKEN')
TINKOFF_TERMINAL = os.getenv('TINKOFF_TERMINAL')
TINKOFF_SECRET = os.getenv('TINKOFF_SECRET')
POLL_INTERVAL = int(os.getenv('POLL_INTERVAL','5'))
POLL_TIMEOUT = int(os.getenv('POLL_TIMEOUT','600'))  # seconds

if not BOT_TOKEN:
    raise SystemExit("Set TELEGRAM_BOT_TOKEN in .env or environment")

bot = telebot.TeleBot(BOT_TOKEN)
DB = 'data.db'
lock = threading.Lock()

def init_db():
    with lock:
        conn = sqlite3.connect(DB, check_same_thread=False)
        cur = conn.cursor()
        cur.execute('CREATE TABLE IF NOT EXISTS standard_files (id INTEGER PRIMARY KEY, path TEXT UNIQUE)')
        cur.execute('CREATE TABLE IF NOT EXISTS premium_keys (id INTEGER PRIMARY KEY, key TEXT UNIQUE)')
        cur.execute('CREATE TABLE IF NOT EXISTS orders (id INTEGER PRIMARY KEY, user_id INTEGER, product TEXT, price INTEGER, status TEXT DEFAULT "pending", provider TEXT, provider_id TEXT, file TEXT, key TEXT, created_at INTEGER)')
        conn.commit(); conn.close()

def seed():
    with lock:
        conn = sqlite3.connect(DB, check_same_thread=False); cur = conn.cursor()
        p = Path('data/standard')
        if p.exists():
            for f in sorted(p.iterdir()):
                if f.is_file():
                    cur.execute('INSERT OR IGNORE INTO standard_files(path) VALUES(?)', (str(f),))
        pk = Path('data/premium.txt')
        if pk.exists():
            for line in pk.read_text(encoding='utf-8').splitlines():
                line=line.strip()
                if line:
                    cur.execute('INSERT OR IGNORE INTO premium_keys(key) VALUES(?)', (line,))
        conn.commit(); conn.close()

def pop_standard():
    with lock:
        conn = sqlite3.connect(DB, check_same_thread=False); cur = conn.cursor()
        cur.execute('SELECT id,path FROM standard_files ORDER BY id LIMIT 1'); r = cur.fetchone()
        if not r: conn.close(); return None
        cur.execute('DELETE FROM standard_files WHERE id=?', (r[0],)); conn.commit(); conn.close()
        return {'id': r[0], 'path': r[1]}

def pop_premium():
    with lock:
        conn = sqlite3.connect(DB, check_same_thread=False); cur = conn.cursor()
        cur.execute('SELECT id,key FROM premium_keys ORDER BY id LIMIT 1'); r = cur.fetchone()
        if not r: conn.close(); return None
        cur.execute('DELETE FROM premium_keys WHERE id=?', (r[0],)); conn.commit(); conn.close()
        return {'id': r[0], 'key': r[1]}

def create_order(user_id, product, price):
    with lock:
        conn = sqlite3.connect(DB, check_same_thread=False); cur = conn.cursor()
        cur.execute('INSERT INTO orders(user_id,product,price,created_at) VALUES(?,?,?,?)', (user_id, product, price, int(time.time())))
        oid = cur.lastrowid; conn.commit(); conn.close()
        return oid

# CryptoPay wrappers
def create_cryptopay_invoice(order_id, price, description):
    url = 'https://api.cryptopay.me/v2/merchant/invoices/create'
    headers = {'Authorization': f'Bearer {CRYPTOPAY_TOKEN}', 'Content-Type': 'application/json'}
    payload = {'amount': str(price), 'currency': 'RUB', 'order_id': str(order_id), 'description': description}
    try:
        r = requests.post(url, headers=headers, json=payload, timeout=15)
        data = r.json()
        invoice_id = data.get('id') or data.get('invoice_id') or data.get('data',{}).get('id')
        pay_url = data.get('payment_url') or data.get('invoice_url') or data.get('data',{}).get('payment_url')
        return invoice_id, pay_url
    except Exception as e:
        print('CryptoPay create error:', e)
        return None, None

def check_cryptopay_invoice(invoice_id):
    try:
        url = f'https://api.cryptopay.me/v2/merchant/invoices/{invoice_id}'
        headers = {'Authorization': f'Bearer {CRYPTOPAY_TOKEN}'}
        r = requests.get(url, headers=headers, timeout=10)
        data = r.json()
        status = data.get('status') or data.get('data',{}).get('status')
        return status
    except Exception as e:
        print('CryptoPay check error:', e)
        return None

# Tinkoff wrappers
def tinkoff_init(order_id, price, description):
    url = 'https://securepay.tinkoff.ru/v2/Init'
    payload = {
        'TerminalKey': TINKOFF_TERMINAL,
        'Amount': int(float(price)*100),
        'OrderId': str(order_id),
        'Description': description
    }
    try:
        r = requests.post(url, json=payload, timeout=15)
        data = r.json()
        payment_id = data.get('PaymentId') or data.get('paymentId')
        pay_url = data.get('PaymentURL') or data.get('PaymentUrl') or data.get('TerminalURL') or data.get('PaymentURL')
        return payment_id, pay_url
    except Exception as e:
        print('Tinkoff init error:', e)
        return None, None

def tinkoff_get_state(payment_id):
    url = 'https://securepay.tinkoff.ru/v2/GetState'
    payload = {'TerminalKey': TINKOFF_TERMINAL, 'PaymentId': payment_id}
    try:
        r = requests.post(url, json=payload, timeout=10)
        data = r.json()
        status = data.get('Status') or data.get('status')
        return status
    except Exception as e:
        print('Tinkoff get state error:', e)
        return None

def poll_payment_and_issue(order_id, provider, provider_id, user_id):
    start = time.time()
    timeout = POLL_TIMEOUT
    interval = POLL_INTERVAL
    while time.time() - start < timeout:
        status = None
        if provider == 'cryptopay':
            status = check_cryptopay_invoice(provider_id)
            if status and str(status).lower() == 'paid':
                issue_product_for_order(order_id, user_id)
                return True
        elif provider == 'tinkoff':
            st = tinkoff_get_state(provider_id)
            if st in ('CONFIRMED','AUTHORIZED','DEPOSITED','PAID'):
                issue_product_for_order(order_id, user_id)
                return True
        time.sleep(interval)
    with lock:
        conn = sqlite3.connect(DB, check_same_thread=False); cur = conn.cursor(); cur.execute('UPDATE orders SET status=? WHERE id=?', ('expired', order_id)); conn.commit(); conn.close()
    try:
        bot.send_message(user_id, 'Время на оплату истекло. Попробуйте создать новый заказ или свяжитесь с поддержкой.')
    except Exception:
        pass
    return False

def issue_product_for_order(order_id, user_id):
    conn = sqlite3.connect(DB, check_same_thread=False); cur = conn.cursor(); cur.execute('SELECT product FROM orders WHERE id=?', (order_id,)); r = cur.fetchone()
    if not r:
        conn.close(); return
    product = r[0]
    if product == 'standard':
        item = pop_standard()
        if not item:
            bot.send_message(user_id, 'Извините, конфиги закончились. Свяжитесь с поддержкой.')
            with lock:
                cur.execute('UPDATE orders SET status=? WHERE id=?', ('no_stock', order_id)); conn.commit(); conn.close()
            return
        with open(item['path'],'rb') as fh:
            bot.send_document(user_id, fh, caption='Ваш конфиг. Не передавайте третьим лицам.')
        cur.execute('UPDATE orders SET status=?, file=? WHERE id=?', ('done', item['path'], order_id)); conn.commit(); conn.close()
        bot.send_message(user_id, 'Инструкция по подключению отправлена в следующем сообщении.')
        send_instruction(user_id, product)
    else:
        item = pop_premium()
        if not item:
            bot.send_message(user_id, 'Извините, ключи закончились. Свяжитесь с поддержкой.')
            with lock:
                cur.execute('UPDATE orders SET status=? WHERE id=?', ('no_stock', order_id)); conn.commit(); conn.close()
            return
        bot.send_message(user_id, f'Ваш Premium ключ:\n{item["key"]}')
        cur.execute('UPDATE orders SET status=?, key=? WHERE id=?', ('done', item['key'], order_id)); conn.commit(); conn.close()
        send_instruction(user_id, product)

def send_instruction(user_id, product):
    if product == 'standard':
        text = ('🔧 Инструкция (Standard - WireGuard):\n\n'
                '1. Скачайте приложение WireGuard на устройство.\n'
                '2. В приложении нажмите "+", выберите "Импорт из файла" и загрузите полученный .conf.\n'
                '3. Включите профиль — готово.')
    else:
        text = ('🔧 Инструкция (Premium - VLESS):\n\n'
                '1. Скачайте приложение Karing или V2rayTun.\n'
                '2. В Karing: Настройки → Правила → Правила перенаправления → Auto Select.\n'
                '3. Профили → Добавить профиль → Импорт из буфера обмена → вставьте полученный ключ.\n'
                '4. На главной — включайте/отключайте профиль по необходимости.\n\n'
                'iOS Karing: https://apps.apple.com/ru/app/karing/id6472431552\n'
                'Android Karing: https://karing.app/en/download/\n'
                'V2RayTun (запасной): https://play.google.com/store/apps/details?id=com.v2raytun.android')
    bot.send_message(user_id, text)

def main_keyboard():
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton('📄 Стандарт — 1099₽', callback_data='buy_standard'))
    kb.add(types.InlineKeyboardButton('💎 Премиум — 2350₽', callback_data='buy_premium'))
    kb.add(types.InlineKeyboardButton('📖 Инструкция', callback_data='instr'))
    return kb

@bot.message_handler(commands=['start'])
def cmd_start(m):
    bot.send_message(m.chat.id, 'Привет! Выберите действие:', reply_markup=main_keyboard())

@bot.callback_query_handler(func=lambda call: True)
def cb(call):
    data = call.data
    if data == 'instr':
        bot.answer_callback_query(call.id)
        send_instruction(call.from_user.id, 'standard')
        return
    if data.startswith('buy_'):
        prod = data.split('_',1)[1]
        product = 'standard' if prod=='standard' else 'premium'
        price = 1099 if product=='standard' else 2350
        oid = create_order(call.from_user.id, product, price)
        kb = types.InlineKeyboardMarkup()
        kb.add(types.InlineKeyboardButton('Оплатить криптой (CryptoPay)', callback_data=f'pay_cp_{oid}'))
        kb.add(types.InlineKeyboardButton('Оплатить картой (Tinkoff СБП)', callback_data=f'pay_tk_{oid}'))
        bot.send_message(call.from_user.id, f'Создан заказ #{oid} — {product} — {price}₽. Выберите способ оплаты:', reply_markup=kb)
        bot.answer_callback_query(call.id)
        return
    if data.startswith('pay_cp_'):
        oid = int(data.split('_')[-1])
        invoice_id, pay_url = create_cryptopay_invoice(oid, get_order_price(oid), f'Order {oid}')
        if not invoice_id:
            bot.send_message(call.from_user.id, 'Ошибка создания счёта (CryptoPay). Попробуйте позже.')
            return
        with lock:
            conn = sqlite3.connect(DB, check_same_thread=False); cur = conn.cursor(); cur.execute('UPDATE orders SET provider=?, provider_id=? WHERE id=?', ('cryptopay', invoice_id, oid)); conn.commit(); conn.close()
        kb = types.InlineKeyboardMarkup()
        kb.add(types.InlineKeyboardButton('Открыть оплату', url=pay_url))
        kb.add(types.InlineKeyboardButton('Отменить', callback_data=f'cancel_{oid}'))
        bot.send_message(call.from_user.id, 'Откройте платёж по кнопке и завершите оплату. Статус будет проверен автоматически.', reply_markup=kb)
        threading.Thread(target=poll_payment_and_issue, args=(oid,'cryptopay', invoice_id, call.from_user.id), daemon=True).start()
        bot.answer_callback_query(call.id)
        return
    if data.startswith('pay_tk_'):
        oid = int(data.split('_')[-1])
        payment_id, pay_url = tinkoff_init(oid, get_order_price(oid), f'Order {oid}')
        if not payment_id:
            bot.send_message(call.from_user.id, 'Ошибка создания платёжной ссылки (Tinkoff). Попробуйте позже.')
            return
        with lock:
            conn = sqlite3.connect(DB, check_same_thread=False); cur = conn.cursor(); cur.execute('UPDATE orders SET provider=?, provider_id=? WHERE id=?', ('tinkoff', payment_id, oid)); conn.commit(); conn.close()
        kb = types.InlineKeyboardMarkup()
        kb.add(types.InlineKeyboardButton('Открыть оплату в приложении банка', url=pay_url))
        kb.add(types.InlineKeyboardButton('Отменить', callback_data=f'cancel_{oid}'))
        bot.send_message(call.from_user.id, 'Откройте платёж по кнопке и завершите оплату. Статус будет проверен автоматически.', reply_markup=kb)
        threading.Thread(target=poll_payment_and_issue, args=(oid,'tinkoff', payment_id, call.from_user.id), daemon=True).start()
        bot.answer_callback_query(call.id)
        return
    if data.startswith('cancel_'):
        oid = int(data.split('_')[-1])
        with lock:
            conn = sqlite3.connect(DB, check_same_thread=False); cur = conn.cursor(); cur.execute('UPDATE orders SET status=? WHERE id=?', ('cancelled', oid)); conn.commit(); conn.close()
        bot.answer_callback_query(call.id, 'Заказ отменён.')
        bot.send_message(call.from_user.id, 'Заказ отменён по вашей просьбе.')
        return

def get_order_price(order_id):
    conn = sqlite3.connect(DB, check_same_thread=False); cur = conn.cursor(); cur.execute('SELECT price FROM orders WHERE id=?', (order_id,)); r = cur.fetchone(); conn.close()
    return r[0] if r else 0

@bot.message_handler(commands=['addfile'])
def cmd_addfile(m):
    if m.from_user.id != ADMIN_ID:
        bot.reply_to(m, 'Только админ.')
        return
    if not m.reply_to_message or not m.reply_to_message.document:
        bot.reply_to(m, 'Reply to a file with /addfile')
        return
    doc = m.reply_to_message.document
    file_info = bot.get_file(doc.file_id)
    downloaded = bot.download_file(file_info.file_path)
    dest_dir = Path('data/standard'); dest_dir.mkdir(parents=True, exist_ok=True)
    dest_path = dest_dir / doc.file_name
    with open(dest_path, 'wb') as f:
        f.write(downloaded)
    with lock:
        conn = sqlite3.connect(DB, check_same_thread=False); cur = conn.cursor(); cur.execute('INSERT OR IGNORE INTO standard_files(path) VALUES(?)', (str(dest_path),)); conn.commit(); conn.close()
    bot.reply_to(m, f'Файл добавлен: {dest_path.name}')

@bot.message_handler(commands=['addkey'])
def cmd_addkey(m):
    if m.from_user.id != ADMIN_ID:
        bot.reply_to(m, 'Только админ.')
        return
    parts = m.text.split(maxsplit=1)
    if len(parts) < 2:
        bot.reply_to(m, 'Использование: /addkey <key_text>')
        return
    key = parts[1].strip()
    with lock:
        conn = sqlite3.connect(DB, check_same_thread=False); cur = conn.cursor(); cur.execute('INSERT OR IGNORE INTO premium_keys(key) VALUES(?)', (key,)); conn.commit(); conn.close()
    bot.reply_to(m, 'Ключ добавлен.')

@bot.message_handler(commands=['list'])
def cmd_list(m):
    if m.from_user.id != ADMIN_ID:
        bot.reply_to(m,'Только админ.')
        return
    conn = sqlite3.connect(DB, check_same_thread=False); cur = conn.cursor(); cur.execute('SELECT COUNT(*) FROM standard_files'); sf = cur.fetchone()[0]; cur.execute('SELECT COUNT(*) FROM premium_keys'); pk = cur.fetchone()[0]; conn.close()
    bot.reply_to(m, f'Standard files: {sf}\nPremium keys: {pk}')

@bot.message_handler(commands=['simpay'])
def cmd_simpay(m):
    if m.from_user.id != ADMIN_ID:
        bot.reply_to(m, 'Только админ.')
        return
    parts = m.text.split()
    if len(parts) < 2:
        bot.reply_to(m, 'Использование: /simpay <order_id>')
        return
    oid = int(parts[1])
    with lock:
        conn = sqlite3.connect(DB, check_same_thread=False); cur = conn.cursor(); cur.execute('UPDATE orders SET status=? WHERE id=?', ('paid', oid)); conn.commit(); conn.close()
    bot.reply_to(m, f'Заказ {oid} отмечен как оплаченный. Выполняю выдачу...')
    conn = sqlite3.connect(DB, check_same_thread=False); cur = conn.cursor(); cur.execute('SELECT user_id FROM orders WHERE id=?', (oid,)); r = cur.fetchone(); conn.close()
    if r:
        threading.Thread(target=issue_product_for_order, args=(oid, r[0]), daemon=True).start()

if __name__ == '__main__':
    init_db(); seed(); print('Bot starting with payment polling...'); bot.infinity_polling()