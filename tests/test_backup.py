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
