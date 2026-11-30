"""Команда владельца `/backup`: снимок базы приходит в телеграм файлом.

Своя резервная копия у владельца должна быть хотя бы потому, что чужая не
работает: кнопка бэкапа хостинга падает на размере базы, а файловый менеджер
не отдаёт такой файл вовсе. Пока копии нет, потеря тома с данными означает
потерю токенов кабинетов, согласий с датами и всех выставленных счетов.

Команда админская, то есть у чужого она не отвечает ничем: ни отказом, ни
ошибкой. Правило общее для всей админки, причины описаны в `bot/handlers/admin.py`.

Работа идёт в отдельном потоке. Сжатие сотни мегабайт занимает секунды, а
бот обрабатывает по одному обновлению за раз: сделать это в общем потоке
значило бы на это время перестать отвечать всем остальным.
"""

from __future__ import annotations

import asyncio
import functools
import logging
from pathlib import Path

from telegram.constants import ParseMode
from telegram.ext import CommandHandler

from bot.texts import Safe, fill
from core import audit, backup, config

logger = logging.getLogger(__name__)

WAIT = (
    "Делаю снимок базы. Это занимает до минуты: копия снимается на живой "
    "базе и сжимается. Дождитесь файла, повторять команду не нужно."
)

CAPTION = (
    "Снимок базы от {stamp}. Внутри обычный файл SQLite.\n\n"
    "Сохраните его у себя и удалите это сообщение: в базе лежат Telegram ID "
    "клиентов и реквизиты из счетов. Токены кабинетов зашифрованы, ключ "
    "шифрования в базу не попадает."
)

CAPTION_PART = "Снимок базы от {stamp}, часть {number} из {total}."

DONE_ONE = (
    "Готово. База весит {source}, архив {archive}.\n\n"
    "Чтобы развернуть: распакуйте архив любым архиватором, внутри файл "
    "<code>.db</code>."
)

DONE_PARTS = (
    "Готово. База весит {source}, архив {archive} и уехал {total} частями: "
    "в одно сообщение Telegram столько не берёт.\n\n"
    "Чтобы собрать обратно, сложите части по порядку в один файл. В "
    "PowerShell это одна строка в папке с частями:\n"
    "<code>cmd /c copy /b *.part01+*.part02 snapshot.db.gz</code>\n\n"
    "Потом распакуйте получившийся архив обычным архиватором."
)

NO_SPACE = (
    "Снимок не делаю: на диске мало места. Нужно {need}, свободно {free}.\n\n"
    "Это не поломка базы, бот работает как работал. Освободите место на "
    "хостинге и повторите команду."
)

FAILED = (
    "Снимок не получился: {reason}\n\n"
    "База при этом не пострадала: снимок делается в отдельный файл и "
    "оригинала не касается. Подробности в журнале, команда <code>/trace</code>."
)


def _owner(update) -> int | None:
    """Telegram ID владельца или None. Для всех остальных команды не существует."""
    user = getattr(update, "effective_user", None)
    telegram_id = getattr(user, "id", None)
    return int(telegram_id) if config.is_admin(telegram_id) else None


async def _reply(update, text: str, **fields) -> None:
    message = getattr(update, "effective_message", None)
    if message is None:
        return
    body = text if isinstance(text, Safe) else fill(text, **fields)
    await message.reply_text(body, parse_mode=ParseMode.HTML)


def _reason(error: BaseException) -> str:
    """Текст сбоя для владельца, пропущенный через ту же чистку, что и журнал.

    Чистка одна на весь проект, и показ владельцу от неё не освобождён:
    адрес запроса к Telegram содержит токен бота целиком и приезжает как раз
    текстом исключения. Сообщение уходит в личку владельцу, то есть тому, у
    кого токен и так есть, но правило «секрет не печатается нигде» дешевле
    соблюдать везде, чем помнить исключения из него.
    """
    return audit.redact(str(error))


