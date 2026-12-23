# -*- coding: utf-8 -*-
# Бот взаимной активности для ВК: пары, 24 ч на лайк, бан 48 ч,
# кнопки со смайликами, режим «Форс-мажор» с защитой от злоупотреблений.
# Подготовлен для хостинга Bothost (настройки берутся из переменных окружения).
# Локальный запуск: pip install vk_api && python bot.py

import sqlite3
import os
import random
import re
import threading
import time
import datetime as dt

import vk_api
from vk_api.bot_longpoll import VkBotLongPoll, VkBotEventType
from vk_api.keyboard import VkKeyboard, VkKeyboardColor

# ================= НАСТРОЙКИ =================
# На Bothost значения задаются в панели (Переменные окружения).
# При локальном запуске можно просто вписать значения в кавычки по умолчанию.
TOKEN = os.environ.get("VK_TOKEN", "")                 # токен сообщества (vk1.a....)
GROUP_ID = int(os.environ.get("GROUP_ID", "244414371"))  # ID сообщества без минуса
GROUP_URL = os.environ.get("GROUP_URL", "https://vk.ru/club244414371")
ADMIN_IDS = {int(x) for x in os.environ.get("ADMIN_IDS", "685756355").split(",") if x}
PAIR_SIZE = int(os.environ.get("PAIR_SIZE", "3"))       # сколько заданий выдать за раз
WINDOW_HOURS = int(os.environ.get("WINDOW_HOURS", "24"))  # срок на выполнение задания
BAN_HOURS = int(os.environ.get("BAN_HOURS", "48"))      # срок бана за невыполнение
FM_HOURS = int(os.environ.get("FM_HOURS", "48"))        # длительность форс-мажора
FM_COOLDOWN_DAYS = int(os.environ.get("FM_COOLDOWN_DAYS", "3"))  # пауза не чаще раза в N дней
CHECK_INTERVAL = int(os.environ.get("CHECK_INTERVAL", "300"))    # частота фоновой проверки, сек
# =============================================

vk_session = vk_api.VkApi(token=TOKEN)
vk = vk_session.get_api()

db = sqlite3.connect("activity_bot.db", check_same_thread=False)
db_lock = threading.Lock()

with db_lock:
    db.executescript("""
    CREATE TABLE IF NOT EXISTS users (
        user_id INTEGER PRIMARY KEY,
        banned_until TEXT,
        fm_until TEXT,
        last_fm_start TEXT);
    CREATE TABLE IF NOT EXISTS posts (
        key TEXT PRIMARY KEY,
        owner INTEGER, owner_id INTEGER, post_id INTEGER,
        link TEXT, created TEXT, active INTEGER);
    CREATE TABLE IF NOT EXISTS assignments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user INTEGER, post_key TEXT, owner INTEGER,
        owner_id INTEGER, post_id INTEGER, link TEXT,
        deadline TEXT, closed INTEGER DEFAULT 0);
    """)
    # миграция для старой базы: добавляем колонку, если её нет
    cols = [r[1] for r in db.execute("PRAGMA table_info(users)").fetchall()]
    if "last_fm_start" not in cols:
        db.execute("ALTER TABLE users ADD COLUMN last_fm_start TEXT")
    db.commit()


def now():
    return dt.datetime.now(dt.timezone.utc)


def iso(d):
    return d.isoformat()


def from_iso(s):
    return dt.datetime.fromisoformat(s)


# ---------- Клавиатуры ----------
def main_kb():
    k = VkKeyboard(one_time=False)
    k.add_button("⚡ Активность", color=VkKeyboardColor.PRIMARY)
    k.add_button("📬 Пост", color=VkKeyboardColor.SECONDARY)
    k.add_line()
    k.add_button("📝 Задания", color=VkKeyboardColor.SECONDARY)
    k.add_button("✅ Проверить", color=VkKeyboardColor.POSITIVE)
    k.add_line()
    k.add_button("🚑 Форс-мажор", color=VkKeyboardColor.NEGATIVE)
    k.add_button("🎉 Я вернулся", color=VkKeyboardColor.POSITIVE)
    return k


