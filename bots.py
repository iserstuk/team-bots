import asyncio
import logging
import os
import re
import secrets
from contextlib import suppress

from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import DefaultKeyBuilder
from aiogram.fsm.storage.redis import RedisStorage
from aiogram.types import (
    CallbackQuery, ChatJoinRequest, ErrorEvent, InlineKeyboardButton,
    InlineKeyboardMarkup, KeyboardButton, Message, ReplyKeyboardMarkup,
)
from aiogram.utils.token import TokenValidationError
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

import infra as x


PROFILE = "👤 Профиль"
PAYOUTS = "💸 Выплаты"
DIRECTIONS = "📌 Направления"
SUPPORT = "🛟 ТП"
MIRROR = "🪞 Создать зеркало"

owners = {}       # mirror_bot_id -> Telegram ID владельца
children = {}     # mirror_bot_id -> (Dispatcher, Task)
TOKEN_LIKE = re.compile(r"\b[0-9]{5,16}:[A-Za-z0-9_-]{20,}")


def ik(*rows):
    return InlineKeyboardMarkup(inline_keyboard=list(rows))


def cb(title, data):
    return InlineKeyboardButton(text=title, callback_data=data)


def reply_kb(rows):
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=v) for v in row] for row in rows],
        resize_keyboard=True,
    )


def info_pages(level):
    fields = {
        "📜 Правила": "RULES_TEXT",
        "🎓 Академия": "ACADEMY_URL",
        "💳 Карта / Прямые переводы": "CARD_INFO",
    }
    if level == 2:
        fields.update({
            "👥 Комьюнити": "COMMUNITY_URL",
            "🏆 Ежемесячный конкурс": "CONTEST_TEXT",
        })
    else:
        fields["🚀 Основной уровень команды"] = "UPGRADE_TEXT"
    return {title: os.environ[k] for title, k in fields.items() if os.getenv(k)}


def menu(level, bot_id):
    rows = [[PROFILE, PAYOUTS], [DIRECTIONS, SUPPORT]]
    titles = list(info_pages(level))
    rows.extend(titles[i:i + 2] for i in range(0, len(titles), 2))
    if level == 2 and bot_id == x.main.id:
        rows.append([MIRROR])
    return reply_kb(rows)


def money(kopecks):
    return f"{kopecks // 100},{kopecks % 100:02d} ₽"


async def remember(tg):
    async with x.db.begin() as conn:
        return await x.one(conn, """
            INSERT INTO users(id, username, tag) VALUES (:id, :name, :tag)
            ON CONFLICT(id) DO UPDATE SET username = excluded.username
            RETURNING id, username, tag, lvl, active, mirror_id, mirror_name
        """, id=tg.id, name=tg.username, tag="#TZY" + secrets.token_hex(4))


async def access(m, bot, u):
    """Единая проверка для меню, старых кнопок и действий в FSM."""
    if not u["active"]:
        await m.answer("Доступ отключён. Обратитесь к администратору.")
        return False
    if not u["lvl"]:
        await m.answer(f"Сначала подайте заявку: @{x.names[x.app.id]}")
        return False

    if bot.id == x.main.id and u["lvl"] == 2 and u["mirror_id"]:
        await m.answer(
            f"Ваше рабочее зеркало: @{u['mirror_name']}.\n"
            "Чтобы отключить его и подключить другое, используйте /unlink."
        )
        return False

    if bot.id != x.main.id and (
        u["lvl"] != 2 or u["mirror_id"] != bot.id or owners.get(bot.id) != u["id"]
    ):
        await m.answer("Это персональное зеркало другого пользователя.")
        return False

    missing = []
    try:
        for room in x.rooms[u["lvl"]]:
            member = await x.main.get_chat_member(room, u["id"])
            if member.status in {"creator", "administrator", "member"}:
                continue
            if member.status == "restricted" and member.is_member:
                continue
            missing.append(room)

        if missing:
            buttons = []
            for i, room in enumerate(missing, 1):
                url = await x.invite(u["id"], room)
                buttons.append([InlineKeyboardButton(text=f"Вступить · {i}", url=url)])
            buttons.append([cb("✅ Я подписался", "check_sub")])
            await m.answer(
                "Для доступа вступите в перечисленные чаты или каналы. "
                "После одобрения нажмите «Я подписался».",
                reply_markup=ik(*buttons),
            )
            return False
    except TelegramAPIError:
        await m.answer("Не удалось проверить подписку. Попросите администратора "
                       "проверить ID каналов и права главного бота.")
        return False

    return True