async def backup_command(update, context, *, path: str | Path | None = None) -> None:
    owner = _owner(update)
    if owner is None:
        return

    await _reply(update, WAIT)

    try:
        snapshot = await asyncio.to_thread(backup.make, path)
    except backup.NotEnoughSpace as error:
        await _reply(
            update,
            NO_SPACE,
            need=backup.human(error.need),
            free=backup.human(error.free),
        )
        audit.log("backup", None, "снимок не сделан: мало места", level="warning", path=path)
        return
    except Exception as error:  # noqa: BLE001 - причину показываем владельцу
        logger.exception("снимок базы не получился")
        await _reply(update, FAILED, reason=_reason(error))
        audit.log("backup", None, f"снимок не сделан: {error}", level="error", path=path)
        return

    stamp = snapshot.files[0].name
    try:
        bot = getattr(context, "bot", None) or update.effective_message.get_bot()
        for number, file in enumerate(snapshot.files, start=1):
            caption = (
                fill(CAPTION, stamp=stamp)
                if not snapshot.split
                else fill(
                    CAPTION_PART, stamp=stamp, number=number, total=snapshot.parts
                )
            )
            with open(file, "rb") as body:
                await bot.send_document(
                    chat_id=owner,
                    document=body,
                    filename=file.name,
                    caption=caption,
                    parse_mode=ParseMode.HTML,
                )
    except Exception as error:  # noqa: BLE001
        logger.exception("снимок базы не ушёл владельцу")
        await _reply(update, FAILED, reason=_reason(error))
        audit.log("backup", None, f"снимок не отправлен: {error}", level="error", path=path)
        return
    finally:
        # Архив живёт ровно столько, сколько идёт отправка: он лежит на том же
        # томе, что и база, и забытый снимок однажды доел бы место.
        backup.clear(snapshot)

    done = DONE_ONE if not snapshot.split else DONE_PARTS
    await _reply(
        update,
        done,
        source=backup.human(snapshot.source_bytes),
        archive=backup.human(snapshot.archive_bytes),
        total=snapshot.parts,
    )
    audit.log(
        "backup",
        None,
        f"снимок отправлен владельцу: база {snapshot.source_bytes} байт, "
        f"архив {snapshot.archive_bytes} байт, частей {snapshot.parts}",
        path=path,
    )


RESTORE_NO_FILE = (
    "Архива не вижу. Чтобы развернуть снимок, загрузите его через файловый "
    "менеджер хостинга в папку <code>/app/data</code> под именем "
    "<code>{name}</code> и повторите команду.\n\n"
    "Имя важное: у снимков бота имена с датой, и такие файлы он считает "
    "мусором и убирает при запуске. Ваш архив под этим именем он не тронет."
)

RESTORE_WAIT = (
    "Распаковываю и проверяю архив. Базу пока не трогаю: сначала убеждаюсь, "
    "что присланное вообще читается."
)

RESTORE_DONE = (
    "Архив развернулся и проверку прошёл.\n\n"
    "Внутри: кабинетов {clients}, строк отчёта о реализации {rows}, "
    "размер {size}.\n\n"
    "<b>База ещё не заменена.</b> Замена произойдёт при следующем запуске "
    "бота: подменять файл под работающим ботом нельзя, это испортило бы "
    "данные. Перезапустите бота в панели хостинга.\n\n"
    "Прежняя база не удаляется, а отходит в сторону: если что-то пойдёт не "
    "так, её можно вернуть."
)

RESTORE_BAD = (
    "Разворачивать не буду: {reason}\n\n"
    "Нынешняя база цела и работает: до проверки я её не трогаю вовсе."
)


async def restore_command(update, context, *, path: str | Path | None = None) -> None:
    owner = _owner(update)
    if owner is None:
        return

    archive = backup.incoming(path)
    if archive is None:
        await _reply(update, RESTORE_NO_FILE, name=backup.INCOMING_NAME)
        return

    await _reply(update, RESTORE_WAIT)

    try:
        found = await asyncio.to_thread(backup.stage, archive, path)
    except backup.NotEnoughSpace as error:
        await _reply(
            update,
            NO_SPACE,
            need=backup.human(error.need),
            free=backup.human(error.free),
        )
        audit.log("backup", None, "снимок не развёрнут: мало места", level="warning", path=path)
        return
    except backup.RestoreProblem as error:
        await _reply(update, RESTORE_BAD, reason=_reason(error))
        audit.log("backup", None, f"снимок не развёрнут: {error}", level="warning", path=path)
        return
    except Exception as error:  # noqa: BLE001
        logger.exception("снимок не развернулся")
        await _reply(update, FAILED, reason=_reason(error))
        audit.log("backup", None, f"снимок не развёрнут: {error}", level="error", path=path)
        return

    # Архив помечается использованным: иначе повтор команды развернул бы его
    # второй раз поверх уже подготовленного файла.
    try:
        archive.replace(archive.with_name(archive.name + ".applied"))
    except OSError as error:
        logger.warning("архив не переименовался: %s", error)

    await _reply(
        update,
        RESTORE_DONE,
        clients=found.clients,
        rows=found.fin_rows,
        size=backup.human(found.size),
    )
    audit.log(
        "backup",
        None,
        f"снимок развёрнут и ждёт перезапуска: кабинетов {found.clients}, "
        f"строк отчёта {found.fin_rows}",
        path=path,
    )


def register(app, *, path: str | Path | None = None) -> None:
    """Сам себя регистрирует: bot/app.py никто не трогает."""
    # Обломки прошлых снимков подбираются при запуске: если бота погасили
    # посреди отправки, архив остался лежать и место не вернулось.
    try:
        backup.sweep(path)
    except OSError as error:
        logger.warning("обломки снимков не убрались: %s", error)
    app.add_handler(CommandHandler("backup", functools.partial(backup_command, path=path)))
    app.add_handler(CommandHandler("restore", functools.partial(restore_command, path=path)))
