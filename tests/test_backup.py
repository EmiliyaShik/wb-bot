"""Снимок базы: то, ради чего он вообще нужен.

Проверяется не «создался ли файл», а три вещи, из-за которых резервная копия
бывает бесполезной именно тогда, когда понадобилась. Первая: снимок обязан
открываться как база и содержать данные, а не быть обрезанным куском файла,
у которого половина свежих страниц осталась в WAL. Вторая: за собой он
обязан убирать, иначе забытый архив доест место на том же томе, где живёт
база. Третья: разрезанный на части архив обязан собираться обратно простой
склейкой, без нашего кода.

Шов один, обычный для проекта: путь к базе. Telegram подменён.
"""

from __future__ import annotations

import gzip
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from bot.handlers import backup as handler
from core import backup, db

OWNER = 500100
STRANGER = 500200


@pytest.fixture
def owner(monkeypatch):
    monkeypatch.setenv("ADMIN_TELEGRAM_IDS", str(OWNER))


@pytest.fixture
def filled(db_path):
    """База с клиентом внутри: снимок пустой базы ничего не доказывает."""
    db.admin_repo(db_path).ensure_client(OWNER)
    return db_path


def unpack(archive: Path, target: Path) -> Path:
    with gzip.open(archive, "rb") as packed:
        target.write_bytes(packed.read())
    return target


def glue(parts, target: Path) -> Path:
    with open(target, "wb") as out:
        for part in parts:
            out.write(part.read_bytes())
    return target


# --- сам снимок --------------------------------------------------------------


def test_the_snapshot_opens_as_a_database(filled, tmp_path):
    snapshot = backup.make(filled)

    restored = unpack(snapshot.files[0], tmp_path / "restored.db")
    conn = sqlite3.connect(restored)
    try:
        rows = conn.execute("select telegram_id from clients").fetchall()
    finally:
        conn.close()

    assert [row[0] for row in rows] == [OWNER]


def test_the_work_file_does_not_stay_behind(filled):
    """Временная копия весит столько же, сколько база, и забывать её нельзя."""
    backup.make(filled)

    assert not (filled.parent / backup.WORK_NAME).exists()


def test_a_big_archive_goes_in_parts_and_glues_back(filled, tmp_path):
    """Предел документа у Telegram настоящий, и упереться в него мы обязаны уметь."""
    snapshot = backup.make(filled, limit=1024)

    assert snapshot.split and snapshot.parts > 1
    # Целый архив не остаётся лежать рядом с частями: это была бы вторая копия.
    assert not list(filled.parent.glob("wbrentgen-*.db.gz"))

    glued = glue(snapshot.files, tmp_path / "glued.db.gz")
    restored = unpack(glued, tmp_path / "restored.db")
    conn = sqlite3.connect(restored)
    try:
        assert conn.execute("select count(*) from clients").fetchone()[0] == 1
    finally:
        conn.close()


def test_parts_are_named_so_that_order_survives_sorting(filled):
    snapshot = backup.make(filled, limit=1024)

    names = [file.name for file in snapshot.files]
    assert names == sorted(names), "части рассыпаются при сортировке по имени"


def test_clear_takes_the_files_away(filled):
    snapshot = backup.make(filled)

    backup.clear(snapshot)

    assert not any(file.exists() for file in snapshot.files)


def test_sweep_picks_up_what_a_crash_left(filled):
    """Бота погасили посреди отправки: архив остался, место не вернулось."""
    stale = filled.parent / "wbrentgen-2026-01-01-0000.db.gz"
    stale.write_bytes("обломок".encode("utf-8"))

    removed = backup.sweep(filled)

    assert removed == 1 and not stale.exists()


def test_the_base_itself_is_not_touched(filled):
    before = filled.read_bytes()

    backup.make(filled)

    assert filled.read_bytes() == before


def test_no_space_is_refused_before_any_work(filled, monkeypatch):
    """Кончившееся место посреди VACUUM это занятый диск и битая копия."""
    import shutil

    monkeypatch.setattr(
        shutil, "disk_usage", lambda _: SimpleNamespace(total=0, used=0, free=1)
    )

    with pytest.raises(backup.NotEnoughSpace):
        backup.make(filled)

    assert not (filled.parent / backup.WORK_NAME).exists()


# --- команда -----------------------------------------------------------------


class FakeMessage:
    def __init__(self, text: str = "/backup"):
        self.text = text
        self.sent: list[str] = []

    async def reply_text(self, text, **kwargs):
        self.sent.append(str(text))
        return self


class FakeBot:
    def __init__(self, broken: bool = False):
        self.documents: list[tuple[int, str, int]] = []
        self.broken = broken

    async def send_document(self, chat_id, document, filename=None, **kwargs):
        if self.broken:
            raise RuntimeError("Telegram молчит")
        self.documents.append((int(chat_id), str(filename), len(document.read())))


