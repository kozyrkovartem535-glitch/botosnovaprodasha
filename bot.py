# -*- coding: utf-8 -*-
"""
Telegram digital goods shop
- Direct Telegram Bot API via requests (no aiogram/telebot/PTB)
- SQLite storage
- Per-product fulfillment: automatic stock codes, manual delivery, or both
- Test payments: customer places order; admin confirms payment in the panel
- Admin product management, stock loading, order management, announcements

Setup:
  1) Install: py -m pip install requests
  2) Put your BotFather token in BOT_TOKEN.
  3) Put your numeric Telegram user ID in ADMIN_IDS.
  4) Run: py bot.py
"""

import json
import logging
import sqlite3
import time
from datetime import datetime
from typing import Optional

import requests

# --------------------------- SETTINGS ---------------------------------------
BOT_TOKEN = "8497731372:AAHd5UPw4Sq5zfP5LvufDRfX9jimQlRiKuQ"
ADMIN_IDS = {1251360714}  # Replace with your numeric Telegram ID.
BOT_NAME = "Digital Shop"
CURRENCY = "USDT"        # Display currency only during test mode.
POLL_TIMEOUT = 30
DB_PATH = "shop.sqlite3"
# -----------------------------------------------------------------------------

API = f"https://api.telegram.org/bot{BOT_TOKEN}/"
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)
log = logging.getLogger("shop")

user_states = {}  # user_id -> {"step": str, ...}


