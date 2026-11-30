"""Снимок базы: сжатая копия, которую владелец может унести.

Зачем это вообще понадобилось. Резервной копии у владельца нет: кнопка
бэкапа хостинга падает на размере (`HTTP 413`), а файловый менеджер не
отдаёт файл в сто с лишним мегабайт, нода не дожидается конца выгрузки.
При этом в базе лежат чужие токены кабинетов, согласия с датами и
выставленные счета. Потеря тома с данными означала бы, что восстанавливать
нечего и неоткуда. Эта пара функций закрывает дыру средствами самого бота:
копия уходит владельцу в телеграм, мимо панели хостинга.

Снимок делается на живой базе. `VACUUM INTO` отдаёт согласованную копию без
остановки бота, и это не то же самое, что скопировать файл: в режиме WAL
часть свежих страниц лежит не в самом файле, и побайтовая копия вышла бы
битой или отставшей на несколько операций. Заодно `VACUUM` выбрасывает
свободные страницы, то есть копия ещё и меньше оригинала.

Что в копии лежит и чего в ней нет. Токены кабинетов зашифрованы, а ключ
шифрования живёт в переменной окружения, не в базе. То есть сам по себе
файл снимка токенов не выдаёт. Telegram ID клиентов и реквизиты из счетов
в нём есть, и это обычные персональные данные: файл уходит владельцу, то
есть оператору этих данных, и больше никому.
"""

from __future__ import annotations

import gzip
import logging
import shutil
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from core import config, db

logger = logging.getLogger(__name__)

# Предел документа у Telegram для ботов это 50 МБ. Берём с запасом: к телу
# файла добавляется имя, подпись и служебная обвязка, и упереться в предел
# на последнем килобайте значило бы потерять всю выгрузку целиком.
PART_LIMIT = 45 * 1024 * 1024

# Временная копия до сжатия. Имя с подчёркиванием, чтобы в файловом
# менеджере хостинга было видно: это не база, это обломок работы.
WORK_NAME = "_snapshot.db"

# Сколько места нужно сверх размера базы, чтобы снимок вообще начинать.
# Копия после VACUUM почти никогда не больше оригинала, но рассчитывать на
# это нельзя, а кончившееся место посреди VACUUM это испорченная временная
# копия и занятый диск. Полтора размера базы: копия плюс архив плюс запас.
SPACE_FACTOR = 1.5


class NotEnoughSpace(Exception):
    """Места под снимок не хватает. Считается до начала работы, а не после."""

    def __init__(self, need: int, free: int) -> None:
        self.need = need
        self.free = free
        super().__init__(f"нужно {need} байт, свободно {free}")


@dataclass(frozen=True)
class Snapshot:
    """Готовый снимок: файлы к отправке и числа для разговора с человеком."""

    files: tuple[Path, ...]
    source_bytes: int
    archive_bytes: int

    @property
    def parts(self) -> int:
        return len(self.files)

    @property
    def split(self) -> bool:
        """Архив не влез в один документ и поехал частями."""
        return self.parts > 1


def archive_name(moment: datetime | None = None) -> str:
    """Имя архива с датой и временем: снимков бывает несколько за день."""
    stamp = (moment or datetime.now()).strftime("%Y-%m-%d-%H%M")
    return f"wbrentgen-{stamp}.db.gz"


def part_name(archive: str, number: int) -> str:
    """Имя части. Номер с ведущим нулём, чтобы части сортировались именами."""
    return f"{archive}.part{number:02d}"


def _data_dir(path: str | Path | None) -> Path:
    """Папка, рядом с которой работаем: та же, где лежит база."""
    return (Path(path) if path is not None else config.db_path()).parent


def make(
    path: str | Path | None = None,
    *,
    limit: int = PART_LIMIT,
    moment: datetime | None = None,
) -> Snapshot:
    """Делает сжатый снимок базы. Возвращает файлы, готовые к отправке.

    Остатки за собой убирает сама: временная копия удаляется в любом случае,
    в том числе при сбое сжатия. На диске остаётся только архив.
    """
    source = Path(path) if path is not None else config.db_path()
    folder = source.parent
    folder.mkdir(parents=True, exist_ok=True)

    size = source.stat().st_size
    free = shutil.disk_usage(folder).free
    need = int(size * SPACE_FACTOR)
    if free < need:
        raise NotEnoughSpace(need, free)

    work = folder / WORK_NAME
    work.unlink(missing_ok=True)

    archive = folder / archive_name(moment)
    archive.unlink(missing_ok=True)

    try:
        # VACUUM не может идти внутри транзакции, а соединение проекта живёт
        # в автоматическом режиме, так что отдельной заботы тут не нужно.
        db.connect(path).execute("VACUUM INTO ?", (str(work),))
        with open(work, "rb") as raw, gzip.open(archive, "wb", compresslevel=6) as packed:
            shutil.copyfileobj(raw, packed, length=1024 * 1024)
    finally:
        work.unlink(missing_ok=True)

    packed_size = archive.stat().st_size
    if packed_size <= limit:
        return Snapshot(files=(archive,), source_bytes=size, archive_bytes=packed_size)

    parts = _split(archive, limit)
    archive.unlink(missing_ok=True)
    return Snapshot(files=tuple(parts), source_bytes=size, archive_bytes=packed_size)


def _split(archive: Path, limit: int) -> list[Path]:
    """Режет архив на части по `limit` байт. Склеивается обычной склейкой.

    Части это просто куски одного файла, а не самостоятельные архивы: собрать
    их обратно можно чем угодно, что умеет дописывать файл в конец, и для
    этого не нужен ни наш код, ни особая программа.
    """
    parts: list[Path] = []
    with open(archive, "rb") as source:
        while True:
            chunk = source.read(limit)
            if not chunk:
                break
            part = archive.parent / part_name(archive.name, len(parts) + 1)
            part.write_bytes(chunk)
            parts.append(part)
    return parts


def clear(snapshot: Snapshot) -> None:
    """Убирает файлы снимка с диска. Зовётся после отправки, в любом исходе.

    Снимок занимает место на том же томе, где живёт база, и забытый архив
    однажды доел бы его. Поэтому файл существует ровно столько, сколько идёт
    отправка.
    """
    for file in snapshot.files:
        try:
            file.unlink(missing_ok=True)
        except OSError as error:
            logger.warning("снимок %s не удалился: %s", file.name, error)


def sweep(path: str | Path | None = None) -> int:
    """Подбирает обломки прошлых снимков. Возвращает число удалённых файлов.

    Нужна на случай, когда бота погасили посреди отправки: `clear` тогда не
    отработала, и архив остался лежать. Снимки живут считанные минуты, так
    что всё, что найдено при запуске, уже мусор.
    """
    folder = _data_dir(path)
    if not folder.exists():
        return 0
    removed = 0
    for file in list(folder.glob("wbrentgen-*.db.gz*")) + list(folder.glob(WORK_NAME)):
        try:
            file.unlink()
            removed += 1
        except OSError as error:
            logger.warning("обломок %s не удалился: %s", file.name, error)
    return removed


def human(size: int) -> str:
    """Размер словами для человека: мегабайты с одним знаком."""
    mb = size / (1024 * 1024)
    if mb < 1:
        return f"{size / 1024:.0f} КБ"
    return f"{mb:.1f} МБ".replace(".", ",")