async def join_request(j: ChatJoinRequest, bot: Bot):
    link = j.invite_link
    if bot.id != x.main.id or not link or link.creator.id != bot.id:
        return
    name = link.name or ""
    if not name.startswith("team:"):
        return  # Не трогаем заявки по обычным ссылкам администраторов.

    uid = j.from_user.id
    users = await x.rows("SELECT lvl, active FROM users WHERE id=:id", id=uid)
    allowed = (
        name == f"team:{uid}" and users and users[0]["active"]
        and j.chat.id in x.rooms.get(users[0]["lvl"], [])
    )
    if not allowed:
        await bot.decline_chat_join_request(j.chat.id, uid)
        return

    await bot.approve_chat_join_request(j.chat.id, uid)
    await x.cache.delete(f"team:invite:{j.chat.id}:{uid}")
    with suppress(TelegramAPIError):
        await bot.revoke_chat_invite_link(j.chat.id, link.invite_link)


async def application(m, state, u, mode, body):
    if not u["active"]:
        return await m.answer("Доступ отключён.")
    if u["lvl"]:
        return await m.answer(f"Заявка уже принята. Главный бот: @{x.names[x.main.id]}")

    if mode != "application":
        pending = await x.rows(
            "SELECT id FROM applications WHERE uid=:u AND status='new'", u=u["id"]
        )
        if pending:
            return await m.answer(f"Заявка #{pending[0]['id']} ожидает решения.")
        await state.set_state("application")
        return await m.answer("Напишите одним сообщением: как к вам обращаться, "
                              "интересующее направление и ваш опыт. /cancel — отмена.")

    if not body or len(body) > 2000:
        return await m.answer("Нужен текст заявки длиной от 1 до 2000 символов.")

    async with x.db.begin() as conn:
        row = await x.one(conn, """
            INSERT INTO applications(uid, body)
            SELECT id, :b FROM users WHERE id=:u AND active AND lvl=0
            ON CONFLICT DO NOTHING RETURNING id
        """, b=body, u=u["id"])
        if row:
            n = row["id"]
            buttons = ik(
                [cb("На испытательный", f"app:prob:{n}"),
                 cb("На основной", f"app:main:{n}")],
                [cb("Отклонить", f"app:reject:{n}")],
            )
            await x.enqueue(
                conn, x.main.id, x.app_chat,
                f"📝 Заявка #{n}\nID: {u['id']}\n"
                f"Username: {u['username'] or '—'}\n\n{body}", buttons,
            )

    await state.clear()
    await m.answer(f"Заявка #{row['id']} зарегистрирована." if row
                   else "Новая заявка не требуется. Проверьте статус через /start.")


async def connect_mirror(m, state, uid, token):
    try:
        probe = Bot(token)
        try:
            me = await probe.get_me()
            webhook = await probe.get_webhook_info()
        finally:
            await probe.session.close()
    except (TokenValidationError, TelegramAPIError, ValueError):
        return await m.answer("Не удалось проверить токен. Пришлите токен вашего "
                              "нового бота или нажмите /cancel.")

    if me.id in x.live or webhook.url:
        return await m.answer("Этот бот уже используется. Нужен отдельный бот "
                              "без активного webhook и другого polling-процесса.")

    try:
        async with x.db.begin() as conn:
            saved = await x.one(conn, """
                UPDATE users SET mirror_id=:b, mirror_name=:n, mirror_token=:t
                WHERE id=:u AND lvl=2 AND active AND mirror_id IS NULL
                RETURNING id
            """, b=me.id, n=me.username, t=x.cipher.encrypt(token.encode()), u=uid)
    except IntegrityError:
        saved = None

    if not saved:
        await state.clear()
        return await m.answer("Не удалось привязать зеркало. Проверьте /start.")

    launch_mirror(token, uid)
    await state.clear()
    await m.answer(f"Зеркало подключено: @{me.username}. Откройте его и нажмите /start.")