def admin_kb():
    k = VkKeyboard(one_time=False)
    k.add_button("📊 Статистика", color=VkKeyboardColor.NEGATIVE)
    k.add_button("🔓 Разбан id...", color=VkKeyboardColor.NEGATIVE)
    k.add_line()
    k.add_button("⏸ Пауза id...", color=VkKeyboardColor.NEGATIVE)
    return k


def send(user_id, text, keyboard=None):
    payload = {"user_id": user_id, "message": text,
               "random_id": random.randrange(10 ** 9)}
    if keyboard:
        payload["keyboard"] = keyboard.get_keyboard()
    try:
        vk.method("messages.send", payload)
    except vk_api.VkApiError as e:
        print("Не отправилось:", e)


# ---------- Проверки состояния ----------
def is_community_member(uid):
    try:
        return bool(vk.method("groups.isMember",
                              {"group_id": GROUP_ID, "user_id": uid}))
    except vk_api.VkApiError:
        return False


def is_banned(uid):
    with db_lock:
        row = db.execute("SELECT banned_until FROM users WHERE user_id=?",
                         (uid,)).fetchone()
    return bool(row and row[0] and from_iso(row[0]) > now())


def is_on_fm(uid):
    with db_lock:
        row = db.execute("SELECT fm_until FROM users WHERE user_id=?",
                         (uid,)).fetchone()
    return bool(row and row[0] and from_iso(row[0]) > now())


def get_last_fm(uid):
    with db_lock:
        row = db.execute("SELECT last_fm_start FROM users WHERE user_id=?",
                         (uid,)).fetchone()
    return row[0] if row and row[0] else None


def ban_user(uid):
    with db_lock:
        db.execute("INSERT OR IGNORE INTO users (user_id) VALUES (?)", (uid,))
        db.execute("UPDATE users SET banned_until=? WHERE user_id=?",
                   (iso(now() + dt.timedelta(hours=BAN_HOURS)), uid))
        db.commit()


# ---------- Проверки действий ----------
def has_like(uid, owner_id, post_id):
    offset = 0
    try:
        while True:
            r = vk.method("likes.getList",
                          {"type": "post", "owner_id": owner_id,
                           "item_id": post_id, "count": 1000, "offset": offset})
            items = r.get("items", [])
            if uid in items:
                return True
            if offset + len(items) >= r.get("count", 0):
                return False
            offset += len(items)
    except vk_api.VkApiError:
        return False


def has_comment(uid, owner_id, post_id):
    offset = 0
    try:
        while offset < 1000:
            r = vk.method("wall.getComments",
                          {"owner_id": owner_id, "post_id": post_id,
                           "count": 100, "offset": offset})
            items = r.get("items", [])
            if any(c.get("from_id") == uid for c in items):
                return True
            if offset + len(items) >= r.get("count", 0):
                return False
            offset += len(items)
    except vk_api.VkApiError:
        pass
    return False


def has_repost(uid, owner_id, post_id):
    try:
        r = vk.method("wall.get", {"owner_id": uid, "filter": "owner", "count": 100})
        for item in r.get("items", []):
            for src in (item.get("copy_history") or []):
                if src.get("owner_id") == owner_id and src.get("id") == post_id:
                    return True
    except vk_api.VkApiError:
        pass
    return False


def check_actions(uid, owner_id, post_id):
    return (has_like(uid, owner_id, post_id),
            has_comment(uid, owner_id, post_id),
            has_repost(uid, owner_id, post_id))


# ---------- Тексты ----------
MANIFESTO = ("⚡ Мы не накручиваем. Лайк без прочтения не считается.\n"
             "Обязательства важнее энтузиазма: работает дисциплина, а не вдохновение.\n\n"
             "• «📬 Пост + ссылка» — бот мгновенно даёт вам задания от других.\n"
             f"• У вас {WINDOW_HOURS} ч, чтобы поставить лайк на каждый.\n"
             "• Комментарий и репост — по желанию, но учитываются в отчёте.\n"
             f"• Не выполнил — ⛔ бан на {BAN_HOURS} ч.\n"
             "• 🚑 Заболел, что-то случилось — жмите «Форс-мажор»: пауза без бана.\n"
             f"⚠️ Включать «Форс-мажор» можно не чаще раза в {FM_COOLDOWN_DAYS} дней.")