class Ctx:
    def __init__(self, broken: bool = False):
        self.bot = FakeBot(broken)


class FakeUpdate:
    def __init__(self, telegram_id, message):
        self.effective_user = SimpleNamespace(id=telegram_id)
        self.effective_message = message


@pytest.mark.asyncio
async def test_a_stranger_gets_no_answer_at_all(filled, owner):
    """Иначе перебор команд выдал бы список админки любому."""
    message = FakeMessage()

    await handler.backup_command(FakeUpdate(STRANGER, message), Ctx(), path=filled)

    assert message.sent == []


@pytest.mark.asyncio
async def test_the_owner_gets_the_file(filled, owner):
    message = FakeMessage()
    context = Ctx()

    await handler.backup_command(FakeUpdate(OWNER, message), context, path=filled)

    assert len(context.bot.documents) == 1
    chat, name, size = context.bot.documents[0]
    assert chat == OWNER and name.endswith(".db.gz") and size > 0
    assert "Готово" in message.sent[-1]


@pytest.mark.asyncio
async def test_the_archive_does_not_stay_on_disk(filled, owner):
    """Снимок живёт ровно столько, сколько идёт отправка."""
    await handler.backup_command(FakeUpdate(OWNER, FakeMessage()), Ctx(), path=filled)

    assert not list(filled.parent.glob("wbrentgen-*"))


@pytest.mark.asyncio
async def test_a_failed_send_also_cleans_up(filled, owner):
    """Сбой отправки не должен оставлять вторую копию базы на том же диске."""
    message = FakeMessage()

    await handler.backup_command(
        FakeUpdate(OWNER, message), Ctx(broken=True), path=filled
    )

    assert not list(filled.parent.glob("wbrentgen-*"))
    assert "не получился" in message.sent[-1]


@pytest.mark.asyncio
async def test_the_owner_learns_about_lack_of_space(filled, owner, monkeypatch):
    import shutil

    monkeypatch.setattr(
        shutil, "disk_usage", lambda _: SimpleNamespace(total=0, used=0, free=1)
    )
    message = FakeMessage()

    await handler.backup_command(FakeUpdate(OWNER, message), Ctx(), path=filled)

    assert "мало места" in message.sent[-1]
    assert "бот работает как работал" in message.sent[-1]


# --- разворачивание присланного снимка ---------------------------------------


def put_archive(db_file: Path) -> Path:
    """Кладёт рядом с базой архив под тем именем, которое ждёт команда."""
    snapshot = backup.make(db_file)
    archive = db_file.parent / backup.INCOMING_NAME
    archive.write_bytes(snapshot.files[0].read_bytes())
    backup.clear(snapshot)
    return archive


def test_restore_prepares_but_does_not_replace(filled):
    """Главное свойство: до перезапуска живая база не трогается вовсе."""
    before = filled.read_bytes()
    archive = put_archive(filled)

    found = backup.stage(archive, filled)

    assert found.clients == 1
    assert backup.pending(filled) is not None
    assert filled.read_bytes() == before


def test_a_broken_archive_never_becomes_the_base(filled):
    archive = filled.parent / backup.INCOMING_NAME
    archive.write_bytes("это не архив".encode("utf-8"))

    with pytest.raises(backup.RestoreProblem):
        backup.stage(archive, filled)

    assert backup.pending(filled) is None


def test_someone_elses_database_is_refused(filled, tmp_path):
    """Целый файл SQLite, но не наш: таблиц бота в нём нет."""
    alien = tmp_path / "alien.db"
    conn = sqlite3.connect(alien)
    conn.execute("create table shopping (item text)")
    conn.commit()
    conn.close()

    archive = filled.parent / backup.INCOMING_NAME
    with gzip.open(archive, "wb") as packed:
        packed.write(alien.read_bytes())

    with pytest.raises(backup.RestoreProblem) as problem:
        backup.stage(archive, filled)

    assert "не база бота" in str(problem.value)
    assert backup.pending(filled) is None


def test_the_swap_keeps_the_old_base_aside(filled):
    archive = put_archive(filled)
    backup.stage(archive, filled)

    message = backup.apply_pending(filled)

    assert message and "Прежняя сохранена" in message
    assert filled.exists() and backup.pending(filled) is None
    assert list(filled.parent.glob("replaced-*.db")), "откатиться стало не на что"


def test_the_old_wal_does_not_follow_the_new_base(filled):
    """Чужой -wal рядом с новой базой она приняла бы за свой."""
    wal = filled.parent / (filled.name + "-wal")
    wal.write_bytes(b"old wal")
    archive = put_archive(filled)
    backup.stage(archive, filled)

    backup.apply_pending(filled)

    assert not wal.exists()
    assert list(filled.parent.glob("replaced-*.db-wal")), "старый -wal потерян"


