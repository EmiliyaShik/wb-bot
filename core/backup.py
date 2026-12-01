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
import sqlite3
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


# --- обратная сторона: подстановка присланного снимка ---------------------
#
# Загрузить в панель хостинга сам файл базы нельзя: их обработчик читает
# загружаемое целиком в память и на ста мегабайтах падает с «Allowed memory
# size exhausted». Архив в несколько мегабайт проходит свободно, поэтому
# распаковкой занимается бот.
#
# Имя входящего файла фиксированное и отличается от имени снимка нарочно.
# Снимки называются `wbrentgen-<дата>.db.gz`, и `sweep` их подбирает как
# мусор; попади архив владельца под тот же шаблон, бот стёр бы его при
# ближайшем запуске, прямо перед тем, как его собрались развернуть.
INCOMING_NAME = "restore.db.gz"

# Распакованная база ждёт здесь до перезапуска. Подменять файл на ходу
# нельзя: соединение с базой в этом процессе живёт долго, и подмена под
# открытым соединением это испорченные данные, а не обновлённые.
STAGED_NAME = "restore.staged.db"

# Прежняя база не удаляется, а отходит в сторону под этим именем: пока не
# убедились, что переехало хорошо, откат должен оставаться возможным.
REPLACED_FMT = "replaced-{stamp}.db"

# Без этих таблиц это не наша база, а чей-то чужой файл.
REQUIRED_TABLES = frozenset({"clients", "wb_tokens", "module_access", "fin_rows"})


class RestoreProblem(Exception):
    """Присланный файл развернуть нельзя. Причина написана словами."""


@dataclass(frozen=True)
class Incoming:
    """Что нашлось внутри присланного архива. Показывается владельцу до замены."""

    size: int
    clients: int
    fin_rows: int


def _looks_like_gzip(archive: Path) -> bool:
    """Беглая проверка по первым двум байтам, до всякого доверия к файлу."""
    try:
        with open(archive, "rb") as handle:
            return handle.read(2) == b"\x1f\x8b"
    except OSError:
        return False


def unpacked_size(archive: Path) -> int:
    """Размер распакованного по хвосту gzip, не распаковывая сам файл.

    Нужен, чтобы отказаться заранее, если места под базу не хватит. В хвосте
    gzip лежит размер по модулю четырёх гигабайт; для базы бота этого с
    запасом достаточно, а гадать по степени сжатия нельзя: у JSON она
    двадцатикратная, и ошибка вышла бы в разы.
    """
    with open(archive, "rb") as file:
        file.seek(-4, 2)
        return int.from_bytes(file.read(4), "little")


def incoming(path: str | Path | None = None) -> Path | None:
    """Присланный архив, если владелец его загрузил."""
    archive = _data_dir(path) / INCOMING_NAME
    return archive if archive.exists() else None


def stage(archive: Path, path: str | Path | None = None) -> Incoming:
    """Распаковывает и проверяет архив, оставляя базу ждать перезапуска.

    Ничего не заменяет. Это главное свойство: команда владельца только
    готовит файл, а подмена происходит при старте, когда базу ещё никто не
    открыл. Значит, испорченный архив не может стать боевой базой: он не
    пройдёт проверку и будет удалён.
    """
    folder = _data_dir(path)
    folder.mkdir(parents=True, exist_ok=True)

    # Сначала убеждаемся, что это вообще gzip, и только потом верим его хвосту.
    # В хвосте лежит размер распакованного, и у постороннего файла там
    # случайное число: по нему бот решил бы, что не хватает места, и сказал бы
    # человеку неправду вместо честного «это не архив».
    if not _looks_like_gzip(archive):
        raise RestoreProblem("это не архив gzip")

    need = int(unpacked_size(archive) * 1.1)
    free = shutil.disk_usage(folder).free
    if free < need:
        raise NotEnoughSpace(need, free)

    # Распаковка идёт в отдельное имя, и только проверенный файл получает имя
    # подготовленного. Иначе оборванная на середине распаковка (перезапуск,
    # кончившееся место) оставила бы обрезок под именем, которое запуск
    # считает проверенным, и подставила бы полбазы. Переименование
    # атомарное, промежуточного состояния у него нет.
    part = folder / (STAGED_NAME + ".part")
    staged = folder / STAGED_NAME
    part.unlink(missing_ok=True)
    staged.unlink(missing_ok=True)

    try:
        with gzip.open(archive, "rb") as packed, open(part, "wb") as out:
            shutil.copyfileobj(packed, out, 1024 * 1024)
    except (OSError, EOFError, gzip.BadGzipFile) as error:
        part.unlink(missing_ok=True)
        raise RestoreProblem(f"архив не распаковался: {error}") from error

    try:
        found = _inspect(part)
    except Exception:
        part.unlink(missing_ok=True)
        raise

    part.replace(staged)
    return found


