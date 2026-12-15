# -*- coding: utf-8 -*-
"""
Digital Shop — Telegram digital goods store
Python + requests + SQLite. No aiogram/telebot/PTB.

Install: py -m pip install requests
Run: py digital_shop_bot_production.py

Configure environment variables on your host:
BOT_TOKEN
XROCKET_API_TOKEN
XROCKET_WEBHOOK_SECRET
XROCKET_PUBLIC_WEBHOOK_URL (optional; public HTTPS webhook URL)
"""

import os
import hashlib
import hmac
import json
import logging
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from decimal import Decimal, InvalidOperation
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests

# --------------------------- SETTINGS ---------------------------------------
BOT_TOKEN = os.getenv("BOT_TOKEN")
OWNER_ID = 796141839

XROCKET_API_TOKEN = os.getenv("XROCKET_API_TOKEN")
XROCKET_WEBHOOK_SECRET = os.getenv("XROCKET_WEBHOOK_SECRET")
XROCKET_TESTNET = False
XROCKET_CURRENCY = "USDT"

XROCKET_WEBHOOK_HOST = "0.0.0.0"
XROCKET_WEBHOOK_PORT = int(os.getenv("PORT", "8088"))
XROCKET_WEBHOOK_PATH = "/xrocket-webhook"
XROCKET_PUBLIC_WEBHOOK_URL = os.getenv("XROCKET_PUBLIC_WEBHOOK_URL", "")

POLL_TIMEOUT = 25
DB_PATH = os.getenv("DB_PATH", "shop.sqlite3")
BOT_NAME = "Digital Shop"
CURRENCY = "USDT"
# ---------------------------------------------------------------------------

TG_API = f"https://api.telegram.org/bot{BOT_TOKEN}/" if BOT_TOKEN else None
XR_API = "https://pay.api.xrocket.exchange"

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s | %(levelname)s | %(message)s")
log = logging.getLogger("digital-shop")

db_lock = threading.RLock()
state_lock = threading.RLock()
user_states = {}
http = requests.Session()
broadcast_pool = ThreadPoolExecutor(max_workers=4)


def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def db():
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=30000")
    return con