def test_without_a_prepared_file_the_start_changes_nothing(filled):
    before = filled.read_bytes()

    assert backup.apply_pending(filled) is None
    assert filled.read_bytes() == before


def test_sweep_does_not_eat_the_incoming_archive(filled):
    """Иначе бот стёр бы присланный архив при запуске, перед разворачиванием."""
    archive = put_archive(filled)

    backup.sweep(filled)

    assert archive.exists()


# --- команда /restore --------------------------------------------------------


@pytest.mark.asyncio
async def test_restore_is_silent_for_a_stranger(filled, owner):
    message = FakeMessage("/restore")

    await handler.restore_command(FakeUpdate(STRANGER, message), Ctx(), path=filled)

    assert message.sent == []


@pytest.mark.asyncio
async def test_restore_says_where_to_put_the_file(filled, owner):
    message = FakeMessage("/restore")

    await handler.restore_command(FakeUpdate(OWNER, message), Ctx(), path=filled)

    assert backup.INCOMING_NAME in message.sent[0]


@pytest.mark.asyncio
async def test_restore_marks_the_archive_as_used(filled, owner):
    """Иначе повтор команды развернул бы тот же архив поверх готового."""
    archive = put_archive(filled)
    message = FakeMessage("/restore")

    await handler.restore_command(FakeUpdate(OWNER, message), Ctx(), path=filled)

    assert not archive.exists()
    assert (filled.parent / (backup.INCOMING_NAME + ".applied")).exists()
    assert "ещё не заменена" in message.sent[-1]


@pytest.mark.asyncio
async def test_restore_names_the_reason_and_keeps_the_base(filled, owner):
    archive = filled.parent / backup.INCOMING_NAME
    archive.write_bytes("мусор".encode("utf-8"))
    before = filled.read_bytes()
    message = FakeMessage("/restore")

    await handler.restore_command(FakeUpdate(OWNER, message), Ctx(), path=filled)

    assert "не архив" in message.sent[-1]
    assert "цела и работает" in message.sent[-1]
    assert filled.read_bytes() == before


def test_a_half_unpacked_file_never_becomes_the_base(filled):
    """Распаковку могли оборвать: обрезок не должен считаться проверенным."""
    archive = put_archive(filled)
    backup.stage(archive, filled)
    # Имитируем обрыв: обрезок лежит под рабочим именем распаковки.
    (filled.parent / (backup.STAGED_NAME + ".part")).write_bytes(b"half")

    assert backup.pending(filled) is not None
    assert backup.apply_pending(filled) is not None


def test_garbage_under_the_prepared_name_is_refused(filled):
    """Последняя проверка перед заменой: это вообще файл базы?

    Сравнивать байты файла тут нельзя: закрытие соединения обновляет
    служебный счётчик в заголовке SQLite, и база «меняется», ничего не
    потеряв. Смотреть надо на содержимое.
    """
    (filled.parent / backup.STAGED_NAME).write_bytes("не база".encode("utf-8"))

    message = backup.apply_pending(filled)

    assert message and "не базой данных" in message
    assert backup.pending(filled) is None
    conn = sqlite3.connect(filled)
    try:
        assert conn.execute("select count(*) from clients").fetchone()[0] == 1
    finally:
        conn.close()


def test_an_orphan_wal_does_not_meet_the_new_base(filled):
    """Обычный путь поломки: базу удалили руками, а -wal остался сиротой."""
    archive = put_archive(filled)
    backup.stage(archive, filled)
    db.close_all()
    orphan = filled.parent / (filled.name + "-wal")
    orphan.write_bytes(b"orphan wal")
    filled.unlink()

    backup.apply_pending(filled)

    assert filled.exists() and not orphan.exists()


def test_the_prepared_file_leaves_no_companions(filled):
    archive = put_archive(filled)
    backup.stage(archive, filled)
    staged_wal = filled.parent / (backup.STAGED_NAME + "-wal")
    staged_wal.write_bytes(b"staged wal")

    backup.apply_pending(filled)

    assert not staged_wal.exists()


def test_a_file_that_is_not_an_archive_is_named_so(filled):
    """Мусорный файл не должен притворяться нехваткой места.

    В хвосте gzip лежит размер распакованного. У постороннего файла там
    случайное число, и проверка места, сделанная до проверки формата,
    срабатывала или нет в зависимости от свободного диска.
    """
    archive = filled.parent / backup.INCOMING_NAME
    archive.write_bytes("вовсе не архив".encode("utf-8"))

    with pytest.raises(backup.RestoreProblem) as beda:
        backup.stage(archive, filled)

    assert "не архив" in str(beda.value)
