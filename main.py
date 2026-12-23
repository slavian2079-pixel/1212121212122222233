# -*- coding: utf-8 -*-
"""
Бот взаимной активности ВКонтакте.

Механика:
- участник отправляет ссылку на пост;
- бот собирает участников в круги по PAIR_SIZE человек;
- каждый обязан поставить лайк постам собеседников за WINDOW_HOURS часов
  и нажать "✅ Проверить" (или дождаться автопроверки);
- не поставил лайк — бан на BAN_HOURS часов;
- "🚑 Форс-мажор" — пауза на FM_HOURS часов, не чаще раза в FM_COOLDOWN_DAYS дней;
- админ-команды: "статистика", "разбан id...", "пауза id...".
"""

import json
import logging
import os
import random
import re
import sqlite3
import sys
import threading
import time

# ---------- подхват .env (если запущено не в Bothost) ----------
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

import vk_api
from vk_api.bot_longpoll import VkBotLongPoll, VkBotEventType

# ================= НАСТРОЙКИ =================
TOKEN = os.environ.get("VK_TOKEN", "")
GROUP_ID = int(os.environ.get("GROUP_ID", "244414371"))
GROUP_URL = os.environ.get("GROUP_URL", "https://vk.ru/club244414371")
ADMIN_IDS = {int(x) for x in os.environ.get("ADMIN_IDS", "685756355").split(",") if x}
PAIR_SIZE = int(os.environ.get("PAIR_SIZE", "3"))
WINDOW_HOURS = int(os.environ.get("WINDOW_HOURS", "24"))
BAN_HOURS = int(os.environ.get("BAN_HOURS", "48"))
FM_HOURS = int(os.environ.get("FM_HOURS", "48"))
FM_COOLDOWN_DAYS = int(os.environ.get("FM_COOLDOWN_DAYS", "7"))
CHECK_INTERVAL = int(os.environ.get("CHECK_INTERVAL", "300"))
DB_PATH = os.environ.get("DB_PATH", "activity_bot.db")
# =============================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("bot")

if not TOKEN:
    log.error(
        "Не задан VK_TOKEN. Добавьте переменную окружения VK_TOKEN "
        "в панели хостинга или в файл .env рядом с main.py."
    )
    sys.exit(1)

vk_session = vk_api.VkApi(token=TOKEN)
vk = vk_session.get_api()
longpoll = None

DAY = 86400
LINK_RE = re.compile(
    r"(?:https?://)?(?:m\.)?(?:vk\.com|vk\.ru)/wall-?\d+_\d+", re.IGNORECASE
)
DB_LOCK = threading.Lock()