NOT_SUBSCRIBED = ("🚫 Чтобы пользоваться ботом, подпишитесь на сообщество:\n"
                  f"{GROUP_URL}\n\nКак подпишетесь — нажмите «⚡ Активность».")


# ---------- Пауза / форс-мажор ----------
def pause_user(uid):
    """Ставит паузу без бана. Кулдаун проверяет вызывающий код."""
    with db_lock:
        db.execute("INSERT OR IGNORE INTO users (user_id) VALUES (?)", (uid,))
        db.execute("UPDATE users SET fm_until=?, last_fm_start=? WHERE user_id=?",
                   (iso(now() + dt.timedelta(hours=FM_HOURS)), iso(now()), uid))
        db.execute("UPDATE assignments SET closed=1 WHERE user=? AND closed=0", (uid,))
        db.execute("UPDATE assignments SET closed=1 WHERE owner=? AND closed=0 AND user!=?",
                   (uid, uid))
        db.execute("UPDATE posts SET active=0 WHERE owner=?", (uid,))
        db.commit()


def unpause_user(uid):
    with db_lock:
        db.execute("UPDATE users SET fm_until=NULL WHERE user_id=?", (uid,))
        db.commit()


def notify_partners_closed(uid, custom_text):
    """Сообщает участникам, чьи задания по постам uid были открыты (до закрытия)."""
    with db_lock:
        partners = [r[0] for r in db.execute(
            """SELECT DISTINCT user FROM assignments
               WHERE owner=? AND user!=? AND closed=0""", (uid, uid)).fetchall()]
    for p in partners:
        send(p, custom_text, main_kb())