async def private(m: Message, bot: Bot, state: FSMContext):
    uid = m.from_user.id
    if bot.id not in (x.main.id, x.app.id) and owners.get(bot.id) != uid:
        return await m.answer("Это персональное зеркало. Доступ закрыт.")

    body = (m.text or "").strip()
    cmd = body.split(maxsplit=1)[0].split("@")[0] if body.startswith("/") else ""
    mode = await state.get_state()

    # Не пересылаем случайно присланный токен в заявку или обращение ТП.
    if (mode == "token" and not cmd) or TOKEN_LIKE.search(body):
        with suppress(TelegramAPIError):
            await m.delete()
        if mode != "token" or bot.id != x.main.id:
            return await m.answer("Токены здесь не принимаются. Если отправили "
                                  "действующий токен по ошибке, отзовите его в @BotFather.")

    if cmd in ("/start", "/menu", "/cancel"):
        await state.clear()
        mode = None
    if cmd == "/cancel":
        return await m.answer("Действие отменено. /start — вернуться.")

    u = await remember(m.from_user)

    if bot.id == x.app.id:
        return await application(m, state, u, mode, body)

    if cmd == "/unlink" and bot.id == x.main.id:
        mid = u["mirror_id"]
        if mid:
            async with x.db.begin() as conn:
                await conn.execute(text("""
                    UPDATE users SET mirror_id=NULL, mirror_name=NULL, mirror_token=NULL
                    WHERE id=:u AND mirror_id=:b
                """), {"u": uid, "b": mid})
            await stop_mirror(mid)
        await state.clear()
        return await m.answer("Зеркало отключено. Для отзыва самого токена используйте "
                              "@BotFather. /start — вернуться в меню.")

    if not await access(m, bot, u):
        await state.clear()
        return

    level = u["lvl"]
    if mode == "token" and bot.id == x.main.id and level == 2:
        return await connect_mirror(m, state, uid, body)

    if mode and mode.startswith("ticket:"):
        dept = mode.partition(":")[2]
        if not body or len(body) > 2000:
            return await m.answer("Пришлите вопрос текстом, до 2000 символов.")
        async with x.db.begin() as conn:
            row = await x.one(conn, """
                INSERT INTO tickets(uid, origin_bot, staff_chat, question)
                VALUES (:u, :b, :c, :q) RETURNING id
            """, u=uid, b=bot.id, c=x.support[dept], q=body)
            n = row["id"]
            await x.enqueue(conn, x.main.id, x.support[dept],
                            f"🛟 ТП {dept} · #{n}\nУчастник: {u['tag']}\n\n"
                            f"{body}\n\nОтвет: /reply {n} текст")
        await state.clear()
        return await m.answer(f"Обращение #{n} зарегистрировано.",
                              reply_markup=menu(level, bot.id))

    if body == MIRROR and bot.id == x.main.id and level == 2:
        await state.set_state("token")
        return await m.answer(
            "Создайте отдельного бота в @BotFather и пришлите его токен "
            "следующим сообщением в этот личный чат. Присылайте только токен "
            "бота, которым управляете вы. /cancel — отмена."
        )

    if body == PROFILE:
        return await m.answer(
            f"👤 {u['username'] or 'Без username'}\nID: {uid}\n"
            f"Тег участника: {u['tag']}\n"
            f"Уровень: {['Новый', 'Испытательный', 'Основной'][level]}\n"
            f"Зеркало: {('@' + u['mirror_name']) if u['mirror_name'] else '—'}"
        )

    if body == DIRECTIONS:
        data = await x.rows("SELECT * FROM directions ORDER BY id")
        return await m.answer("\n".join(
            f"#{r['id']} {r['title']} — {r['pct_main'] if level == 2 else r['pct_prob']}%"
            for r in data
        ) or "Пока нет направлений.")

    if body == PAYOUTS:
        data = await x.rows("""
            SELECT id, share, paid_at FROM payouts WHERE uid=:u ORDER BY id DESC LIMIT 15
        """, u=uid)
        return await m.answer("\n".join(
            f"#{r['id']} · {money(r['share'])} · "
            f"{'выплачено' if r['paid_at'] else 'ожидает выплаты'}" for r in data
        ) or "Выплат пока нет.")

    if body == SUPPORT:
        return await m.answer("Выберите отдел:", reply_markup=reply_kb(
            [[f"ТП {dept}" for dept in x.support], ["/menu"]]
        ))
    if body.startswith("ТП ") and body[3:] in x.support:
        await state.set_state("ticket:" + body[3:])
        return await m.answer("Опишите вопрос одним сообщением. Не присылайте "
                              "пароли, токены и банковские реквизиты. /cancel — отмена.")

    pages = info_pages(level)
    if body in pages:
        return await m.answer(pages[body])
    await m.answer("Главное меню:", reply_markup=menu(level, bot.id))