def init_db():
    with db_lock, db() as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS shop_users(
            user_id INTEGER PRIMARY KEY, username TEXT, first_name TEXT,
            created_at TEXT NOT NULL, last_seen TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS admins(
            user_id INTEGER PRIMARY KEY, added_by INTEGER NOT NULL, added_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS products(
            id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '', price REAL NOT NULL,
            category TEXT NOT NULL DEFAULT 'Без категории', photo_file_id TEXT,
            delivery_mode TEXT NOT NULL DEFAULT 'both', active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS stock(
            id INTEGER PRIMARY KEY AUTOINCREMENT, product_id INTEGER NOT NULL,
            payload TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'available',
            order_id INTEGER, created_at TEXT NOT NULL,
            FOREIGN KEY(product_id) REFERENCES products(id)
        );
        CREATE TABLE IF NOT EXISTS orders(
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
            username TEXT, product_id INTEGER NOT NULL, quantity INTEGER NOT NULL DEFAULT 1,
            total REAL NOT NULL, status TEXT NOT NULL DEFAULT 'pending_payment',
            delivery_text TEXT, invoice_id TEXT, payment_url TEXT,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            FOREIGN KEY(product_id) REFERENCES products(id)
        );
        CREATE TABLE IF NOT EXISTS webhook_events(
            event_id TEXT PRIMARY KEY, received_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_products_active ON products(active);
        CREATE INDEX IF NOT EXISTS idx_stock_available ON stock(product_id,status,id);
        CREATE INDEX IF NOT EXISTS idx_orders_user ON orders(user_id,id);
        """)
        cols = {r["name"] for r in con.execute("PRAGMA table_info(orders)")}
        for name, typ in (("invoice_id", "TEXT"), ("payment_url", "TEXT")):
            if name not in cols:
                con.execute(f"ALTER TABLE orders ADD COLUMN {name} {typ}")
        con.execute("INSERT OR IGNORE INTO admins(user_id,added_by,added_at) VALUES(?,?,?)",
                    (OWNER_ID, OWNER_ID, now()))


def tg(method, data=None, files=None, timeout=18):
    if not TG_API:
        return {"ok": False}
    try:
        response = http.post(TG_API + method, data=data or {}, files=files, timeout=timeout)
        try:
            result = response.json()
        except ValueError:
            log.error("Telegram non-JSON response for %s: %s", method, response.text[:300])
            return {"ok": False}
        if not result.get("ok"):
            log.warning("Telegram %s: %s", method, result)
        return result
    except requests.RequestException:
        log.exception("Telegram API error: %s", method)
        return {"ok": False}


def send(chat_id, text, markup=None):
    payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML",
               "disable_web_page_preview": True}
    if markup:
        payload["reply_markup"] = json.dumps(markup, ensure_ascii=False)
    return tg("sendMessage", payload)


def send_photo(chat_id, photo, caption, markup=None):
    payload = {"chat_id": chat_id, "photo": photo, "caption": caption, "parse_mode": "HTML"}
    if markup:
        payload["reply_markup"] = json.dumps(markup, ensure_ascii=False)
    return tg("sendPhoto", payload)


def answer_cb(callback_id, text=""):
    tg("answerCallbackQuery", {"callback_query_id": callback_id, "text": text}, timeout=8)


def esc(value):
    return (str(value or "").replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def set_state(uid, value):
    with state_lock:
        user_states[uid] = value


def get_state(uid):
    with state_lock:
        return user_states.get(uid)


def pop_state(uid):
    with state_lock:
        return user_states.pop(uid, None)


def is_admin(uid):
    if uid == OWNER_ID:
        return True
    with db_lock, db() as con:
        return con.execute("SELECT 1 FROM admins WHERE user_id=?", (uid,)).fetchone() is not None


def main_keyboard():
    return {"keyboard": [[{"text": "🛍 Каталог"}, {"text": "📦 Мои заказы"}],
                         [{"text": "ℹ️ Помощь"}]], "resize_keyboard": True}


def admin_keyboard():
    rows = [
        [{"text": "➕ Добавить товар", "callback_data": "adm:add"}],
        [{"text": "📦 Товары", "callback_data": "adm:products"},
         {"text": "🧾 Заказы", "callback_data": "adm:orders"}],
        [{"text": "📣 Рассылка", "callback_data": "adm:broadcast"},
         {"text": "📊 Статистика", "callback_data": "adm:stats"}],
    ]
    if OWNER_ID:
        rows.append([{"text": "👥 Администраторы", "callback_data": "adm:admins"}])
    return {"inline_keyboard": rows}


def get_product(pid, active_only=True):
    query = "SELECT * FROM products WHERE id=?"
    if active_only:
        query += " AND active=1"
    with db_lock, db() as con:
        return con.execute(query, (pid,)).fetchone()


def stock_count(pid):
    with db_lock, db() as con:
        return con.execute("""SELECT COUNT(*) n FROM stock
            WHERE product_id=? AND status='available'""", (pid,)).fetchone()["n"]


def catalog(chat_id):
    with db_lock, db() as con:
        products = con.execute(
            "SELECT * FROM products WHERE active=1 ORDER BY id DESC"
        ).fetchall()
    if not products:
        send(chat_id, "Пока товаров нет. Загляни позже 🙂", main_keyboard())
        return
    send(chat_id, "🛍 <b>Каталог</b>\nВыбери товар:", main_keyboard())
    for p in products:
        extra = (f"\nСвободных кодов: {stock_count(p['id'])}"
                 if p["delivery_mode"] in ("auto", "both") else "")
        body = (f"<b>{esc(p['title'])}</b>\n{esc(p['description'])}\n\n"
                f"Категория: {esc(p['category'])}\n"
                f"Цена: <b>{p['price']:.2f} {CURRENCY}</b>{extra}")
        markup = {"inline_keyboard": [[{"text": "Купить",
                                        "callback_data": f"buy:{p['id']}"}]]}
        if p["photo_file_id"]:
            send_photo(chat_id, p["photo_file_id"], body, markup)
        else:
            send(chat_id, body, markup)


def create_order(user, pid):
    product = get_product(pid)
    if not product:
        return None, "Товар больше недоступен."
    if product["delivery_mode"] == "auto" and stock_count(pid) < 1:
        return None, "Этот товар временно закончился."
    stamp = now()
    with db_lock, db() as con:
        cur = con.execute("""INSERT INTO orders(user_id,username,product_id,quantity,total,
            status,created_at,updated_at) VALUES(?,?,?,1,?,'pending_payment',?,?)""",
            (user["id"], user.get("username"), pid, product["price"], stamp, stamp))
        return cur.lastrowid, None


def notify_admins(text, markup=None):
    with db_lock, db() as con:
        ids = [r["user_id"] for r in con.execute("SELECT user_id FROM admins")]
    for uid in set(ids + [OWNER_ID]):
        send(uid, text, markup)


def show_order_admin(order_id):
    with db_lock, db() as con:
        o = con.execute("""SELECT o.*,p.title FROM orders o
            JOIN products p ON p.id=o.product_id WHERE o.id=?""", (order_id,)).fetchone()
    if not o:
        return
    body = (f"🧾 <b>Заказ #{o['id']}</b>\nТовар: {esc(o['title'])}\n"
            f"Покупатель: <code>{o['user_id']}</code>\n"
            f"Username: @{esc(o['username'] or 'не указан')}\n"
            f"Сумма: <b>{o['total']:.2f} {CURRENCY}</b>\n"
            f"Статус: {esc(o['status'])}")
    buttons = [[{"text": "✉️ Выдать вручную", "callback_data": f"deliver:{order_id}"}]]
    if o["status"] == "pending_payment":
        buttons.append([{"text": "❌ Отклонить", "callback_data": f"reject:{order_id}"}])
    notify_admins(body, {"inline_keyboard": buttons})


def xrocket_request(method, path, payload=None):
    if not XROCKET_API_TOKEN:
        return None, "Не задана переменная XROCKET_API_TOKEN."
    try:
        response = http.request(method, XR_API + path,
            headers={"Authorization": f"Bearer {XROCKET_API_TOKEN}",
                     "Content-Type": "application/json"},
            json=payload, timeout=18)
        try:
            data = response.json()
        except ValueError:
            data = {"message": response.text[:400]}
        if not 200 <= response.status_code < 300:
            log.error("xRocket HTTP %s: %s", response.status_code, data)
            if response.status_code == 401:
                return None, "xRocket HTTP 401: проверь новый Pay API Token и production-среду."
            return None, f"xRocket HTTP {response.status_code}: {esc(data)}"
        return data, None
    except requests.RequestException as exc:
        log.exception("xRocket request failed")
        return None, f"Ошибка соединения с xRocket: {esc(exc)}"


def create_xrocket_invoice(order_id):
    with db_lock, db() as con:
        row = con.execute("""SELECT o.*,p.title FROM orders o
            JOIN products p ON p.id=o.product_id WHERE o.id=?""", (order_id,)).fetchone()
    if not row:
        return None, "Заказ не найден."
    payload = {
        "priceAmount": str(Decimal(str(row["total"])).quantize(Decimal("0.01"))),
        "priceCurrency": XROCKET_CURRENCY,
        "description": f"Заказ #{order_id}: {row['title']}",
        "clientInvoiceId": f"shop_order_{order_id}"
    }
    if XROCKET_PUBLIC_WEBHOOK_URL:
        payload["callback"] = {
            "callbackUrl": XROCKET_PUBLIC_WEBHOOK_URL,
            "payload": {"orderId": str(order_id)}
        }
    data, error = xrocket_request("POST", "/api/v1/invoices", payload)
    if error:
        return None, error
    invoice = data.get("data", data) if isinstance(data, dict) else {}
    invoice_id = invoice.get("id")
    links = invoice.get("links") or {}
    pay_url = links.get("telegramBotLink") or invoice.get("url")
    if not invoice_id or not pay_url:
        log.error("Unexpected xRocket invoice response: %s", data)
        return None, "Ответ xRocket имеет неизвестный формат. Сверь поля ответа с актуальной документацией."
    with db_lock, db() as con:
        con.execute("""UPDATE orders SET invoice_id=?,payment_url=?,updated_at=?
            WHERE id=?""", (str(invoice_id), pay_url, now(), order_id))
    return pay_url, None


def deliver_order(order_id, delivery_text, admin_chat_id):
    with db_lock, db() as con:
        order = con.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
        if not order:
            send(admin_chat_id, "Заказ не найден.")
            return
        if order["status"] not in ("paid_waiting_delivery", "pending_payment"):
            send(admin_chat_id, "Этот заказ уже обработан или выдан.")
            return
        con.execute("""UPDATE orders SET status='delivered',delivery_text=?,updated_at=?
            WHERE id=?""", (delivery_text, now(), order_id))
    send(order["user_id"], f"🎉 <b>Твой заказ #{order_id} готов!</b>\n\n{esc(delivery_text)}",
         main_keyboard())
    send(admin_chat_id, f"✅ Заказ #{order_id} выдан покупателю.")


def fulfill_paid_order(order_id):
    with db_lock, db() as con:
        order = con.execute("""SELECT o.*,p.title,p.delivery_mode FROM orders o
            JOIN products p ON p.id=o.product_id WHERE o.id=?""", (order_id,)).fetchone()
        if not order or order["status"] not in ("pending_payment", "paid_waiting_delivery"):
            return
        payload = None
        auto = False
        if order["delivery_mode"] in ("auto", "both"):
            stock = con.execute("""SELECT * FROM stock WHERE product_id=?
                AND status='available' ORDER BY id LIMIT 1""",
                (order["product_id"],)).fetchone()
            if stock:
                con.execute("UPDATE stock SET status='sold',order_id=? WHERE id=?",
                            (order_id, stock["id"]))
                con.execute("""UPDATE orders SET status='delivered',delivery_text=?,updated_at=?
                    WHERE id=?""", (stock["payload"], now(), order_id))
                payload = stock["payload"]
                auto = True
            else:
                con.execute("UPDATE orders SET status='paid_waiting_delivery',updated_at=? WHERE id=?",
                            (now(), order_id))
        else:
            con.execute("UPDATE orders SET status='paid_waiting_delivery',updated_at=? WHERE id=?",
                        (now(), order_id))
        user_id = order["user_id"]
        title = order["title"]
    if auto:
        send(user_id, f"🎉 <b>Оплата заказа #{order_id} подтверждена!</b>\n"
                      f"Товар: {esc(title)}\n\nТвои данные:\n<code>{esc(payload)}</code>",
             main_keyboard())
        notify_admins(f"✅ Заказ #{order_id} оплачен и выдан автоматически.")
    else:
        send(user_id, f"✅ Оплата заказа #{order_id} подтверждена. Заказ передан на выдачу.",
             main_keyboard())
        notify_admins(f"💳 Заказ #{order_id} оплачен. Требуется ручная выдача.",
                      {"inline_keyboard": [[{"text": "✉️ Выдать товар",
                                            "callback_data": f"deliver:{order_id}"}]]})


def customer_orders(uid, chat_id):
    with db_lock, db() as con:
        rows = con.execute("""SELECT o.*,p.title FROM orders o JOIN products p
            ON p.id=o.product_id WHERE o.user_id=? ORDER BY o.id DESC LIMIT 15""",
            (uid,)).fetchall()
    if not rows:
        send(chat_id, "У тебя пока нет заказов.", main_keyboard())
        return
    lines = ["📦 <b>Твои заказы</b>"]
    for r in rows:
        lines.append(f"\n<b>#{r['id']}</b> — {esc(r['title'])}\n"
                     f"Сумма: {r['total']:.2f} {CURRENCY}\nСтатус: {esc(r['status'])}")
        if r["delivery_text"]:
            lines.append(f"\nВыдача: {esc(r['delivery_text'])}")
        if r["payment_url"] and r["status"] == "pending_payment":
            lines.append(f'\n<a href="{esc(r["payment_url"])}">Открыть оплату</a>')
    send(chat_id, "\n".join(lines), main_keyboard())


def start_add_product(uid, chat):
    set_state(uid, {"step": "add_title"})
    send(chat, "Введи название товара:")


def start_admins(chat):
    with db_lock, db() as con:
        rows = con.execute("SELECT user_id FROM admins ORDER BY user_id").fetchall()
    body = "👥 <b>Администраторы</b>\n\n" + "\n".join(
        f"• <code>{r['user_id']}</code>" +
        (" — владелец" if r["user_id"] == OWNER_ID else "") for r in rows)
    send(chat, body, {"inline_keyboard": [
        [{"text": "➕ Добавить", "callback_data": "admins:add"}],
        [{"text": "➖ Удалить", "callback_data": "admins:remove"}],
        [{"text": "↩️ Назад", "callback_data": "adm:home"}]
    ]})


def save_product(uid, chat):
    s = get_state(uid)
    if not s:
        return
    with db_lock, db() as con:
        cur = con.execute("""INSERT INTO products(title,description,price,category,photo_file_id,
            delivery_mode,active,created_at) VALUES(?,?,?,?,?,?,1,?)""",
            (s["title"], s["description"], s["price"], s["category"],
             s.get("photo"), s["mode"], now()))
        pid = cur.lastrowid
    pop_state(uid)
    send(chat, f"✅ Товар #{pid} добавлен!", admin_keyboard())
    if s["mode"] in ("auto", "both"):
        set_state(uid, {"step": "stock_upload", "product_id": pid})
        send(chat, "Загрузи цифровые коды/данные: каждый с новой строки. Если пока нет — напиши «нет».")


def broadcast_worker(chat, text):
    with db_lock, db() as con:
        users = [r["user_id"] for r in con.execute("SELECT user_id FROM shop_users")]
    sent = 0
    for uid in users:
        if send(uid, "📣 <b>Объявление</b>\n\n" + esc(text)).get("ok"):
            sent += 1
        time.sleep(0.05)
    send(chat, f"Рассылка завершена. Отправлено: {sent}", admin_keyboard())


def process_text(msg):
    user = msg["from"]
    uid = user["id"]
    chat = msg["chat"]["id"]
    text = msg.get("text", "").strip()
    with db_lock, db() as con:
        con.execute("""INSERT INTO shop_users(user_id,username,first_name,created_at,last_seen)
            VALUES(?,?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET username=excluded.username,
            first_name=excluded.first_name,last_seen=excluded.last_seen""",
            (uid, user.get("username"), user.get("first_name", ""), now(), now()))
    if text.startswith("/start"):
        send(chat, f"👋 Добро пожаловать в <b>{BOT_NAME}</b>!\nВыбирай товары в каталоге.",
             main_keyboard())
        return
    if text == "/admin" and is_admin(uid):
        send(chat, "⚙️ <b>Панель администратора</b>", admin_keyboard())
        return
    if text == "🛍 Каталог":
        catalog(chat)
        return
    if text == "📦 Мои заказы":
        customer_orders(uid, chat)
        return
    if text == "ℹ️ Помощь":
        send(chat, "По вопросам заказа напиши администратору магазина.", main_keyboard())
        return

    state = get_state(uid)
    if not state:
        return
    step = state["step"]
    if step == "add_title":
        state["title"] = text
        state["step"] = "add_description"
        send(chat, "Отправь описание товара:")
    elif step == "add_description":
        state["description"] = text
        state["step"] = "add_price"
        send(chat, "Введи цену числом, например 5 или 2.50:")
    elif step == "add_price":
        try:
            price = Decimal(text.replace(",", "."))
            if not price.is_finite() or price <= 0:
                raise InvalidOperation()
        except Exception:
            send(chat, "Цена должна быть числом больше нуля. Попробуй ещё раз:")
            return
        state["price"] = float(price)
        state["step"] = "add_category"
        send(chat, "Введи категорию товара:")
    elif step == "add_category":
        state["category"] = text or "Без категории"
        state["step"] = "add_mode"
        send(chat, "Выбери способ выдачи:", {"inline_keyboard": [
            [{"text": "🤖 Автоматически", "callback_data": "mode:auto"}],
            [{"text": "👤 Вручную", "callback_data": "mode:manual"}],
            [{"text": "🔀 Оба варианта", "callback_data": "mode:both"}]]})
    elif step == "add_photo":
        if text.lower() == "пропустить":
            state["photo"] = None
            save_product(uid, chat)
        else:
            send(chat, "Пришли фото или напиши «пропустить».")
    elif step == "stock_upload":
        if text.lower() in ("нет", "пока нет", "пропустить"):
            pop_state(uid)
            send(chat, "Коды можно загрузить позже через «Товары».", admin_keyboard())
            return
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        with db_lock, db() as con:
            for item in lines:
                con.execute("""INSERT INTO stock(product_id,payload,status,created_at)
                    VALUES(?,?,'available',?)""", (state["product_id"], item, now()))
        pop_state(uid)
        send(chat, f"✅ Загружено кодов: {len(lines)}", admin_keyboard())
    elif step == "broadcast":
        pop_state(uid)
        broadcast_pool.submit(broadcast_worker, chat, text)
        send(chat, "📣 Рассылка запущена в фоновом режиме.", admin_keyboard())
    elif step == "manual_delivery":
        deliver_order(state["order_id"], text, chat)
        pop_state(uid)
    elif step in ("admin_add", "admin_remove"):
        if uid != OWNER_ID:
            pop_state(uid)
            send(chat, "Недостаточно прав.")
            return
        if not text.isdigit():
            send(chat, "Нужен числовой Telegram ID.")
            return
        target = int(text)
        if target == OWNER_ID:
            send(chat, "Это владелец магазина.")
            return
        if step == "admin_add":
            with db_lock, db() as con:
                con.execute("INSERT OR IGNORE INTO admins(user_id,added_by,added_at) VALUES(?,?,?)",
                            (target, uid, now()))
            pop_state(uid)
            send(chat, f"✅ Администратор <code>{target}</code> добавлен.", admin_keyboard())
        else:
            with db_lock, db() as con:
                cur = con.execute("DELETE FROM admins WHERE user_id=?", (target,))
            pop_state(uid)
            send(chat, "✅ Администратор удалён." if cur.rowcount else
                 "Такого администратора нет.", admin_keyboard())
    elif step == "edit_title":
        with db_lock, db() as con:
            con.execute("UPDATE products SET title=? WHERE id=?",
                        (text, state["product_id"]))
        pop_state(uid)
        send(chat, "✅ Название обновлено.", admin_keyboard())
    elif step == "edit_description":
        with db_lock, db() as con:
            con.execute("UPDATE products SET description=? WHERE id=?",
                        (text, state["product_id"]))
        pop_state(uid)
        send(chat, "✅ Описание обновлено.", admin_keyboard())
    elif step == "edit_price":
        try:
            price = Decimal(text.replace(",", "."))
            if not price.is_finite() or price <= 0:
                raise InvalidOperation()
        except Exception:
            send(chat, "Введи корректную цену больше нуля:")
            return
        with db_lock, db() as con:
            con.execute("UPDATE products SET price=? WHERE id=?",
                        (float(price), state["product_id"]))
        pop_state(uid)
        send(chat, "✅ Цена обновлена.", admin_keyboard())


def product_admin_card(chat, p):
    available = stock_count(p["id"])
    body = (f"<b>#{p['id']} {esc(p['title'])}</b>\n"
            f"{p['price']:.2f} {CURRENCY} · {p['delivery_mode']} · "
            f"{'активен' if p['active'] else 'скрыт'}\n"
            f"Свободных кодов: {available}")
    buttons = [
        [{"text": "✏️ Название", "callback_data": f"editname:{p['id']}"},
         {"text": "📝 Описание", "callback_data": f"editdesc:{p['id']}"}],
        [{"text": "💰 Цена", "callback_data": f"editprice:{p['id']}"},
         {"text": "➕ Загрузить коды", "callback_data": f"stock:{p['id']}"}],
        [{"text": "👁 Скрыть" if p["active"] else "👁 Опубликовать",
          "callback_data": f"toggle:{p['id']}"}],
        [{"text": "🗑 Удалить", "callback_data": f"delete:{p['id']}"}]
    ]
    send(chat, body, {"inline_keyboard": buttons})


def delete_product(chat, pid):
    with db_lock, db() as con:
        p = con.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
        if not p:
            send(chat, "Товар уже удалён.")
            return
        order_count = con.execute(
            "SELECT COUNT(*) n FROM orders WHERE product_id=?", (pid,)
        ).fetchone()["n"]
        if order_count:
            con.execute("UPDATE products SET active=0 WHERE id=?", (pid,))
            send(chat, f"✅ Товар #{pid} убран из каталога (архивирован), "
                       f"история {order_count} заказов сохранена.")
        else:
            con.execute("DELETE FROM stock WHERE product_id=?", (pid,))
            con.execute("DELETE FROM products WHERE id=?", (pid,))
            send(chat, f"✅ Товар #{pid} полностью удалён.")


def handle_callback(q):
    data = q.get("data", "")
    uid = q["from"]["id"]
    chat = q["message"]["chat"]["id"]
    answer_cb(q["id"])

    if data.startswith("buy:"):
        try:
            pid = int(data.split(":")[1])
        except ValueError:
            return
        order_id, error = create_order(q["from"], pid)
        if error:
            send(chat, error)
            return
        pay_url, pay_error = create_xrocket_invoice(order_id)
        if pay_error:
            send(chat, f"⚠️ Заказ #{order_id} создан, но счёт xRocket не создан.\n{pay_error}")
            show_order_admin(order_id)
            return
        send(chat, f"🧾 Заказ <b>#{order_id}</b> создан.\nНажми кнопку ниже для оплаты.",
             {"inline_keyboard": [[{"text": "💳 Оплатить через xRocket", "url": pay_url}]]})
        show_order_admin(order_id)
        return

    if not is_admin(uid):
        return
    if data == "adm:home":
        send(chat, "⚙️ <b>Панель администратора</b>", admin_keyboard())
    elif data == "adm:add":
        start_add_product(uid, chat)
    elif data == "adm:admins":
        if uid == OWNER_ID:
            start_admins(chat)
    elif data == "admins:add":
        if uid == OWNER_ID:
            set_state(uid, {"step": "admin_add"})
            send(chat, "Введи числовой Telegram ID нового администратора:")
    elif data == "admins:remove":
        if uid == OWNER_ID:
            set_state(uid, {"step": "admin_remove"})
            send(chat, "Введи Telegram ID администратора, которого нужно удалить:")
    elif data == "adm:products":
        with db_lock, db() as con:
            products = con.execute("SELECT * FROM products ORDER BY id DESC").fetchall()
        if not products:
            send(chat, "Товаров пока нет.")
        for p in products:
            product_admin_card(chat, p)
    elif data == "adm:orders":
        with db_lock, db() as con:
            rows = con.execute("""SELECT o.id,o.total,o.status,o.user_id,p.title
                FROM orders o JOIN products p ON p.id=o.product_id
                ORDER BY o.id DESC LIMIT 20""").fetchall()
        if not rows:
            send(chat, "Заказов пока нет.")
        for r in rows:
            send(chat, f"Заказ #{r['id']} · {esc(r['title'])}\n"
                       f"{r['total']:.2f} {CURRENCY} · {esc(r['status'])}\n"
                       f"Покупатель: <code>{r['user_id']}</code>",
                 {"inline_keyboard": [[{"text": "Открыть", "callback_data": f"order:{r['id']}"},
                                       {"text": "Выдать", "callback_data": f"deliver:{r['id']}"}]]})
    elif data == "adm:broadcast":
        set_state(uid, {"step": "broadcast"})
        send(chat, "Отправь текст объявления:")
    elif data == "adm:stats":
        with db_lock, db() as con:
            p = con.execute("SELECT COUNT(*) n FROM products WHERE active=1").fetchone()["n"]
            o = con.execute("SELECT COUNT(*) n FROM orders").fetchone()["n"]
            paid = con.execute("""SELECT COUNT(*) n FROM orders
                WHERE status IN ('delivered','paid_waiting_delivery')""").fetchone()["n"]
            rev = con.execute("""SELECT COALESCE(SUM(total),0) s FROM orders
                WHERE status IN ('delivered','paid_waiting_delivery')""").fetchone()["s"]
            buyers = con.execute("SELECT COUNT(DISTINCT user_id) n FROM orders").fetchone()["n"]
        send(chat, f"📊 <b>Статистика</b>\nТоваров: {p}\nЗаказов: {o}\n"
                   f"Оплачено: {paid}\nПокупателей: {buyers}\nВыручка: {rev:.2f} {CURRENCY}")
    elif data.startswith("mode:"):
        s = get_state(uid)
        if not s or s.get("step") != "add_mode":
            return
        s["mode"] = data.split(":")[1]
        s["step"] = "add_photo"
        send(chat, "Отправь фото товара или напиши «пропустить».")
    elif data.startswith("stock:"):
        pid = int(data.split(":")[1])
        if not get_product(pid, active_only=False):
            send(chat, "Товар не найден.")
            return
        set_state(uid, {"step": "stock_upload", "product_id": pid})
        send(chat, "Отправь коды/данные, каждый с новой строки:")
    elif data.startswith("toggle:"):
        pid = int(data.split(":")[1])
        with db_lock, db() as con:
            con.execute("UPDATE products SET active=CASE active WHEN 1 THEN 0 ELSE 1 END WHERE id=?",
                        (pid,))
        send(chat, "Статус товара изменён.")
    elif data.startswith("delete:"):
        pid = int(data.split(":")[1])
        send(chat, f"Точно удалить товар #{pid}?", {"inline_keyboard": [
            [{"text": "Да, удалить", "callback_data": f"deleteyes:{pid}"},
             {"text": "Отмена", "callback_data": "adm:products"}]]})
    elif data.startswith("deleteyes:"):
        delete_product(chat, int(data.split(":")[1]))
    elif data.startswith("editname:"):
        pid = int(data.split(":")[1])
        if get_product(pid, active_only=False):
            set_state(uid, {"step": "edit_title", "product_id": pid})
            send(chat, "Введи новое название товара:")
    elif data.startswith("editdesc:"):
        pid = int(data.split(":")[1])
        if get_product(pid, active_only=False):
            set_state(uid, {"step": "edit_description", "product_id": pid})
            send(chat, "Введи новое описание товара:")
    elif data.startswith("editprice:"):
        pid = int(data.split(":")[1])
        if get_product(pid, active_only=False):
            set_state(uid, {"step": "edit_price", "product_id": pid})
            send(chat, "Введи новую цену:")
    elif data.startswith("deliver:"):
        oid = int(data.split(":")[1])
        set_state(uid, {"step": "manual_delivery", "order_id": oid})
        send(chat, f"Отправь текст товара для заказа #{oid}:")
    elif data.startswith("reject:"):
        oid = int(data.split(":")[1])
        with db_lock, db() as con:
            row = con.execute("SELECT user_id,status FROM orders WHERE id=?", (oid,)).fetchone()
            if row and row["status"] == "pending_payment":
                con.execute("UPDATE orders SET status='rejected',updated_at=? WHERE id=?",
                            (now(), oid))
                send(row["user_id"], f"❌ Заказ #{oid} отклонён.")
        send(chat, f"Заказ #{oid} отклонён.")
    elif data.startswith("order:"):
        show_order_admin(int(data.split(":")[1]))


def verify_xrocket_signature(headers, raw_body):
    secret = XROCKET_WEBHOOK_SECRET
    if not secret:
        return False
    signature = headers.get("Signature")
    version = headers.get("Signature-Version")
    timestamp = headers.get("Signature-Timestamp")
    if not signature or version != "v1" or not timestamp:
        return False
    try:
        ts = int(timestamp)
    except ValueError:
        return False
    if abs(int(time.time() * 1000) - ts) > 300000:
        return False
    expected = hmac.new(secret.encode(), timestamp.encode() + b"." + raw_body,
                        hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def process_xrocket_event(event):
    event_id = str(event.get("id", ""))
    data = event.get("data") or {}
    invoice = data.get("invoice") or {}
    client_id = str(invoice.get("clientInvoiceId", ""))
    if not client_id.startswith("shop_order_"):
        return
    try:
        order_id = int(client_id.rsplit("_", 1)[1])
    except ValueError:
        return
    with db_lock, db() as con:
        if event_id and con.execute(
                "SELECT 1 FROM webhook_events WHERE event_id=?", (event_id,)).fetchone():
            return
        order = con.execute("SELECT status,invoice_id FROM orders WHERE id=?",
                            (order_id,)).fetchone()
        if not order:
            return
        if order["invoice_id"] and str(invoice.get("id")) != str(order["invoice_id"]):
            log.warning("Invoice id mismatch for order %s", order_id)
            return
        paid = (data.get("event") == "invoice_status_changed"
                and str(invoice.get("status", "")).lower() == "paid")
        if not paid:
            return
        if event_id:
            con.execute("INSERT OR IGNORE INTO webhook_events(event_id,received_at) VALUES(?,?)",
                        (event_id, now()))
    fulfill_paid_order(order_id)


class WebhookHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        if self.path != XROCKET_WEBHOOK_PATH:
            self.send_response(404)
            self.end_headers()
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0 or length > 1024 * 1024:
            self.send_response(400)
            self.end_headers()
            return
        raw = self.rfile.read(length)
        if not verify_xrocket_signature(self.headers, raw):
            self.send_response(401)
            self.end_headers()
            return
        try:
            process_xrocket_event(json.loads(raw.decode("utf-8")))
        except Exception:
            log.exception("Webhook processing error")
            self.send_response(500)
            self.end_headers()
            return
        self.send_response(200)
        self.end_headers()

    def log_message(self, fmt, *args):
        log.info("Webhook: " + fmt, *args)


def start_webhook_server():
    if not XROCKET_WEBHOOK_SECRET:
        log.warning("Webhook disabled: set XROCKET_WEBHOOK_SECRET.")
        return
    server = ThreadingHTTPServer((XROCKET_WEBHOOK_HOST, XROCKET_WEBHOOK_PORT), WebhookHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log.info("Webhook listener started on port %s", XROCKET_WEBHOOK_PORT)


def main():
    if not BOT_TOKEN:
        print("Не задана переменная окружения BOT_TOKEN.")
        return
    if not XROCKET_API_TOKEN:
        print("Не задана переменная окружения XROCKET_API_TOKEN.")
        return
    init_db()
    me = tg("getMe", timeout=12)
    if not me.get("ok"):
        print("Не удалось подключиться к Telegram. Проверь BOT_TOKEN.")
        return
    start_webhook_server()
    print(f"Бот @{me['result']['username']} запущен. Ctrl+C для остановки.")
    offset = 0
    while True:
        try:
            response = http.get(TG_API + "getUpdates",
                params={"timeout": POLL_TIMEOUT, "offset": offset,
                        "allowed_updates": json.dumps(["message", "callback_query"])},
                timeout=POLL_TIMEOUT + 8)
            result = response.json()
            if not result.get("ok"):
                log.warning("getUpdates returned error: %s", result)
                time.sleep(2)
                continue
            for update in result.get("result", []):
                offset = update["update_id"] + 1
                try:
                    if "message" in update:
                        msg = update["message"]
                        uid = msg.get("from", {}).get("id")
                        if "text" in msg:
                            process_text(msg)
                        elif (msg.get("photo") and uid in user_states
                              and get_state(uid).get("step") == "add_photo"
                              and is_admin(uid)):
                            get_state(uid)["photo"] = msg["photo"][-1]["file_id"]
                            save_product(uid, msg["chat"]["id"])
                    elif "callback_query" in update:
                        handle_callback(update["callback_query"])
                except Exception:
                    log.exception("Update processing failed: %s", update.get("update_id"))
        except KeyboardInterrupt:
            print("Бот остановлен.")
            break
        except Exception:
            log.exception("Polling loop error")
            time.sleep(2)


if __name__ == "__main__":
    main()
