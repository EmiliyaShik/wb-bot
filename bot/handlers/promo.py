"""Промокод: владелец заводит его командой, клиент гасит той же командой.

Команда одна, а поведений два, и различает их аргумент. Без аргумента и от
владельца это «заведи новый код», с аргументом от кого угодно это «погаси
вот этот». Две отдельные команды пришлось бы помнить обеим сторонам, а так
владелец диктует человеку ровно ту строку, которую сам видел на экране.

В `/help` и в меню команда не попадает намеренно: код выдаётся лично, и
витрина с надписью «введите промокод» превратила бы подарок в ожидание
скидки у всех остальных. Это не секретность: кто наберёт команду руками,
получит вежливую подсказку, а не молчание. Молчат в этом боте только
админские команды, и причина там другая.

Своей проверки доступа здесь нет и быть не может: включает доступ
`core.promo.redeem`, а он зовёт ту же `core.access.grant_access`, что и
оплата. Хендлер только разбирает аргумент и подбирает слова.
"""

from __future__ import annotations

import functools
import logging
from pathlib import Path

from telegram.constants import ParseMode
from telegram.ext import CommandHandler

from bot.texts import Safe, fill
from bot.handlers.tariffs import client_id_of, local_date
from core import config, promo

logger = logging.getLogger(__name__)

LIST_WORDS = {"list", "список", "коды"}

PODSKAZKA = (
    "Промокод вводится вместе с командой, одной строкой:\n"
    "<code>/promo ВАШКОД</code>\n\n"
    "Если кода у вас нет, это нормально: доступ оформляется в "
    "<code>/tariffs</code>."
)

SOZDAN = (
    "Новый промокод:\n\n"
    "<code>{code}</code>\n\n"
    "Что даёт: {title}, {months}.\n"
    "Срабатывает один раз, у одного кабинета.\n\n"
    "Клиенту нужно отправить боту:\n"
    "<code>/promo {code}</code>"
)

NE_SOZDAN = "Промокод не создан: {reason}"

POGASHEN = (
    "Готово, промокод принят.\n\n"
    "Открыт доступ: {title}.\n"
    "Срок: {months}, до {until} включительно.\n\n"
    "Отчёты уже можно запрашивать, начните с <code>/help</code>."
)

NEIZVESTEN = (
    "Такого промокода нет. Проверьте, не потерялся ли знак при наборе, "
    "и попробуйте ещё раз: <code>/promo ВАШКОД</code>."
)

UZHE = (
    "Этот промокод уже погашен. Каждый код срабатывает один раз, "
    "и повторно им воспользоваться нельзя."
)

PROPAL = (
    "Промокод настоящий, но то, что он открывал, сейчас не продаётся. "
    "Напишите владельцу, вам выдадут новый: ваш код не потрачен."
)

SPISOK_PUSTO = "Промокодов пока нет."
SPISOK_HEAD = "Последние промокоды:"
SPISOK_SVOBODEN = "{code} - {title}, {months}, свободен"
SPISOK_ZANYAT = "{code} - {title}, {months}, погашен {at}, клиент #{client}"


# Причина отказа приходит из core.promo, а слова подбираются здесь: модуль
# решает, что случилось, хендлер решает, как это сказать человеку.
PRICHINY = {
    promo.UNKNOWN: NEIZVESTEN,
    promo.USED: UZHE,
    promo.GONE: PROPAL,
}


def _owner(update) -> int | None:
    user = getattr(update, "effective_user", None)
    telegram_id = getattr(user, "id", None)
    return int(telegram_id) if config.is_admin(telegram_id) else None


async def _reply(update, text, **fields) -> None:
    message = getattr(update, "effective_message", None)
    if message is None:
        return
    body = text if isinstance(text, Safe) else fill(text, **fields)
    await message.reply_text(body, parse_mode=ParseMode.HTML)


def title_of(module: str) -> str:
    """Человеческое имя модуля. Нет такого в конфиге - показываем имя ключа."""
    info = config.modules().get(module)
    return (getattr(info, "title", "") or module) if info else module


def months_words(months: int) -> str:
    value = int(months)
    tail = value % 100
    if 11 <= tail <= 14:
        return f"{value} месяцев"
    last = value % 10
    if last == 1:
        return f"{value} месяц"
    if last in (2, 3, 4):
        return f"{value} месяца"
    return f"{value} месяцев"


def listing_text(codes) -> Safe:
    if not codes:
        return Safe(SPISOK_PUSTO)
    rows = [SPISOK_HEAD, ""]
    for item in codes:
        if item.used:
            rows.append(
                fill(
                    SPISOK_ZANYAT,
                    code=item.code,
                    title=title_of(item.module),
                    months=months_words(item.months),
                    at=str(item.used_at or "")[:10],
                    client=item.used_by,
                )
            )
        else:
            rows.append(
                fill(
                    SPISOK_SVOBODEN,
                    code=item.code,
                    title=title_of(item.module),
                    months=months_words(item.months),
                )
            )
    return Safe("\n".join(rows))


async def promo_command(update, context, *, path: str | Path | None = None) -> None:
    args = [str(a) for a in (getattr(context, "args", None) or [])]
    owner = _owner(update)

    # Владелец без аргумента заводит код, с ключевым словом смотрит список.
    if owner is not None and not args:
        try:
            made = promo.create(path=path)
        except (KeyError, ValueError) as error:
            await _reply(update, NE_SOZDAN, reason=str(error))
            return
        await _reply(
            update,
            SOZDAN,
            code=made.code,
            title=title_of(made.module),
            months=months_words(made.months),
        )
        return

    if owner is not None and len(args) == 1 and args[0].lower() in LIST_WORDS:
        await _reply(update, listing_text(promo.listing(path=path)))
        return

    if not args:
        await _reply(update, PODSKAZKA)
        return

    client_id = client_id_of(update, path)
    if client_id is None:
        # Обновление без человека: канал, анонимный отправитель. Кому
        # выдавать доступ, неизвестно, и выдумывать получателя нельзя.
        return

    try:
        done = promo.redeem(args[0], client_id, path=path)
    except promo.PromoError as error:
        await _reply(update, PRICHINY.get(error.reason, UZHE))
        return

    await _reply(
        update,
        POGASHEN,
        title=title_of(done.module),
        months=months_words(done.months),
        until=local_date(done.until),
    )


def register(app, *, path: str | Path | None = None) -> None:
    """Сам себя регистрирует: bot/app.py никто не трогает."""
    app.add_handler(CommandHandler("promo", functools.partial(promo_command, path=path)))