async def check_sub(c: CallbackQuery, bot: Bot):
    await c.answer()
    if not isinstance(c.message, Message) or bot.id == x.app.id:
        return
    u = await remember(c.from_user)
    if await access(c.message, bot, u):
        await c.message.answer("Подписка подтверждена.", reply_markup=menu(u["lvl"], bot.id))


async def staff_callback(c: CallbackQuery, bot: Bot):
    m = c.message
    if bot.id != x.main.id or not isinstance(m, Message) or c.from_user.id not in x.admins:
        return await c.answer("Недостаточно прав.", show_alert=True)

    parts = (c.data or "").split(":")
    decision = (
        len(parts) == 3 and parts[0] == "app" and parts[1] in ("prob", "main", "reject")
        and m.chat.id == x.app_chat
    )
    payment = len(parts) == 2 and parts[0] == "paid" and m.chat.id == x.pay_chat
    if not (decision or payment) or not re.fullmatch(r"[0-9]{1,18}", parts[-1]):
        return await c.answer("Кнопка недействительна.", show_alert=True)

    await c.answer()
    n = int(parts[-1])
    admin = c.from_user.id

    async with x.db.begin() as conn:
        if decision:
            action = parts[1]
            row = await x.one(conn, """
                UPDATE applications SET status=:s, decided_by=:a
                WHERE id=:id AND status='new' RETURNING uid
            """, s=action, a=admin, id=n)
            if row:
                uid = row["uid"]
                level = {"prob": 1, "main": 2, "reject": 0}[action]
                result = {"prob": "Принят на испытательный уровень",
                          "main": "Принят на основной уровень",
                          "reject": "Заявка отклонена"}[action]
                notice = f"Заявка #{n}: {result}."
                if level:
                    await conn.execute(text("UPDATE users SET lvl=:l WHERE id=:u"),
                                       {"l": level, "u": uid})
                    notice += f"\nГлавный бот: @{x.names[x.main.id]}"
                await x.enqueue(conn, x.app.id, uid, notice,
                                invite_for=x.rooms[level][0] if level else None)
        else:
            row = await x.one(conn, """
                UPDATE payouts SET paid_at=now(), paid_by=:a
                WHERE id=:id AND paid_at IS NULL RETURNING id
            """, a=admin, id=n)
            result = f"Выплата #{n} отмечена выплаченной"

    if not row:
        return await m.reply("Эта запись уже обработана или не найдена.")
    with suppress(TelegramBadRequest):
        # У общего списка /unpaid могут быть кнопки для других выплат.
        if payment and m.reply_markup and len(m.reply_markup.inline_keyboard) > 1:
            remaining = [
                [b for b in line if b.callback_data != c.data]
                for line in m.reply_markup.inline_keyboard
            ]
            await m.edit_reply_markup(reply_markup=ik(*(line for line in remaining if line)))
        else:
            await m.edit_text((m.text or "") + f"\n\n✅ {result}")