def cmd_fm(uid):
    if is_banned(uid):
        cmd_start(uid)
        return
    if is_on_fm(uid):
        with db_lock:
            b = db.execute("SELECT fm_until FROM users WHERE user_id=?",
                           (uid,)).fetchone()[0]
        hours = int((from_iso(b) - now()).total_seconds() // 3600) + 1
        send(uid, f"🚑 Форс-мажор уже включён, ещё {hours} ч.\n"
                  "Вернулись раньше — жмите «🎉 Я вернулся».", main_kb())
        return
    # защита от злоупотребления
    last = get_last_fm(uid)
    if last:
        days_since = (now() - from_iso(last)).total_seconds() / 86400
        if days_since < FM_COOLDOWN_DAYS:
            send(uid, f"⚠️ Вы уже включали «Форс-мажор» {int(days_since)} дн. назад.\n"
                      f"Включать можно не чаще раза в {FM_COOLDOWN_DAYS} дней.\n"
                      "Если ситуация критическая — напишите админу.", main_kb())
            return
    # партнёров собираем ДО паузы, пока их задания ещё открыты
    notify_partners_closed(
        uid, f"ℹ️ У id{uid} форс-мажор — задания по его посту сняты, это без бана.")
    pause_user(uid)
    send(uid, f"🚑 Форс-мажор включён на {FM_HOURS} ч:\n"
              "• вы не попадаете в новые пары,\n"
              "• ваши открытые задания сняты без бана,\n"
              "• ваши посты не продвигаются.\n"
              "Вернётесь раньше — жмите «🎉 Я вернулся».", main_kb())


def cmd_back(uid):
    if not is_on_fm(uid):
        send(uid, "😊 У вас и не было форс-мажора. Готовы — жмите «⚡ Активность».", main_kb())
        return
    unpause_user(uid)
    send(uid, "🎉 С возвращением! Форс-мажор снят.\n"
              "Жмите «⚡ Активность», а затем «📬 Пост» со ссылкой.", main_kb())


# ---------- Команды ----------
def cmd_start(uid):
    if is_banned(uid):
        with db_lock:
            b = db.execute("SELECT banned_until FROM users WHERE user_id=?",
                           (uid,)).fetchone()[0]
        hours = int((from_iso(b) - now()).total_seconds() // 3600) + 1
        send(uid, f"⛔ Вы в бане ещё {hours} ч — не выполнили обязательное задание.\n"
                  "🚑 Если были причины — напишите админу, снимет.", main_kb())
        return
    with db_lock:
        open_tasks = db.execute(
            "SELECT COUNT(*) FROM assignments WHERE user=? AND closed=0",
            (uid,)).fetchone()[0]
    if open_tasks:
        send(uid, "У вас есть активные задания — жмите «📝 Задания».", main_kb())
        return
    send(uid, MANIFESTO + "\n\nДальше: «📬 Пост» + ссылка на ваш пост.", main_kb())


def cmd_post(uid, text):
    if is_banned(uid):
        cmd_start(uid)
        return
    if is_on_fm(uid):
        send(uid, "🚑 У вас включён форс-мажор — посты не принимаются.\n"
                  "Вернулись — жмите «🎉 Я вернулся».", main_kb())
        return
    m = re.search(r"wall(-?\d+)_(\d+)", text)
    if not m:
        send(uid, "❌ Не понял ссылку. Формат: «Пост https://vk.ru/wall-123_456».", main_kb())
        return
    owner_id, post_id = int(m.group(1)), int(m.group(2))
    key = f"{owner_id}_{post_id}"
    link = f"https://vk.ru/wall{owner_id}_{post_id}"
    with db_lock:
        if db.execute("SELECT 1 FROM posts WHERE key=?", (key,)).fetchone():
            send(uid, "Этот пост уже участвует. Пришлите другой.", main_kb())
            return
        recent = db.execute(
            "SELECT created FROM posts WHERE owner=? AND active=1",
            (uid,)).fetchall()
    for (created,) in recent:
        if from_iso(created) > now() - dt.timedelta(hours=WINDOW_HOURS):
            left = int((from_iso(created) + dt.timedelta(hours=WINDOW_HOURS)
                        - now()).total_seconds() // 3600) + 1
            send(uid, f"⏳ Один пост в {WINDOW_HOURS} ч. Следующий через {left} ч.", main_kb())
            return

    deadline = iso(now() + dt.timedelta(hours=WINDOW_HOURS))
    with db_lock:
        candidates = db.execute(
            """SELECT key, owner, owner_id, post_id, link FROM posts
               WHERE active=1 AND owner != ?
               AND owner NOT IN (SELECT user_id FROM users
                                 WHERE banned_until IS NOT NULL AND banned_until > ?)
               AND owner NOT IN (SELECT user_id FROM users
                                 WHERE fm_until IS NOT NULL AND fm_until > ?)
               AND owner NOT IN (SELECT owner FROM assignments WHERE user=? AND closed=0)
               ORDER BY RANDOM() LIMIT ?""",
            (uid, iso(now()), iso(now()), uid, PAIR_SIZE)).fetchall()
        db.execute("INSERT INTO posts VALUES (?,?,?,?,?,?,1)",
                   (key, uid, owner_id, post_id, link, iso(now())))
        for c_key, c_owner, c_owner_id, c_post_id, c_link in candidates:
            db.execute(
                """INSERT INTO assignments
                   (user, post_key, owner, owner_id, post_id, link, deadline)
                   VALUES (?,?,?,?,?,?,?)""",
                (uid, c_key, c_owner, c_owner_id, c_post_id, c_link, deadline))
            db.execute(
                """INSERT INTO assignments
                   (user, post_key, owner, owner_id, post_id, link, deadline)
                   VALUES (?,?,?,?,?,?,?)""",
                (c_owner, None, uid, owner_id, post_id, link, deadline))
        db.commit()

    send(uid, f"✅ Пост принят: {link}\nЗадания придут сообщениями — или жмите «📝 Задания».",
         main_kb())
    time.sleep(1)
    with db_lock:
        mine = db.execute(
            """SELECT owner, link FROM assignments
               WHERE user=? AND closed=0 AND owner != ?""", (uid, uid)).fetchall()
    for owner, a_link in mine:
        send(uid, f"⚡ Ваше задание: {a_link} (от id{owner})\n"
                  f"Лайк обязателен за {WINDOW_HOURS} ч — иначе ⛔ бан.", main_kb())
    for c_owner in {c[1] for c in candidates}:
        send(c_owner, f"⚡ Новое задание от id{uid}:\n{link}\n\n"
                      f"Лайк обязателен, комментарий и репост — по желанию.\n"
                      f"Срок: {WINDOW_HOURS} ч.", main_kb())


def cmd_tasks(uid):
    with db_lock:
        rows = db.execute(
            """SELECT link, deadline FROM assignments
               WHERE user=? AND closed=0 AND owner != ?""", (uid, uid)).fetchall()
    if not rows:
        send(uid, "📭 Активных заданий нет. Жмите «📬 Пост» со ссылкой.", main_kb())
        return
    lines = [f"⬜ {link} — осталось "
             f"{max(0, int((from_iso(deadline) - now()).total_seconds() // 3600))} ч"
             for link, deadline in rows]
    send(uid, "📝 Ваши задания:\n" + "\n".join(lines), main_kb())


def cmd_check(uid):
    with db_lock:
        rows = db.execute(
            """SELECT id, owner_id, post_id, link FROM assignments
               WHERE user=? AND closed=0 AND owner != ?""", (uid, uid)).fetchall()
    if not rows:
        send(uid, "📭 Активных заданий нет.", main_kb())
        return
    for aid, owner_id, post_id, link in rows:
        like, comment, repost = check_actions(uid, owner_id, post_id)
        if like:
            with db_lock:
                db.execute("UPDATE assignments SET closed=1 WHERE id=?", (aid,))
                db.commit()
            extra = [x for x, ok in (("комментарий", comment), ("репост", repost)) if ok]
            send(uid, f"✅ Задание по посту {link} засчитано"
                      + (f". Плюс: {', '.join(extra)}." if extra else "!"), main_kb())
        else:
            send(uid, f"⬜ {link} — лайка пока нет.", main_kb())
        time.sleep(0.5)


def close_my_assignments(uid):
    with db_lock:
        db.execute("UPDATE assignments SET closed=1 WHERE user=? AND closed=0", (uid,))
        db.execute("UPDATE assignments SET closed=1 WHERE owner=? AND closed=0 AND user!=?",
                   (uid, uid))
        db.execute("UPDATE posts SET active=0 WHERE owner=?", (uid,))
        db.commit()


def cmd_stop(uid):
    close_my_assignments(uid)
    send(uid, "✅ Готово: задания закрыты, в новых парах вы не участвуете.", main_kb())


# ---------- Админ ----------
def cmd_stats(uid):
    with db_lock:
        open_a = db.execute("SELECT COUNT(*) FROM assignments WHERE closed=0").fetchone()[0]
        bans = db.execute("SELECT COUNT(*) FROM users WHERE banned_until IS NOT NULL "
                          "AND banned_until > ?", (iso(now()),)).fetchone()[0]
        fms = db.execute("SELECT COUNT(*) FROM users WHERE fm_until IS NOT NULL "
                         "AND fm_until > ?", (iso(now()),)).fetchone()[0]
    send(uid, f"📊 Активных заданий: {open_a}\n⛔ В бане: {bans}\n🚑 На форс-мажоре: {fms}",
         admin_kb())


def cmd_unban(uid, text):
    m = re.search(r"id(\d+)", text)
    if not m:
        send(uid, "Формат: «🔓 Разбан id123456789».", admin_kb())
        return
    target = int(m.group(1))
    with db_lock:
        db.execute("UPDATE users SET banned_until=NULL, fm_until=NULL WHERE user_id=?",
                   (target,))
        db.commit()
    send(uid, f"🔓 id{target} разбанен и снят с паузы.", admin_kb())
    send(target, "🎉 Бан снят администратором! Жмите «⚡ Активность».", main_kb())


def cmd_pause(uid, text):
    """Админская команда: принудительная пауза/снятие паузы. Кулдаун игнорируется."""
    m = re.search(r"id(\d+)", text)
    if not m:
        send(uid, "Формат: «⏸ Пауза id123456789» (повторно — снимет паузу).", admin_kb())
        return
    target = int(m.group(1))
    if is_on_fm(target):
        unpause_user(target)
        send(uid, f"▶️ Пауза у id{target} снята.", admin_kb())
        send(target, "🎉 Пауза снята администратором. Жмите «⚡ Активность».", main_kb())
    else:
        notify_partners_closed(
            target, f"ℹ️ Задания по посту id{target} сняты администратором.")
        pause_user(target)
        send(uid, f"⏸ id{target} поставлен на паузу.", admin_kb())
        send(target, f"🚑 Администратор поставил вас на паузу на {FM_HOURS} ч.", main_kb())


def handle(uid, text):
    if text == "стоп":
        cmd_stop(uid)
        return
    if text in ("🎉 я вернулся", "я вернулся"):
        cmd_back(uid)
        return
    if not is_community_member(uid):
        close_my_assignments(uid)
        send(uid, NOT_SUBSCRIBED)
        return
    is_admin = uid in ADMIN_IDS
    if text in ("🚑 форс-мажор", "форс-мажор"):
        cmd_fm(uid)
        return
    # пауза блокирует команды обычных пользователей; админы проходят всегда
    if is_on_fm(uid) and not is_admin:
        send(uid, "🚑 Режим форс-мажора активен — команды не работают.\n"
                  "Вернулись — «🎉 Я вернулся».", main_kb())
        return
    if text in ("⚡ активность", "активность"):
        cmd_start(uid)
    elif text.startswith("пост"):
        cmd_post(uid, text)
    elif text in ("📝 задания", "задания"):
        cmd_tasks(uid)
    elif text in ("✅ проверить", "проверить"):
        cmd_check(uid)
    elif is_admin and text in ("📊 статистика", "статистика"):
        cmd_stats(uid)
    elif is_admin and text.startswith("разбан"):
        cmd_unban(uid, text)
    elif is_admin and text.startswith("пауза"):
        cmd_pause(uid, text)
    else:
        send(uid, MANIFESTO + "\n\nКнопки внизу — жмите 👇", main_kb())


def process_expired():
    with db_lock:
        rows = db.execute(
            """SELECT id, user, owner_id, post_id, link, deadline
               FROM assignments WHERE closed=0""").fetchall()
    for aid, user, owner_id, post_id, link, deadline in rows:
        if from_iso(deadline) > now():
            continue
        like, comment, repost = check_actions(user, owner_id, post_id)
        if like:
            extra = [x for x, ok in (("комментарий", comment), ("репост", repost)) if ok]
            tail = f" Плюс: {', '.join(extra)}." if extra else ""
            send(user, f"✅ Задание по посту {link} засчитано.{tail}", main_kb())
        else:
            ban_user(user)
            send(user, f"⛔ Лайк на {link} не поставлен за {WINDOW_HOURS} ч. "
                       f"Бан на {BAN_HOURS} ч.\n"
                       "🚑 Если были причины — напишите админу.", main_kb())
        with db_lock:
            db.execute("UPDATE assignments SET closed=1 WHERE id=?", (aid,))
            db.commit()
        time.sleep(1)
    with db_lock:
        rows = db.execute("SELECT key, created FROM posts WHERE active=1").fetchall()
        for key, created in rows:
            if from_iso(created) < now() - dt.timedelta(hours=WINDOW_HOURS):
                db.execute("UPDATE posts SET active=0 WHERE key=?", (key,))
        db.commit()


def background():
    while True:
        try:
            process_expired()
        except Exception as e:
            print("Ошибка фоновой проверки:", e)
        time.sleep(CHECK_INTERVAL)


def main():
    if not TOKEN:
        print("ОШИБКА: не задан токен. Добавьте переменную окружения VK_TOKEN "
              "(в панели Bothost) или впишите токен в код локально.")
        return
    threading.Thread(target=background, daemon=True).start()
    longpoll = VkBotLongPoll(vk_session, GROUP_ID)
    print("Бот запущен.")
    while True:
        try:
            for event in longpoll.listen():
                if event.type == VkBotEventType.MESSAGE_NEW:
                    msg = (event.object["message"] if "message" in event.object
                           else event.object)
                    uid = msg["from_id"]
                    text = (msg.get("text") or "").strip().lower()
                    if uid > 0 and text:
                        try:
                            handle(uid, text)
                        except Exception as e:
                            print("Ошибка обработки:", e)
        except Exception as e:
            print("Ошибка Long Poll, перезапуск через 10 сек:", e)
            time.sleep(10)
            longpoll = VkBotLongPoll(vk_session, GROUP_ID)


if __name__ == "__main__":
    main()