# ---------------- БАЗА ДАННЫХ ----------------
def db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db():
    with DB_LOCK:
        c = db()
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id      INTEGER PRIMARY KEY,
                joined       REAL,
                banned_until REAL DEFAULT 0,
                paused_until REAL DEFAULT 0,
                fm_last      REAL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS posts (
                user_id INTEGER PRIMARY KEY,
                link    TEXT,
                used    INTEGER DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS rounds (
                id       INTEGER PRIMARY KEY,
                deadline REAL,
                closed   INTEGER DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS assigns (
                id        INTEGER PRIMARY KEY AUTOINCREMENT,
                round_id  INTEGER,
                giver_id  INTEGER,
                recv_id   INTEGER,
                confirmed INTEGER DEFAULT 0
            );
            """
        )
        try:
            c.execute("ALTER TABLE rounds ADD COLUMN notified INTEGER DEFAULT 0")
        except sqlite3.OperationalError:
            pass
        c.commit()
        c.close()


def ensure_user(uid):
    with DB_LOCK:
        c = db()
        c.execute(
            "INSERT OR IGNORE INTO users (user_id, joined) VALUES (?, ?)",
            (uid, time.time()),
        )
        c.commit()
        c.close()


def get_user(uid):
    with DB_LOCK:
        c = db()
        r = c.execute("SELECT * FROM users WHERE user_id=?", (uid,)).fetchone()
        c.close()
        return r


def get_post(uid):
    with DB_LOCK:
        c = db()
        r = c.execute(
            "SELECT link, used FROM posts WHERE user_id=?", (uid,)
        ).fetchone()
        c.close()
        return r


def set_post(uid, link):
    with DB_LOCK:
        c = db()
        c.execute(
            "INSERT INTO posts (user_id, link, used) VALUES (?, ?, 0) "
            "ON CONFLICT(user_id) DO UPDATE SET link=excluded.link, used=0",
            (uid, link),
        )
        c.commit()
        c.close()


def is_banned(uid):
    u = get_user(uid)
    return bool(u and u[2] > time.time())


def is_paused(uid):
    u = get_user(uid)
    return bool(u and u[3] > time.time())


def next_round_id():
    with DB_LOCK:
        c = db()
        r = c.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM rounds").fetchone()
        c.close()
        return r[0]


def fmt_left(ts):
    left = int(ts - time.time())
    if left <= 0:
        return "истекла"
    h, m = left // 3600, (left % 3600) // 60
    return f"{h} ч {m:02d} мин"


# ---------------- ОТПРАВКА ----------------
def send(uid, text):
    vk.messages.send(
        user_id=uid,
        message=text,
        random_id=random.randrange(10 ** 9),
        keyboard=KEYBOARD,
    )


KEYBOARD = json.dumps(
    {
        "one_time": False,
        "buttons": [
            [
                {"action": {"type": "text", "label": "⚡ Активность"}, "color": "primary"},
                {"action": {"type": "text", "label": "✅ Проверить"}, "color": "positive"},
            ],
            [
                {"action": {"type": "text", "label": "🔁 Реролл"}, "color": "secondary"},
                {"action": {"type": "text", "label": "🚑 Форс-мажор"}, "color": "negative"},
            ],
            [
                {"action": {"type": "text", "label": "🎉 Я вернулся"}, "color": "secondary"},
            ],
        ],
    },
    ensure_ascii=False,
)

MANIFEST = (
    "⚡ Бот взаимной активности.\n\n"
    f"Как это работает:\n"
    f"1. Отправьте сюда ссылку на свой пост.\n"
    f"2. Бот соберёт вас в группу по {PAIR_SIZE} человека и пришлёт ссылки на посты "
    f"собеседников.\n"
    f"3. Поставьте каждому лайк и нажмите «✅ Проверить» — или сделайте это в течение "
    f"{WINDOW_HOURS} ч, до автопроверки.\n"
    f"4. Не поставил лайк — бан {BAN_HOURS} ч.\n\n"
    f"Кнопки:\n"
    f"• 🔁 Реролл — заменить пост собеседника на другой.\n"
    f"• 🚑 Форс-мажор — пауза на {FM_HOURS} ч, не чаще раза в {FM_COOLDOWN_DAYS} дн.\n"
    f"• 🎉 Я вернулся — досрочно снять паузу.\n\n"
    f"Группа: {GROUP_URL}"
)


# ---------------- КОМАНДЫ ----------------
def cmd_activity(uid):
    ensure_user(uid)
    u = get_user(uid)
    now = time.time()
    status = []
    if u[2] > now:
        status.append(f"⛔ Бан: ещё {fmt_left(u[2])}")
    if u[3] > now:
        status.append(f"⏸ Пауза: ещё {fmt_left(u[3])}")
    post = get_post(uid)
    if post and not post[1]:
        status.append("📝 Пост в очереди — ждём набора группы.")
    if status:
        send(uid, "⚡ Ваш статус:\n" + "\n".join(status) + "\n\n" + MANIFEST)
    else:
        send(uid, MANIFEST + "\n\nСейчас вы свободны — отправьте ссылку на пост.")


def cmd_check(uid):
    ensure_user(uid)
    now = time.time()
    with DB_LOCK:
        c = db()
        row = c.execute(
            "SELECT id, round_id FROM assigns WHERE recv_id=? AND confirmed=0",
            (uid,),
        ).fetchone()
        if not row:
            c.close()
            send(uid, "✅ Открытых заданий нет — вы молодец!")
            return
        aid, round_id = row
        c.execute("UPDATE assigns SET confirmed=1 WHERE id=?", (aid,))
        total, confirmed = c.execute(
            "SELECT COUNT(*), SUM(confirmed) FROM assigns WHERE round_id=?",
            (round_id,),
        ).fetchone()
        if confirmed == total:
            c.execute("UPDATE rounds SET closed=1 WHERE id=?", (round_id,))
            members = [
                r[0]
                for r in c.execute(
                    "SELECT DISTINCT giver_id FROM assigns WHERE round_id=?",
                    (round_id,),
                ).fetchall()
            ]
        else:
            members = []
        c.commit()
        c.close()
    for m in members:
        with DB_LOCK:
            c = db()
            c.execute("UPDATE posts SET used=1 WHERE user_id=?", (m,))
            c.commit()
            c.close()
        try:
            send(m, "🎉 Круг завершён! Все поставили лайки. Отправьте новый пост для следующего круга.")
        except Exception as e:
            log.warning("Закрытие круга -> %s: %s", m, e)


def cmd_reroll(uid):
    ensure_user(uid)
    if is_banned(uid):
        send(uid, "⛔ Вы забанены — реролл недоступен.")
        return
    with DB_LOCK:
        c = db()
        row = c.execute(
            "SELECT id, giver_id, round_id FROM assigns WHERE recv_id=? AND confirmed=0",
            (uid,),
        ).fetchone()
        if not row:
            c.close()
            send(uid, "🔁 Открытых заданий нет.")
            return
        aid, old_giver, round_id = row
        busy = {
            r[0]
            for r in c.execute(
                "SELECT giver_id FROM assigns WHERE round_id=?", (round_id,)
            ).fetchall()
        }
        busy.add(uid)
        busy.add(old_giver)
        now = time.time()
        pool = [
            r[0]
            for r in c.execute(
                "SELECT u.user_id FROM users u JOIN posts p ON p.user_id=u.user_id "
                "WHERE u.banned_until<? AND u.paused_until<? AND p.used=0 "
                "AND p.link IS NOT NULL",
                (now, now),
            ).fetchall()
        ]
        pool = [p for p in pool if p not in busy]
        if not pool:
            c.close()
            send(uid, "🔁 Свободных участников нет — попробуйте позже.")
            return
        new_giver = random.choice(pool)
        c.execute("UPDATE assigns SET giver_id=? WHERE id=?", (new_giver, aid))
        link = c.execute(
            "SELECT link FROM posts WHERE user_id=?", (new_giver,)
        ).fetchone()[0]
        c.execute("UPDATE posts SET used=1 WHERE user_id=?", (new_giver,))
        c.commit()
        c.close()
    try:
        send(uid, f"🔁 Новое задание: лайк посту {link}. Дедлайн прежний.")
    except Exception as e:
        log.warning("Реролл -> %s: %s", uid, e)


def cmd_fm(uid):
    ensure_user(uid)
    now = time.time()
    u = get_user(uid)
    if now - (u[4] or 0) < FM_COOLDOWN_DAYS * DAY:
        left_days = (FM_COOLDOWN_DAYS * DAY - (now - u[4])) / DAY
        send(
            uid,
            f"🚑 Форс-мажор доступен не чаще раза в {FM_COOLDOWN_DAYS} дн. "
            f"Следующий через {left_days:.1f} дн.",
        )
        return
    with DB_LOCK:
        c = db()
        c.execute(
            "UPDATE users SET paused_until=?, fm_last=? WHERE user_id=?",
            (now + FM_HOURS * 3600, now, uid),
        )
        c.execute("DELETE FROM assigns WHERE recv_id=? AND confirmed=0", (uid,))
        c.execute("UPDATE posts SET used=1 WHERE user_id=?", (uid,))
        c.commit()
        c.close()
    until = time.strftime("%H:%M %d.%m", time.localtime(now + FM_HOURS * 3600))
    send(
        uid,
        f"🚑 Пауза включена до {until}. Из текущего круга вы выведены. "
        "Нажмите «🎉 Я вернулся», когда будете готовы.",
    )


def cmd_back(uid):
    ensure_user(uid)
    with DB_LOCK:
        c = db()
        c.execute("UPDATE users SET paused_until=0 WHERE user_id=?", (uid,))
        c.commit()
        c.close()
    send(uid, "🎉 С возвращением! Пауза снята. Отправьте ссылку на пост.")


def cmd_stats(admin_id):
    now = time.time()
    with DB_LOCK:
        c = db()
        total = c.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        banned = c.execute(
            "SELECT COUNT(*) FROM users WHERE banned_until>?", (now,)
        ).fetchone()[0]
        paused = c.execute(
            "SELECT COUNT(*) FROM users WHERE paused_until>?", (now,)
        ).fetchone()[0]
        queued = c.execute(
            "SELECT COUNT(*) FROM posts WHERE used=0 AND link IS NOT NULL"
        ).fetchone()[0]
        open_rounds = c.execute(
            "SELECT COUNT(*) FROM rounds WHERE closed=0"
        ).fetchone()[0]
        c.close()
    try:
        send(
            admin_id,
            f"📊 Статистика:\nУчастников: {total}\nВ бане: {banned}\nНа паузе: {paused}\n"
            f"Постов в очереди: {queued}\nОткрытых кругов: {open_rounds}",
        )
    except Exception as e:
        log.warning("Статистика: %s", e)


def _extract_id(arg):
    m = re.search(r"-?\d+", arg)
    return int(m.group()) if m else None


def cmd_unban(admin_id, arg):
    target = _extract_id(arg)
    if target is None:
        send(admin_id, "Использование: «разбан id123456»")
        return
    with DB_LOCK:
        c = db()
        c.execute(
            "UPDATE users SET banned_until=0, paused_until=0 WHERE user_id=?",
            (target,),
        )
        c.commit()
        c.close()
    send(admin_id, f"🔓 Пользователь id{target} разбанен, пауза снята.")


def cmd_pause(admin_id, arg):
    target = _extract_id(arg)
    if target is None:
        send(admin_id, "Использование: «пауза id123456»")
        return
    ensure_user(target)
    now = time.time()
    with DB_LOCK:
        c = db()
        c.execute(
            "UPDATE users SET paused_until=?, fm_last=? WHERE user_id=?",
            (now + FM_HOURS * 3600, now, target),
        )
        c.execute("DELETE FROM assigns WHERE recv_id=? AND confirmed=0", (target,))
        c.commit()
        c.close()
    send(admin_id, f"⏸ Пауза принудительно включена для id{target} на {FM_HOURS} ч.")


# ---------------- КРУГИ ----------------
def close_expired_rounds():
    now = time.time()
    with DB_LOCK:
        c = db()
        expired = [
            r[0]
            for r in c.execute(
                "SELECT id FROM rounds WHERE closed=0 AND deadline<=?", (now,)
            ).fetchall()
        ]
        bad, good = [], []
        for rid in expired:
            c.execute("UPDATE rounds SET closed=1 WHERE id=?", (rid,))
            for r in c.execute(
                "SELECT recv_id, confirmed FROM assigns WHERE round_id=?", (rid,)
            ).fetchall():
                recv, conf = r
                if conf:
                    good.append(recv)
                else:
                    bad.append(recv)
                    c.execute(
                        "UPDATE users SET banned_until=? WHERE user_id=?",
                        (now + BAN_HOURS * 3600, recv),
                    )
                c.execute("UPDATE posts SET used=1 WHERE user_id=?", (recv,))
        c.commit()
        c.close()
    for uid in bad:
        try:
            send(uid, f"⛔ Лайк не засчитан — бан на {BAN_HOURS} ч.")
        except Exception as e:
            log.warning("Бан-уведомление %s: %s", uid, e)
    for uid in good:
        try:
            send(uid, "🎉 Круг завершён. Отправьте новый пост для следующего круга.")
        except Exception as e:
            log.warning("Закрытие круга %s: %s", uid, e)
    if expired:
        log.info("Закрыто кругов: %d, банов: %d", len(expired), len(bad))


def form_rounds():
    now = time.time()
    with DB_LOCK:
        c = db()
        pool = [
            r[0]
            for r in c.execute(
                "SELECT u.user_id FROM users u JOIN posts p ON p.user_id=u.user_id "
                "WHERE p.used=0 AND p.link IS NOT NULL "
                "AND u.banned_until<? AND u.paused_until<?",
                (now, now),
            ).fetchall()
        ]
        if len(pool) < 2:
            c.close()
            return
        random.shuffle(pool)
        created = []
        for i in range(0, len(pool) - PAIR_SIZE + 1, PAIR_SIZE):
            group = pool[i:i + PAIR_SIZE]
            rid = next_round_id()
            deadline = now + WINDOW_HOURS * 3600
            c.execute(
                "INSERT INTO rounds (id, deadline, notified) VALUES (?, ?, 0)",
                (rid, deadline),
            )
            for j, uid in enumerate(group):
                giver = group[(j + 1) % len(group)]
                c.execute(
                    "INSERT INTO assigns (round_id, giver_id, recv_id) VALUES (?, ?, ?)",
                    (rid, giver, uid),
                )
            for uid in group:
                c.execute("UPDATE posts SET used=1 WHERE user_id=?", (uid,))
            created.append((rid, list(zip(group, [group[(j + 1) % len(group)] for j in range(len(group))]))))
        c.commit()
        c.close()
    if created:
        log.info("Создано кругов: %d", len(created))
        for rid, pairs in created:
            for recv, giver in pairs:
                post = get_post(giver)
                link = post[0] if post else GROUP_URL
                try:
                    send(
                        recv,
                        f"🔔 Новый круг!\nЗадание: лайк посту {link}\n"
                        f"Дедлайн: {WINDOW_HOURS} ч. Поставьте лайк и нажмите «✅ Проверить».",
                    )
                except Exception as e:
                    log.warning("Рассылка круга %d -> %s: %s", rid, recv, e)


# ---------------- ФОНОВЫЙ ЦИКЛ ----------------
def background_loop():
    while True:
        try:
            close_expired_rounds()
            form_rounds()
        except Exception:
            log.exception("Ошибка фонового цикла")
        time.sleep(CHECK_INTERVAL)


# ---------------- ГЛАВНЫЙ ЦИКЛ ----------------
def handle_message(uid, text):
    text = (text or "").strip()
    if not text:
        return
    m = LINK_RE.search(text)
    if m:
        ensure_user(uid)
        if is_banned(uid):
            u = get_user(uid)
            send(uid, f"⛔ Вы забанены, осталось {fmt_left(u[2])}.")
            return
        if is_paused(uid):
            u = get_user(uid)
            send(uid, f"⏸ Вы на паузе ещё {fmt_left(u[3])}. Нажмите «🎉 Я вернулся», если готовы.")
            return
        set_post(uid, m.group())
        send(uid, "📝 Пост принят! Как только наберётся группа — пришлю задание.")
        return

    if text == "⚡ Активность":
        cmd_activity(uid)
    elif text == "✅ Проверить":
        cmd_check(uid)
    elif text == "🔁 Реролл":
        cmd_reroll(uid)
    elif text == "🚑 Форс-мажор":
        cmd_fm(uid)
    elif text == "🎉 Я вернулся":
        cmd_back(uid)
    elif uid in ADMIN_IDS and text.lower().startswith("статистика"):
        cmd_stats(uid)
    elif uid in ADMIN_IDS and text.lower().startswith("разбан"):
        cmd_unban(uid, text)
    elif uid in ADMIN_IDS and text.lower().startswith("пауза"):
        cmd_pause(uid, text)
    else:
        send(uid, "Не понял 🙈 Пришлите ссылку на пост или нажмите кнопку.")


def listen():
    global longpoll
    backoff = 10
    while True:
        try:
            if longpoll is None:
                longpoll = VkBotLongPoll(vk_session, GROUP_ID)
            for event in longpoll.listen():
                if event.type == VkBotEventType.MESSAGE_NEW:
                    msg = event.object
                    if msg.get("from_id") and msg.get("text"):
                        try:
                            handle_message(msg["from_id"], msg["text"])
                        except Exception:
                            log.exception("Ошибка обработки сообщения")
        except Exception as e:
            log.warning("Long Poll потерян (%s). Переподключение через %d с...", e, backoff)
            longpoll = None
            time.sleep(backoff)
            backoff = min(backoff * 2, 300)
        else:
            backoff = 10


def main():
    init_db()
    log.info("Бот запущен.")
    threading.Thread(target=background_loop, daemon=True).start()
    listen()


if __name__ == "__main__":
    main()