def positive(s):
    if not re.fullmatch(r"[1-9][0-9]{0,17}", s):
        raise ValueError
    return int(s)


async def staff_message(m: Message, bot: Bot):
    if bot.id != x.main.id or not m.from_user or m.from_user.id not in x.admins:
        return
    parts = m.text.split()
    if not parts:
        return
    cmd = parts[0].split("@")[0]
    chat = m.chat.id

    if cmd == "/reply" and chat in x.support.values():
        a = m.text.split(maxsplit=2)
        if len(a) != 3 or not re.fullmatch(r"[0-9]{1,18}", a[1]) or len(a[2]) > 3000:
            return await m.reply("Формат: /reply НОМЕР текст ответа (до 3000 символов)")
        async with x.db.begin() as conn:
            row = await x.one(conn, """
                UPDATE tickets SET answer=:b, answered_by=:a
                WHERE id=:id AND staff_chat=:c AND answer IS NULL
                RETURNING uid, origin_bot
            """, b=a[2], a=m.from_user.id, id=int(a[1]), c=chat)
            if row:
                await x.enqueue(conn, row["origin_bot"], row["uid"],
                                f"Ответ ТП по обращению #{a[1]}:\n\n{a[2]}")
        return await m.reply("Ответ поставлен в очередь." if row
                             else "Обращение не найдено в этом отделе или уже закрыто.")

    if chat != x.pay_chat:
        return

    if cmd == "/unpaid":
        data = await x.rows("""
            SELECT p.id, p.uid, p.share, d.title AS dir_title, e.title AS extra_title
            FROM payouts p
            JOIN directions d ON d.id = p.dir_id
            LEFT JOIN extras e ON e.id = p.extra_id
            WHERE p.paid_at IS NULL
            ORDER BY p.id DESC LIMIT 15
        """)
        if not data:
            return await m.reply("Нет невыплаченных начислений.")
        lines = []
        buttons = []
        for r in data:
            extra = f" + {r['extra_title']}" if r['extra_title'] else ""
            lines.append(f"#{r['id']} · ID {r['uid']} · {r['dir_title']}{extra} · {money(r['share'])}")
            buttons.append([cb(f"Отметить #{r['id']} выплаченной", f"paid:{r['id']}")])
        return await m.reply(
            "Невыплаченные начисления:\n" + "\n".join(lines),
            reply_markup=ik(*buttons),
        )

    if cmd != "/issue":
        return

    # Формат: /issue USER_ID DIRECTION_ID СУММА_В_КОПЕЙКАХ [EXTRA_ID]
    try:
        args = parts[1:]
        if len(args) not in (3, 4):
            raise ValueError
        uid = positive(args[0])
        direction = positive(args[1])
        gross = positive(args[2])
        extra_id = positive(args[3]) if len(args) == 4 else None
        if gross > 10**12:
            raise ValueError
    except ValueError:
        return await m.reply(
            "Формат: /issue USER_ID DIRECTION_ID СУММА_В_КОПЕЙКАХ [EXTRA_ID]\n"
            "Сумма в копейках. EXTRA_ID необязателен."
        )

    async with x.db.begin() as conn:
        # Получаем процент направления по уровню пользователя
        rate = await x.one(conn, """
            SELECT
                u.lvl,
                CASE WHEN u.lvl = 2 THEN d.pct_main ELSE d.pct_prob END AS base_pct,
                d.title AS dir_title
            FROM users u
            CROSS JOIN directions d
            WHERE u.id = :u AND d.id = :d AND u.active AND u.lvl IN (1, 2)
        """, u=uid, d=direction)

        extra = None
        extra_pct = 0
        if extra_id is not None:
            extra = await x.one(conn, "SELECT id, title, pct FROM extras WHERE id = :id", id=extra_id)
            if not extra:
                await m.reply(f"Доп. услуга с ID {extra_id} не найдена.")
                return
            extra_pct = extra["pct"]

        row = None
        if rate:
            base_pct = rate["base_pct"]
            # Сначала доля по направлению, затем вычитаем процент доп. услуги
            raw_share = gross * base_pct // 100
            deduction = raw_share * extra_pct // 100
            share = max(0, raw_share - deduction)

            row = await x.one(conn, """
                INSERT INTO payouts(
                    uid, dir_id, extra_id, gross, base_pct, extra_pct, share,
                    src_chat, src_msg, issued_by
                )
                VALUES (:u, :d, :e, :g, :bp, :ep, :s, :c, :m, :a)
                ON CONFLICT (src_chat, src_msg) DO NOTHING
                RETURNING id
            """, u=uid, d=direction, e=extra_id, g=gross,
                bp=base_pct, ep=extra_pct, s=share,
                c=chat, m=m.message_id, a=m.from_user.id)

            if row:
                n = row["id"]
                extra_text = f"\nДоп. услуга: {extra['title']} (−{extra_pct}%)" if extra else ""
                level_name = "основной" if rate["lvl"] == 2 else "испытательный"
                await x.enqueue(
                    conn, x.main.id, chat,
                    f"💸 Начисление #{n}\n"
                    f"ID: {uid}\n"
                    f"Уровень: {level_name}\n"
                    f"Направление: {rate['dir_title']} ({base_pct}%)\n"
                    f"База: {money(gross)}{extra_text}\n"
                    f"Итоговая доля: {money(share)}",
                    ik([cb("Отметить выплаченной", f"paid:{n}")]),
                )

    if not rate:
        await m.reply("Активный участник (уровень 1/2) или направление не найдены.")
    elif not row:
        await m.reply("Эта команда уже была учтена.")


