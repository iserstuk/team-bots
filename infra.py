import asyncio
import logging
import os
from datetime import datetime, timedelta, timezone

from aiogram import Bot
from aiogram.exceptions import (
    TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter,
    TelegramUnauthorizedError,
)
from aiogram.types import InlineKeyboardMarkup
from cryptography.fernet import Fernet
from redis.asyncio import Redis
from sqlalchemy import URL, text
from sqlalchemy.ext.asyncio import create_async_engine


def required(name):
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"Заполните {name} в .env")
    return value


def ids(name):
    return [int(v.strip()) for v in os.getenv(name, "").split(",") if v.strip()]


main = Bot(required("MAIN_BOT_TOKEN"))
app = Bot(required("APP_BOT_TOKEN"))
if main.id == app.id:
    raise RuntimeError("MAIN_BOT_TOKEN и APP_BOT_TOKEN должны быть от разных ботов")

cipher = Fernet(required("FERNET_KEY").encode())
admins = set(ids("ADMIN_IDS"))
if not admins:
    raise RuntimeError("ADMIN_IDS не должен быть пустым")

app_chat = int(required("APP_CHAT_ID"))
pay_chat = int(required("PAYMENTS_CHAT_ID"))
support = {
    "Р2Р": int(required("TP_R2P_CHAT_ID")),
    "Квесты": int(required("TP_QUESTS_CHAT_ID")),
}
rooms = {
    1: list(dict.fromkeys([int(required("PROBATION_CHAT_ID")), *ids("PROBATION_CHANNELS")])),
    2: list(dict.fromkeys([int(required("MAIN_CHAT_ID")), *ids("MAIN_CHANNELS")])),
}

redis_url = os.getenv("REDIS_URL", "redis://redis:6379/0")
cache = Redis.from_url(redis_url, decode_responses=True)
db = create_async_engine(
    URL.create(
        "postgresql+asyncpg",
        username="team",
        password=required("POSTGRES_PASSWORD"),
        host="db",
        database="team",
    ),
    pool_pre_ping=True,
    hide_parameters=True,
)

# Токены не являются ключами реестра и не попадают в исходящие сообщения.
live = {main.id: main, app.id: app}
names = {}


async def one(conn, sql, **params):
    result = await conn.execute(text(sql), params)
    return result.mappings().first()


async def rows(sql, **params):
    async with db.begin() as conn:
        result = await conn.execute(text(sql), params)
        return result.mappings().all()


async def enqueue(conn, sender, dst, body, keyboard=None, invite_for=None):
    await conn.execute(text("""
        INSERT INTO outbox(sender, dst, body, keyboard, invite_for)
        VALUES (:s, :d, :b, :k, :i)
    """), {
        "s": sender, "d": dst, "b": body,
        "k": keyboard.model_dump_json(exclude_none=True) if keyboard else None,
        "i": invite_for,
    })


async def invite(uid, room):
    key = f"team:invite:{room}:{uid}"
    cached = await cache.get(key)
    if cached:
        return cached

    link = await main.create_chat_invite_link(
        chat_id=room,
        name=f"team:{uid}",
        creates_join_request=True,
        expire_date=datetime.now(timezone.utc) + timedelta(minutes=30),
    )
    await cache.set(key, link.invite_link, ex=29 * 60)
    return link.invite_link


async def deliver_one():
    async with db.begin() as conn:
        job = await one(conn, """
            SELECT * FROM outbox
            WHERE NOT failed AND next_try <= now()
            ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED
        """)
        if not job:
            return False

        try:
            sender = live[job["sender"]]
            body = job["body"]
            if job["invite_for"]:
                try:
                    url = await invite(job["dst"], job["invite_for"])
                    body += f"\n\nПерсональная ссылка на вступление:\n{url}"
                except (TelegramForbiddenError, TelegramBadRequest):
                    # Решение о приёме всё равно дойдёт до пользователя.
                    body += "\n\nСсылку можно запросить через /start в главном боте."
                    logging.warning("Проверьте права главного бота на приглашения")

            kb = (
                InlineKeyboardMarkup.model_validate_json(job["keyboard"])
                if job["keyboard"] else None
            )
            await sender.send_message(job["dst"], body, reply_markup=kb)

        except Exception as exc:
            permanent = isinstance(exc, (
                KeyError, TelegramForbiddenError, TelegramUnauthorizedError,
                TelegramBadRequest,
            ))
            delay = (
                exc.retry_after + 1 if isinstance(exc, TelegramRetryAfter)
                else min(300, 2 ** min(job["tries"] + 1, 8))
            )
            failed = permanent or job["tries"] >= 9
            await conn.execute(text("""
                UPDATE outbox SET tries = tries + 1, failed = :f, error_type = :e,
                    next_try = now() + cast(:n AS integer) * interval '1 second'
                WHERE id = :id
            """), {
                "id": job["id"], "f": failed, "e": type(exc).__name__, "n": delay,
            })
            if failed:
                logging.warning("Не доставлено outbox #%s: %s",
                                job["id"], type(exc).__name__)
        else:
            await conn.execute(text("DELETE FROM outbox WHERE id=:id"), {"id": job["id"]})
        return True


async def delivery_loop():
    while True:
        try:
            busy = await deliver_one()
        except Exception as exc:
            logging.error("Ошибка очереди: %s", type(exc).__name__)
            await asyncio.sleep(2)
        else:
            await asyncio.sleep(0 if busy else 0.7)