def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with db() as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS shop_users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            first_name TEXT,
            created_at TEXT NOT NULL,
            last_seen TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS products (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            price REAL NOT NULL,
            category TEXT NOT NULL DEFAULT 'Без категории',
            photo_file_id TEXT,
            delivery_mode TEXT NOT NULL DEFAULT 'both',
            active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS stock (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            product_id INTEGER NOT NULL,
            payload TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'available',
            order_id INTEGER,
            created_at TEXT NOT NULL,
            FOREIGN KEY(product_id) REFERENCES products(id)
        );
        CREATE TABLE IF NOT EXISTS orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            username TEXT,
            product_id INTEGER NOT NULL,
            quantity INTEGER NOT NULL DEFAULT 1,
            total REAL NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending_payment',
            delivery_text TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY(product_id) REFERENCES products(id)
        );
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        """)
        con.commit()


def api(method, data=None, files=None, timeout=45):
    try:
        response = requests.post(API + method, data=data or {}, files=files, timeout=timeout)
        result = response.json()
        if not result.get("ok"):
            log.warning("Telegram API %s: %s", method, result)
        return result
    except Exception:
        log.exception("Telegram API request failed: %s", method)
        return {"ok": False, "description": "network error"}


def send_message(chat_id, text, reply_markup=None, parse_mode="HTML"):
    payload = {"chat_id": chat_id, "text": text, "parse_mode": parse_mode}
    if reply_markup:
        payload["reply_markup"] = json.dumps(reply_markup, ensure_ascii=False)
    return api("sendMessage", payload)


def send_photo(chat_id, photo, caption, reply_markup=None):
    payload = {"chat_id": chat_id, "photo": photo, "caption": caption, "parse_mode": "HTML"}
    if reply_markup:
        payload["reply_markup"] = json.dumps(reply_markup, ensure_ascii=False)
    return api("sendPhoto", payload)


def answer_callback(callback_id, text=""):
    api("answerCallbackQuery", {"callback_query_id": callback_id, "text": text})


def edit_message(chat_id, message_id, text, reply_markup=None):
    payload = {"chat_id": chat_id, "message_id": message_id, "text": text, "parse_mode": "HTML"}
    if reply_markup:
        payload["reply_markup"] = json.dumps(reply_markup, ensure_ascii=False)
    return api("editMessageText", payload)


def is_admin(user_id):
    return user_id in ADMIN_IDS


def main_keyboard():
    return {"keyboard": [
        [{"text": "🛍 Каталог"}, {"text": "📦 Мои заказы"}],
        [{"text": "ℹ️ Помощь"}]
    ], "resize_keyboard": True}


def admin_keyboard():
    return {"inline_keyboard": [
        [{"text": "➕ Добавить товар", "callback_data": "adm:add"}],
        [{"text": "📦 Товары", "callback_data": "adm:products"},
         {"text": "🧾 Заказы", "callback_data": "adm:orders"}],
        [{"text": "📣 Рассылка", "callback_data": "adm:broadcast"},
         {"text": "📊 Статистика", "callback_data": "adm:stats"}]
    ]}


def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def get_product(product_id):
    with db() as con:
        return con.execute("SELECT * FROM products WHERE id=? AND active=1", (product_id,)).fetchone()


def available_stock(product_id):
    with db() as con:
        row = con.execute(
            "SELECT COUNT(*) AS n FROM stock WHERE product_id=? AND status='available'",
            (product_id,)
        ).fetchone()
        return row["n"]


def catalog(chat_id):
    with db() as con:
        products = con.execute(
            "SELECT * FROM products WHERE active=1 ORDER BY id DESC"
        ).fetchall()
    if not products:
        send_message(chat_id, "Пока товаров нет. Загляни позже 🙂", main_keyboard())
        return
    send_message(chat_id, "🛍 <b>Каталог</b>\nВыбери товар:", main_keyboard())
    for p in products:
        mode = p["delivery_mode"]
        stock_text = f"\nСвободных кодов: {available_stock(p['id'])}" if mode in ("auto", "both") else ""
        text = (
            f"<b>{html_escape(p['title'])}</b>\n"
            f"{html_escape(p['description'])}\n\n"
            f"Категория: {html_escape(p['category'])}\n"
            f"Цена: <b>{p['price']:.2f} {CURRENCY}</b>{stock_text}"
        )
        markup = {"inline_keyboard": [[
            {"text": "Купить", "callback_data": f"buy:{p['id']}"},
        ]]}
        if p["photo_file_id"]:
            send_photo(chat_id, p["photo_file_id"], text, markup)
        else:
            send_message(chat_id, text, markup)


def html_escape(value):
    return (str(value).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def create_order(user, product_id):
    product = get_product(product_id)
    if not product:
        return None, "Товар больше недоступен."
    mode = product["delivery_mode"]
    if mode in ("auto", "both") and available_stock(product_id) < 1 and mode == "auto":
        return None, "Этот товар временно закончился."
    stamp = now()
    with db() as con:
        cur = con.execute("""
            INSERT INTO orders(user_id, username, product_id, quantity, total,
                               status, created_at, updated_at)
            VALUES(?,?,?,?,?,'pending_payment',?,?)
        """, (user["id"], user.get("username"), product_id, 1, product["price"], stamp, stamp))
        order_id = cur.lastrowid
        con.commit()
    return order_id, None


def notify_admins(text, markup=None):
    for admin_id in ADMIN_IDS:
        send_message(admin_id, text, markup)


def show_order_to_admin(order_id):
    with db() as con:
        order = con.execute("""
            SELECT o.*, p.title FROM orders o
            JOIN products p ON p.id=o.product_id WHERE o.id=?
        """, (order_id,)).fetchone()
    if not order:
        return
    text = (
        f"🧾 <b>Заказ #{order['id']}</b>\n"
        f"Товар: {html_escape(order['title'])}\n"
        f"Покупатель: <code>{order['user_id']}</code>\n"
        f"Username: @{html_escape(order['username'] or 'не указан')}\n"
        f"Сумма: <b>{order['total']:.2f} {CURRENCY}</b>\n"
        f"Статус: {html_escape(order['status'])}"
    )
    markup = {"inline_keyboard": [
        [{"text": "✅ Подтвердить оплату", "callback_data": f"payok:{order_id}"}],
        [{"text": "✉️ Выдать вручную", "callback_data": f"deliver:{order_id}"}],
        [{"text": "❌ Отклонить заказ", "callback_data": f"reject:{order_id}"}]
    ]}
    notify_admins(text, markup)


def customer_orders(user_id, chat_id):
    with db() as con:
        rows = con.execute("""
            SELECT o.*, p.title FROM orders o JOIN products p ON p.id=o.product_id
            WHERE o.user_id=? ORDER BY o.id DESC LIMIT 15
        """, (user_id,)).fetchall()
    if not rows:
        send_message(chat_id, "У тебя пока нет заказов.", main_keyboard())
        return
    lines = ["📦 <b>Твои заказы</b>"]
    for r in rows:
        lines.append(
            f"\n<b>#{r['id']}</b> — {html_escape(r['title'])}\n"
            f"Сумма: {r['total']:.2f} {CURRENCY}\n"
            f"Статус: {html_escape(r['status'])}"
        )
        if r["delivery_text"]:
            lines.append(f"\nВыдача: {html_escape(r['delivery_text'])}")
    send_message(chat_id, "\n".join(lines), main_keyboard())


def start_add_product(user_id, chat_id):
    user_states[user_id] = {"step": "add_title"}
    send_message(chat_id, "Введи название товара:", {"force_reply": True})


def process_text(message):
    user = message["from"]
    uid = user["id"]
    chat_id = message["chat"]["id"]
    text = message.get("text", "").strip()
    state = user_states.get(uid)
    with db() as con:
        con.execute(
            """INSERT INTO shop_users(user_id,username,first_name,created_at,last_seen)
               VALUES(?,?,?,?,?)
               ON CONFLICT(user_id) DO UPDATE SET
                 username=excluded.username,
                 first_name=excluded.first_name,
                 last_seen=excluded.last_seen""",
            (uid, user.get("username"), user.get("first_name", ""), now(), now())
        )
        con.commit()

    if text.startswith("/start"):
        send_message(chat_id, f"👋 Добро пожаловать в <b>{BOT_NAME}</b>!\nВыбирай товары в каталоге.", main_keyboard())
        return
    if text == "/admin" and is_admin(uid):
        send_message(chat_id, "⚙️ <b>Панель администратора</b>", admin_keyboard())
        return
    if text == "🛍 Каталог":
        catalog(chat_id)
        return
    if text == "📦 Мои заказы":
        customer_orders(uid, chat_id)
        return
    if text == "ℹ️ Помощь":
        send_message(chat_id, "По вопросам заказа напиши администратору магазина.", main_keyboard())
        return

    if not state:
        return

    step = state["step"]
    if step == "add_title":
        state["title"] = text
        state["step"] = "add_description"
        send_message(chat_id, "Отправь описание товара:")
    elif step == "add_description":
        state["description"] = text
        state["step"] = "add_price"
        send_message(chat_id, "Введи цену числом, например 5 или 2.50:")
    elif step == "add_price":
        try:
            price = float(text.replace(",", "."))
            if price <= 0:
                raise ValueError()
        except ValueError:
            send_message(chat_id, "Цена должна быть числом больше нуля. Попробуй ещё раз:")
            return
        state["price"] = price
        state["step"] = "add_category"
        send_message(chat_id, "Введи категорию товара:")
    elif step == "add_category":
        state["category"] = text or "Без категории"
        state["step"] = "add_mode"
        send_message(chat_id, "Выбери способ выдачи:", {
            "inline_keyboard": [
                [{"text": "🤖 Автоматически", "callback_data": "mode:auto"}],
                [{"text": "👤 Вручную", "callback_data": "mode:manual"}],
                [{"text": "🔀 Оба варианта", "callback_data": "mode:both"}]
            ]
        })
    elif step == "add_photo":
        if text.lower() == "пропустить":
            state["photo"] = None
            save_new_product(uid, chat_id)
        else:
            send_message(chat_id, "Пришли фото или напиши «пропустить».")
    elif step == "stock_upload":
        if text.lower() in ("нет", "пока нет", "пропустить"):
            user_states.pop(uid, None)
            send_message(chat_id, "Хорошо. Коды можно будет добавить позже через «Товары» → «Загрузить коды».", admin_keyboard())
            return
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        if not lines:
            send_message(chat_id, "Не вижу кодов. Пришли каждый код с новой строки.")
            return
        with db() as con:
            for item in lines:
                con.execute(
                    "INSERT INTO stock(product_id,payload,status,created_at) VALUES(?,?,'available',?)",
                    (state["product_id"], item, now())
                )
            con.commit()
        user_states.pop(uid, None)
        send_message(chat_id, f"✅ Загружено кодов: {len(lines)}", main_keyboard())
    elif step == "broadcast":
        with db() as con:
            users = con.execute("SELECT user_id FROM shop_users").fetchall()
        sent = 0
        for row in users:
            if send_message(row["user_id"], f"📣 <b>Объявление</b>\n\n{html_escape(text)}").get("ok"):
                sent += 1
            time.sleep(0.04)
        user_states.pop(uid, None)
        send_message(chat_id, f"Рассылка завершена. Отправлено: {sent}", admin_keyboard())
    elif step == "manual_delivery":
        order_id = state["order_id"]
        deliver_order(order_id, text, chat_id)
        user_states.pop(uid, None)


def save_new_product(uid, chat_id):
    state = user_states.get(uid, {})
    with db() as con:
        cur = con.execute("""
            INSERT INTO products(title,description,price,category,photo_file_id,
                                 delivery_mode,active,created_at)
            VALUES(?,?,?,?,?,?,1,?)
        """, (state["title"], state["description"], state["price"], state["category"],
              state.get("photo"), state["mode"], now()))
        product_id = cur.lastrowid
        con.commit()
    user_states.pop(uid, None)
    send_message(chat_id, f"✅ Товар #{product_id} добавлен!", admin_keyboard())
    if state["mode"] in ("auto", "both"):
        user_states[uid] = {"step": "stock_upload", "product_id": product_id}
        send_message(chat_id, "Теперь загрузи цифровые коды/данные: каждый товар с новой строки.\nЕсли пока нет кодов, отправь «нет».")
    else:
        user_states.pop(uid, None)


def deliver_order(order_id, delivery_text, admin_chat_id=None):
    with db() as con:
        order = con.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
        if not order:
            if admin_chat_id:
                send_message(admin_chat_id, "Заказ не найден.")
            return
        con.execute(
            "UPDATE orders SET status='delivered', delivery_text=?, updated_at=? WHERE id=?",
            (delivery_text, now(), order_id)
        )
        con.commit()
    send_message(order["user_id"],
                 f"🎉 <b>Твой заказ #{order_id} готов!</b>\n\n{html_escape(delivery_text)}",
                 main_keyboard())
    if admin_chat_id:
        send_message(admin_chat_id, f"✅ Заказ #{order_id} выдан покупателю.")


def confirm_payment(order_id, admin_chat_id):
    with db() as con:
        order = con.execute("""
            SELECT o.*, p.title, p.delivery_mode FROM orders o
            JOIN products p ON p.id=o.product_id WHERE o.id=?
        """, (order_id,)).fetchone()
        if not order:
            send_message(admin_chat_id, "Заказ не найден.")
            return
        if order["status"] != "pending_payment":
            send_message(admin_chat_id, "Этот заказ уже обработан.")
            return
        if order["delivery_mode"] in ("auto", "both"):
            stock = con.execute("""
                SELECT * FROM stock WHERE product_id=? AND status='available'
                ORDER BY id LIMIT 1
            """, (order["product_id"],)).fetchone()
            if stock:
                con.execute("UPDATE stock SET status='sold', order_id=? WHERE id=?",
                            (order_id, stock["id"]))
                con.execute("UPDATE orders SET status='delivered', delivery_text=?, updated_at=? WHERE id=?",
                            (stock["payload"], now(), order_id))
                con.commit()
                send_message(order["user_id"],
                             f"🎉 <b>Оплата заказа #{order_id} подтверждена!</b>\n\n"
                             f"Товар: {html_escape(order['title'])}\n\n"
                             f"Твои данные:\n<code>{html_escape(stock['payload'])}</code>",
                             main_keyboard())
                send_message(admin_chat_id, f"✅ Оплата подтверждена, автоматическая выдача заказа #{order_id} выполнена.")
                return
            if order["delivery_mode"] == "auto":
                send_message(admin_chat_id, "Нет свободных кодов. Заказ оставлен ожидающим выдачи.")
                return
        con.execute("UPDATE orders SET status='paid_waiting_delivery', updated_at=? WHERE id=?",
                    (now(), order_id))
        con.commit()
    send_message(order["user_id"], f"✅ Оплата заказа #{order_id} подтверждена. Заказ передан на выдачу.", main_keyboard())
    send_message(admin_chat_id, f"Оплата заказа #{order_id} подтверждена. Выдай товар вручную кнопкой ниже.",
                 {"inline_keyboard": [[{"text": "✉️ Выдать товар", "callback_data": f"deliver:{order_id}"}]]})


def handle_callback(query):
    data = query.get("data", "")
    user = query["from"]
    uid = user["id"]
    chat_id = query["message"]["chat"]["id"]
    message_id = query["message"]["message_id"]
    answer_callback(query["id"])

    if data.startswith("buy:"):
        product_id = int(data.split(":")[1])
        order_id, error = create_order(user, product_id)
        if error:
            send_message(chat_id, error)
            return
        product = get_product(product_id)
        send_message(chat_id,
                     f"🧾 Заказ <b>#{order_id}</b> создан.\n"
                     f"Товар: {html_escape(product['title'])}\n"
                     f"К оплате: <b>{product['price']:.2f} {CURRENCY}</b>\n\n"
                     "Сейчас включён тестовый режим: реальная криптооплата ещё не подключена. "
                     "После тестовой проверки администратор сможет подтвердить заказ.",
                     main_keyboard())
        show_order_to_admin(order_id)
        return

    if not is_admin(uid):
        return

    if data == "adm:add":
        start_add_product(uid, chat_id)
    elif data == "adm:products":
        with db() as con:
            products = con.execute("SELECT * FROM products ORDER BY id DESC").fetchall()
        if not products:
            send_message(chat_id, "Товаров пока нет.")
        for p in products:
            send_message(chat_id,
                         f"<b>#{p['id']} {html_escape(p['title'])}</b>\n"
                         f"{p['price']:.2f} {CURRENCY} · {p['delivery_mode']} · "
                         f"{'активен' if p['active'] else 'скрыт'}",
                         {"inline_keyboard": [
                             [{"text": "➕ Загрузить коды", "callback_data": f"stock:{p['id']}"}],
                             [{"text": "🗑 Удалить/скрыть", "callback_data": f"hide:{p['id']}"}]
                         ]})
    elif data == "adm:orders":
        with db() as con:
            rows = con.execute("""
                SELECT o.id,o.total,o.status,o.user_id,p.title FROM orders o
                JOIN products p ON p.id=o.product_id ORDER BY o.id DESC LIMIT 20
            """).fetchall()
        if not rows:
            send_message(chat_id, "Заказов пока нет.")
        for r in rows:
            send_message(chat_id,
                         f"Заказ #{r['id']} · {html_escape(r['title'])}\n"
                         f"{r['total']:.2f} {CURRENCY} · {html_escape(r['status'])}\n"
                         f"Покупатель: <code>{r['user_id']}</code>",
                         {"inline_keyboard": [[
                             {"text": "Открыть", "callback_data": f"order:{r['id']}"},
                             {"text": "Выдать", "callback_data": f"deliver:{r['id']}"}
                         ]]})
    elif data == "adm:broadcast":
        user_states[uid] = {"step": "broadcast"}
        send_message(chat_id, "Отправь текст объявления. Оно будет отправлено пользователям, которые уже оформляли заказ.")
    elif data == "adm:stats":
        with db() as con:
            p = con.execute("SELECT COUNT(*) n FROM products WHERE active=1").fetchone()["n"]
            o = con.execute("SELECT COUNT(*) n FROM orders").fetchone()["n"]
            paid = con.execute("SELECT COUNT(*) n FROM orders WHERE status IN ('delivered','paid_waiting_delivery')").fetchone()["n"]
            revenue = con.execute("SELECT COALESCE(SUM(total),0) s FROM orders WHERE status IN ('delivered','paid_waiting_delivery')").fetchone()["s"]
            buyers = con.execute("SELECT COUNT(DISTINCT user_id) n FROM orders").fetchone()["n"]
        send_message(chat_id,
                     f"📊 <b>Статистика</b>\nТоваров: {p}\nЗаказов: {o}\nОплачено/выдано: {paid}\n"
                     f"Покупателей: {buyers}\nТестовая выручка: {revenue:.2f} {CURRENCY}")
    elif data.startswith("mode:"):
        state = user_states.get(uid)
        if not state or state.get("step") != "add_mode":
            return
        state["mode"] = data.split(":")[1]
        state["step"] = "add_photo"
        send_message(chat_id, "Отправь фото товара или напиши «пропустить».")
    elif data.startswith("stock:"):
        product_id = int(data.split(":")[1])
        user_states[uid] = {"step": "stock_upload", "product_id": product_id}
        send_message(chat_id, "Отправь коды/данные, каждый с новой строки:")
    elif data.startswith("hide:"):
        product_id = int(data.split(":")[1])
        with db() as con:
            con.execute("UPDATE products SET active=0 WHERE id=?", (product_id,))
            con.commit()
        send_message(chat_id, "Товар скрыт из каталога.")
    elif data.startswith("payok:"):
        confirm_payment(int(data.split(":")[1]), chat_id)
    elif data.startswith("deliver:"):
        order_id = int(data.split(":")[1])
        user_states[uid] = {"step": "manual_delivery", "order_id": order_id}
        send_message(chat_id, f"Отправь текст товара для заказа #{order_id}. Он будет доставлен покупателю:")
    elif data.startswith("reject:"):
        order_id = int(data.split(":")[1])
        with db() as con:
            order = con.execute("SELECT user_id,status FROM orders WHERE id=?", (order_id,)).fetchone()
            if order and order["status"] == "pending_payment":
                con.execute("UPDATE orders SET status='rejected', updated_at=? WHERE id=?", (now(), order_id))
                con.commit()
                send_message(order["user_id"], f"❌ Заказ #{order_id} отклонён. Если это ошибка, свяжись с поддержкой.")
        send_message(chat_id, f"Заказ #{order_id} отклонён.")
    elif data.startswith("order:"):
        show_order_to_admin(int(data.split(":")[1]))


def main():
    if BOT_TOKEN == "PASTE_BOT_TOKEN_HERE":
        print("Открой bot.py и вставь токен бота в BOT_TOKEN.")
        return
    init_db()
    me = api("getMe")
    if not me.get("ok"):
        print("Не удалось подключиться к Telegram. Проверь BOT_TOKEN.")
        return
    print(f"Бот @{me['result']['username']} запущен. Для остановки нажми Ctrl+C.")
    offset = 0
    while True:
        try:
            result = requests.get(API + "getUpdates",
                                  params={"timeout": POLL_TIMEOUT, "offset": offset},
                                  timeout=POLL_TIMEOUT + 10).json()
            if not result.get("ok"):
                time.sleep(2)
                continue
            for update in result.get("result", []):
                offset = update["update_id"] + 1
                if "message" in update:
                    msg = update["message"]
                    if "text" in msg:
                        process_text(msg)
                    elif msg.get("photo"):
                        uid = msg["from"]["id"]
                        state = user_states.get(uid)
                        if state and state.get("step") == "add_photo" and is_admin(uid):
                            state["photo"] = msg["photo"][-1]["file_id"]
                            save_new_product(uid, msg["chat"]["id"])
                elif "callback_query" in update:
                    handle_callback(update["callback_query"])
        except KeyboardInterrupt:
            print("Бот остановлен.")
            break
        except Exception:
            log.exception("Polling loop error")
            time.sleep(2)


if __name__ == "__main__":
    main()