async def chat_commands(m: Message, bot: Bot):
    """Команды в рабочих чатах: /top /topd /topm /me /tp /rules /карта"""
    if bot.id != x.main.id or not m.text:
        return
    cmd = m.text.split()[0].split("@")[0].lower()
    chat = m.chat.id

    # Разрешаем только в основных чатах уровней
    allowed = set()
    for rooms in x.rooms.values():
        allowed.update(rooms)
    if chat not in allowed and chat not in (x.pay_chat, *x.support.values()):
        return

    if cmd in ("/top", "/topd", "/topm"):
        interval = {"/top": "100 years", "/topd": "1 day", "/topm": "1 month"}[cmd]
        data = await x.rows(f"""
            SELECT u.tag, u.username, COALESCE(SUM(p.share), 0) AS total
            FROM users u
            LEFT JOIN payouts p ON p.uid = u.id
                AND p.created_at > now() - interval '{interval}'
            WHERE u.lvl IN (1, 2) AND u.active
            GROUP BY u.id, u.tag, u.username
            ORDER BY total DESC
            LIMIT 15
        """)
        title = {"/top": "Топ за всё время", "/topd": "Топ за день", "/topm": "Топ за месяц"}[cmd]
        lines = [title + ":"]
        for i, r in enumerate(data, 1):
            name = f"@{r['username']}" if r['username'] else r['tag']
            lines.append(f"{i}. {name} — {money(r['total'])}")
        if len(lines) == 1:
            lines.append("Пока пусто.")
        await m.reply("\n".join(lines))
        return

    if cmd == "/me":
        uid = m.from_user.id
        u = await x.rows("SELECT * FROM users WHERE id = :id", id=uid)
        if not u:
            return await m.reply("Вы не в системе.")
        u = u[0]
        stats = await x.rows("""
            SELECT
                COALESCE(SUM(CASE WHEN created_at > now() - interval '1 day' THEN share ELSE 0 END), 0) AS day,
                COALESCE(SUM(CASE WHEN created_at > now() - interval '1 month' THEN share ELSE 0 END), 0) AS month,
                COALESCE(SUM(share), 0) AS total
            FROM payouts WHERE uid = :u
        """, u=uid)
        s = stats[0] if stats else {"day": 0, "month": 0, "total": 0}
        level = ["Новый", "Испытательный", "Основной"][u["lvl"]]
        text = (
            f"👤 {u['username'] or '—'}\n"
            f"Тег: {u['tag']}\n"
            f"Уровень: {level}\n"
            f"Роль: {u['role']}\n\n"
            f"Статистика:\n"
            f"За день: {money(s['day'])}\n"
            f"За месяц: {money(s['month'])}\n"
            f"За всё время: {money(s['total'])}"
        )
        await m.reply(text)
        return

    if cmd == "/tp":
        await m.reply(
            "Обратиться в техподдержку:",
            reply_markup=ik(
                [cb("ТП Квесты", "tp:Квесты")],
                [cb("ТП Р2Р", "tp:Р2Р")],
            ),
        )
        return

    if cmd == "/rules":
        text = os.getenv("RULES_TEXT", "Правила не заданы.")
        await m.reply(text)
        return

    if cmd in ("/карта", "/card"):
        text = os.getenv("CARD_INFO", "Информация о прямых переводах не задана.")
        await m.reply(text)
        return