def _inspect(file: Path) -> Incoming:
    """Проверяет, что распакованное это целая база бота, а не что попало.

    Соединение здесь своё, а не через `core.db`: это ещё не наша база, её
    нельзя заводить в общий кеш соединений и уж точно нельзя мигрировать.
    """
    conn = sqlite3.connect(str(file))
    try:
        if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise RestoreProblem(
                "файл повреждён: проверка целостности SQLite не прошла"
            )
        names = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = ?", ("table",)
            )
        }
        missing = REQUIRED_TABLES - names
        if missing:
            raise RestoreProblem(
                "это не база бота, в ней нет таблиц: " + ", ".join(sorted(missing))
            )
        clients = conn.execute("SELECT count(*) FROM clients").fetchone()[0]
        rows = conn.execute("SELECT count(*) FROM fin_rows").fetchone()[0]
    except sqlite3.DatabaseError as error:
        raise RestoreProblem(f"файл не читается как база: {error}") from error
    finally:
        conn.close()
    return Incoming(size=file.stat().st_size, clients=int(clients), fin_rows=int(rows))


def _looks_like_sqlite(file: Path) -> bool:
    """Беглая проверка перед самой заменой: это вообще файл базы?

    Полная проверка целостности уже прошла при подготовке, и гонять её на
    ста мегабайтах при каждом запуске незачем. А вот заглянуть в заголовок
    дёшево, и это последнее препятствие между мусором и боевой базой.
    """
    try:
        with open(file, "rb") as handle:
            return handle.read(16) == b"SQLite format 3\x00"
    except OSError:
        return False


def pending(path: str | Path | None = None) -> Path | None:
    """Распакованная база, ждущая перезапуска."""
    staged = _data_dir(path) / STAGED_NAME
    return staged if staged.exists() else None


def apply_pending(path: str | Path | None = None) -> str | None:
    """Подставляет подготовленную базу. Зовётся при запуске, до миграций.

    Порядок здесь не случайный. Прежняя база уходит в сторону вместе со
    своими `-wal` и `-shm`: эти два файла принадлежат именно ей, и
    оставленный рядом чужой `-wal` новая база приняла бы за свой. Удалять
    прежнюю нельзя: пока не убедились, что переехало хорошо, откат это
    переименование обратно, а не восстановление из ничего.
    """
    staged = pending(path)
    if staged is None:
        return None

    # Соединений с базой быть не должно: зовут эту функцию до первого
    # открытия. Но полагаться на порядок вызовов тут нельзя, цена ошибки
    # слишком велика. Windows на открытом файле просто откажет, а Linux
    # переименует молча, вытащив файл из-под живого соединения, и это
    # испорченные данные вместо честного отказа.
    db.close_all()

    target = Path(path) if path is not None else config.db_path()
    folder = target.parent
    stamp = datetime.now().strftime("%Y-%m-%d-%H%M%S")
    replaced = folder / REPLACED_FMT.format(stamp=stamp)

    if not _looks_like_sqlite(staged):
        staged.unlink(missing_ok=True)
        return (
            "Подготовленный файл оказался не базой данных, замену не делаю. "
            "Нынешняя база осталась на месте."
        )

    if target.exists():
        target.replace(replaced)

    # Спутники разбираются всегда, а не только когда прежняя база на месте.
    # Обычный путь при поломке это «удалю базу и разверну снимок», и тогда
    # `-wal` остаётся сиротой: новая база примет его за свой и накатит
    # поверх свежих страниц чужие, а отличить его SQLite не может.
    for suffix in ("-wal", "-shm"):
        side = folder / (target.name + suffix)
        if side.exists():
            if replaced.exists():
                side.replace(folder / (replaced.name + suffix))
            else:
                side.unlink()
        # Свои спутники подготовленного файла тоже не должны пережить замену:
        # после неё они оказались бы рядом с базой под чужим именем.
        (folder / (staged.name + suffix)).unlink(missing_ok=True)

    staged.replace(target)
    return (
        f"База заменена присланным снимком. Прежняя сохранена как {replaced.name}, "
        f"её можно удалить, когда убедитесь, что всё на месте."
    )


def human(size: int) -> str:
    """Размер словами для человека: мегабайты с одним знаком."""
    mb = size / (1024 * 1024)
    if mb < 1:
        return f"{size / 1024:.0f} КБ"
    return f"{mb:.1f} МБ".replace(".", ",")