async def moderation(m: Message, bot: Bot):
    """Модерация: /warn /unwarn /ban /unban (ответ на сообщение)"""
    if bot.id != x.main.id or not m.reply_to_message or not m.from_user:
        return
    cmd = m.text.split()[0].split("@")[0].lower() if m.text else ""
    if cmd not in ("/warn", "/unwarn", "/ban", "/unban", "/mute", "/unmute"):
        return

    # Проверяем роль модератора или админа
    staff = await x.rows(
        "SELECT role FROM users WHERE id = :id", id=m.from_user.id
    )
    if not staff or staff[0]["role"] not in ("moderator", "admin"):
        return await m.reply("Недостаточно прав.")

    target = m.reply_to_message.from_user
    if not target or target.id == m.from_user.id:
        return await m.reply("Нельзя применять к себе.")

    reason = " ".join(m.text.split()[1:]) or "Без причины"
    chat = m.chat.id

    if cmd == "/warn":
        async with x.db.begin() as conn:
            await conn.execute(text("""
                INSERT INTO warns(uid, chat_id, issued_by, reason)
                VALUES (:u, :c, :a, :r)
            """), {"u": target.id, "c": chat, "a": m.from_user.id, "r": reason})
            count = await x.one(conn, """
                SELECT COUNT(*) AS cnt FROM warns
                WHERE uid = :u AND chat_id = :c
            """, u=target.id, c=chat)
        warns = count["cnt"] if count else 1
        await m.reply(f"Предупреждение {warns}/3 для {target.id}: {reason}")
        if warns >= 3:
            try:
                await bot.ban_chat_member(chat, target.id)
                await m.reply(f"Пользователь {target.id} забанен (3 предупреждения).")
            except Exception:
                await m.reply("Не удалось забанить (проверьте права бота).")
        return

    if cmd == "/unwarn":
        async with x.db.begin() as conn:
            await conn.execute(text("""
                DELETE FROM warns WHERE id = (
                    SELECT id FROM warns WHERE uid = :u AND chat_id = :c
                    ORDER BY id DESC LIMIT 1
                )
            """), {"u": target.id, "c": chat})
        await m.reply(f"Последнее предупреждение снято с {target.id}.")
        return

    if cmd == "/ban":
        try:
            await bot.ban_chat_member(chat, target.id)
            await m.reply(f"Пользователь {target.id} забанен.")
        except Exception:
            await m.reply("Не удалось забанить.")
        return

    if cmd == "/unban":
        try:
            await bot.unban_chat_member(chat, target.id)
            await m.reply(f"Пользователь {target.id} разбанен.")
        except Exception:
            await m.reply("Не удалось разбанить.")
        return

    if cmd == "/mute":
        try:
            from datetime import datetime, timedelta, timezone
            until = datetime.now(timezone.utc) + timedelta(hours=1)
            await bot.restrict_chat_member(
                chat, target.id,
                permissions={"can_send_messages": False},
                until_date=until,
            )
            await m.reply(f"Пользователь {target.id} замучен на 1 час.")
        except Exception:
            await m.reply("Не удалось замутить.")
        return

    if cmd == "/unmute":
        try:
            await bot.restrict_chat_member(
                chat, target.id,
                permissions={"can_send_messages": True},
            )
            await m.reply(f"Пользователь {target.id} размучен.")
        except Exception:
            await m.reply("Не удалось размутить.")
        return


async def change_tag(m: Message):
    """Смена фейк-тега: /tag новый_тег"""
    if not m.text or not m.from_user:
        return
    parts = m.text.split(maxsplit=1)
    if len(parts) != 2 or not parts[1].startswith("#"):
        return await m.reply("Формат: /tag #НовыйТег")
    new_tag = parts[1][:32]
    async with x.db.begin() as conn:
        await conn.execute(
            text("UPDATE users SET tag = :t WHERE id = :id"),
            {"t": new_tag, "id": m.from_user.id},
        )
    await m.reply(f"Тег изменён на {new_tag}")


async def safe_error(event: ErrorEvent):
    # Не выводим Update, содержимое сообщений или токены в лог.
    logging.error("Update %s: %s", event.update.update_id, type(event.exception).__name__)
    return True


def dispatcher(staff=False):
    storage = RedisStorage.from_url(
        x.redis_url,
        key_builder=DefaultKeyBuilder(with_bot_id=True),
        state_ttl=3600,
        data_ttl=3600,
    )
    dp = Dispatcher(storage=storage)
    dp.message.register(change_tag, F.chat.type == "private", F.text.startswith("/tag"))
    dp.message.register(private, F.chat.type == "private")
    dp.callback_query.register(check_sub, F.data == "check_sub", F.message.chat.type == "private")
    if staff:
        dp.message.register(staff_message, F.text.startswith("/"),
                            F.chat.id.in_({x.pay_chat, *x.support.values()}))
        dp.message.register(chat_commands, F.text.startswith("/"))
        dp.message.register(moderation, F.text.startswith("/") & F.reply_to_message)
        dp.callback_query.register(staff_callback, F.data.startswith("app:") | F.data.startswith("paid:"))
        dp.chat_join_request.register(join_request)
    dp.errors.register(safe_error)
    return dp


def launch_mirror(token, uid):
    b = Bot(token)
    dp = dispatcher()
    owners[b.id] = uid
    x.live[b.id] = b
    task = asyncio.create_task(dp.start_polling(
        b, handle_signals=False, close_bot_session=False, handle_as_tasks=False,
    ))
    children[b.id] = (dp, task)

    def finished(t):
        if not t.cancelled() and t.exception():
            logging.error("Зеркало ID %s остановлено: %s", b.id, type(t.exception()).__name__)
    task.add_done_callback(finished)


async def stop_mirror(mid):
    item = children.pop(mid, None)
    if not item:
        return
    dp, task = item
    if not task.done():
        try:
            await dp.stop_polling()
        except RuntimeError:
            task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    owners.pop(mid, None)
    b = x.live.pop(mid)
    await b.session.close()


async def run():
    worker = None
    try:
        for b in (x.main, x.app):
            me = await b.get_me()
            x.names[b.id] = me.username
            if (await b.get_webhook_info()).url:
                raise RuntimeError(f"У @{me.username} включён webhook; нужен polling")

        saved = await x.rows("""
            SELECT id, mirror_id, mirror_token FROM users
            WHERE active AND lvl=2 AND mirror_token IS NOT NULL
        """)
        for u in saved:
            try:
                token = x.cipher.decrypt(bytes(u["mirror_token"])).decode()
                if u["mirror_id"] not in x.live:
                    launch_mirror(token, u["id"])
            except Exception as exc:
                logging.error("Не восстановлено зеркало ID %s: %s",
                              u["mirror_id"], type(exc).__name__)

        worker = asyncio.create_task(x.delivery_loop())
        dp = dispatcher(staff=True)
        await dp.start_polling(x.main, x.app, close_bot_session=False, handle_as_tasks=False)
    finally:
        if worker:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
        for mid in list(children):
            await stop_mirror(mid)
        for b in (x.main, x.app):
            await b.session.close()
        await x.cache.aclose()
        await x.db.dispose()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    asyncio.run(run())
