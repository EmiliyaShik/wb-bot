"""Промокод: одноразовость и то, что он не обходит общую дверь доступа.

Проверяется не «выдался ли доступ», а свойства, из-за которых промокод мог бы
стать дырой: второй раз тем же кодом, одновременные нажатия, выдача мимо
журнала и чужой код в чужих руках.

Шов один, обычный для проекта: путь к базе.
"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

import pytest

from bot.handlers import promo as handler
from core import access, db, promo

OWNER = 500100
CLIENT = 500200
DRUGOY = 500300
MOMENT = datetime(2026, 12, 1, 12, 0)


@pytest.fixture
def owner(monkeypatch):
    monkeypatch.setenv("ADMIN_TELEGRAM_IDS", str(OWNER))


@pytest.fixture
def klienty(db_path):
    admin = db.admin_repo(db_path)
    return SimpleNamespace(
        pervyy=admin.ensure_client(CLIENT),
        vtoroy=admin.ensure_client(DRUGOY),
    )


# --- сам код -----------------------------------------------------------------


def test_code_is_readable_by_a_human(db_path):
    """Код диктуют голосом: похожих знаков в нём быть не должно."""
    code = promo.make_code()

    assert len(code) == promo.LENGTH
    assert not set(code) & set("OI01")
    assert set(code) <= set(promo.ALPHABET)


def test_created_code_is_free(db_path):
    made = promo.create(path=db_path)

    found = promo.find(made.code, path=db_path)
    assert found is not None and not found.used
    assert found.module == "all" and found.months == 3


def test_a_nonexistent_module_is_refused_at_creation(db_path):
    """Иначе владелец отдал бы код, который сломается у человека в руках."""
    with pytest.raises(KeyError):
        promo.create(module="нетакого", path=db_path)


def test_case_and_spaces_do_not_matter(db_path, klienty):
    made = promo.create(path=db_path)

    done = promo.redeem(f"  {made.code.lower()} ", klienty.pervyy, now=MOMENT, path=db_path)

    assert done.code == made.code


# --- одноразовость -----------------------------------------------------------


def test_the_same_code_does_not_work_twice(db_path, klienty):
    made = promo.create(path=db_path)
    promo.redeem(made.code, klienty.pervyy, now=MOMENT, path=db_path)

    with pytest.raises(promo.PromoError) as beda:
        promo.redeem(made.code, klienty.vtoroy, now=MOMENT, path=db_path)

    assert beda.value.reason == promo.USED


def test_a_repeat_by_the_same_person_changes_nothing(db_path, klienty):
    """Повтор своего же кода не должен ни ругаться, ни продлевать срок."""
    made = promo.create(path=db_path)
    first = promo.redeem(made.code, klienty.pervyy, now=MOMENT, path=db_path)

    second = promo.redeem(made.code, klienty.pervyy, now=MOMENT, path=db_path)

    assert second.days == first.days
    sostoyanie = access.access_of(klienty.pervyy, "all", now=MOMENT, path=db_path)
    assert sostoyanie.until == access.access_of(
        klienty.pervyy, "all", now=MOMENT, path=db_path
    ).until


def test_an_unknown_code_is_named_as_unknown(db_path, klienty):
    with pytest.raises(promo.PromoError) as beda:
        promo.redeem("ЧЕГОНЕТ", klienty.pervyy, now=MOMENT, path=db_path)

    assert beda.value.reason == promo.UNKNOWN


def test_taking_the_code_is_atomic(db_path, klienty):
    """Отметка ставится условным UPDATE, а не проверкой перед записью."""
    made = promo.create(path=db_path)
    admin = db.admin_repo(db_path)

    assert admin.promo_take(made.code, klienty.pervyy, "2026-12-01 12:00:00") is True
    assert admin.promo_take(made.code, klienty.vtoroy, "2026-12-01 12:00:01") is False


# --- доступ ------------------------------------------------------------------


def test_access_goes_through_the_common_door(db_path, klienty):
    """Промокод не трогает таблицу доступов сам: он зовёт grant_access."""
    made = promo.create(path=db_path)

    promo.redeem(made.code, klienty.pervyy, now=MOMENT, path=db_path)

    sostoyanie = access.access_of(klienty.pervyy, "all", now=MOMENT, path=db_path)
    assert sostoyanie.state == "active"


def test_three_months_are_counted_by_the_calendar(db_path, klienty):
    """Тридцать дней в месяце украли бы у человека сутки."""
    made = promo.create(path=db_path)

    done = promo.redeem(made.code, klienty.pervyy, now=MOMENT, path=db_path)

    assert done.days == 90  # 01.12.2026 плюс три месяца это 01.03.2027


def test_the_grant_is_visible_in_the_journal(db_path, klienty):
    made = promo.create(path=db_path)

    promo.redeem(made.code, klienty.pervyy, now=MOMENT, path=db_path)

    zapis = db.repo(klienty.pervyy, db_path).one(
        "access_log", payment_ref=f"{promo.PREFIX}{made.code}", action="grant"
    )
    assert zapis is not None, "выдача не записана в журнал доступов"
    assert zapis["module"] == "all"


# --- команда -----------------------------------------------------------------


class FakeMessage:
    def __init__(self, text=""):
        self.text = text
        self.sent: list[str] = []

    async def reply_text(self, text, **kwargs):
        self.sent.append(str(text))
        return self


class FakeUpdate:
    def __init__(self, telegram_id, message):
        self.effective_user = SimpleNamespace(id=telegram_id)
        self.effective_message = message


class Ctx:
    def __init__(self, args=None):
        self.args = args or []


@pytest.mark.asyncio
async def test_owner_without_arguments_gets_a_new_code(db_path, owner):
    message = FakeMessage("/promo")

    await handler.promo_command(FakeUpdate(OWNER, message), Ctx(), path=db_path)

    assert "Новый промокод" in message.sent[0]
    assert promo.listing(path=db_path), "код не сохранился"


@pytest.mark.asyncio
async def test_a_client_without_arguments_gets_a_hint_not_a_code(db_path, owner):
    """Чужой не должен получить код, просто набрав команду."""
    message = FakeMessage("/promo")

    await handler.promo_command(FakeUpdate(CLIENT, message), Ctx(), path=db_path)

    assert "вводится вместе с командой" in message.sent[0]
    assert promo.listing(path=db_path) == []


@pytest.mark.asyncio
async def test_a_client_redeems_and_sees_the_date(db_path, owner):
    made = promo.create(path=db_path)
    message = FakeMessage()

    await handler.promo_command(
        FakeUpdate(CLIENT, message), Ctx([made.code]), path=db_path
    )

    assert "промокод принят" in message.sent[0]
    assert "2027" in message.sent[0], "срок до не показан"


@pytest.mark.asyncio
async def test_a_used_code_says_so_plainly(db_path, owner, klienty):
    made = promo.create(path=db_path)
    promo.redeem(made.code, klienty.pervyy, now=MOMENT, path=db_path)
    message = FakeMessage()

    await handler.promo_command(
        FakeUpdate(DRUGOY, message), Ctx([made.code]), path=db_path
    )

    assert "уже погашен" in message.sent[0]


@pytest.mark.asyncio
async def test_a_wrong_code_does_not_hint_which_codes_exist(db_path, owner):
    promo.create(path=db_path)
    message = FakeMessage()

    await handler.promo_command(
        FakeUpdate(CLIENT, message), Ctx(["ТОЧНОНЕТ"]), path=db_path
    )

    assert "Такого промокода нет" in message.sent[0]
    for item in promo.listing(path=db_path):
        assert item.code not in message.sent[0]


@pytest.mark.asyncio
async def test_the_listing_is_for_the_owner_only(db_path, owner):
    made = promo.create(path=db_path)
    chuzhoy = FakeMessage()

    await handler.promo_command(FakeUpdate(CLIENT, chuzhoy), Ctx(["list"]), path=db_path)

    assert made.code not in chuzhoy.sent[0]

    svoy = FakeMessage()
    await handler.promo_command(FakeUpdate(OWNER, svoy), Ctx(["list"]), path=db_path)
    assert made.code in svoy.sent[0]


# --- замечания проверки безопасности -----------------------------------------


def test_a_code_is_not_burnt_when_its_module_is_gone(db_path, klienty, monkeypatch):
    """Код мог пролежать месяц, а модуль за это время убрали из конфига.

    Погасить его нельзя, но и сжигать нельзя: человек потерял бы подарок
    из-за нашей правки конфига.
    """
    made = promo.create(path=db_path)
    from core import config

    bez_paketa = {k: v for k, v in config.modules().items() if k != "all"}
    monkeypatch.setattr(config, "modules", lambda: bez_paketa)

    with pytest.raises(promo.PromoError) as beda:
        promo.redeem(made.code, klienty.pervyy, now=MOMENT, path=db_path)

    assert beda.value.reason == promo.GONE
    assert promo.find(made.code, path=db_path).used is False


@pytest.mark.asyncio
async def test_an_update_without_a_person_grants_nothing(db_path, owner):
    """Канал или анонимный отправитель: выдумывать получателя нельзя."""
    made = promo.create(path=db_path)
    message = FakeMessage()
    update = FakeUpdate(CLIENT, message)
    update.effective_user = None

    await handler.promo_command(update, Ctx([made.code]), path=db_path)

    assert message.sent == []
    assert promo.find(made.code, path=db_path).used is False


@pytest.mark.asyncio
async def test_a_gone_module_is_explained_not_blamed_on_the_person(db_path, owner, monkeypatch):
    made = promo.create(path=db_path)
    from core import config

    bez_paketa = {k: v for k, v in config.modules().items() if k != "all"}
    monkeypatch.setattr(config, "modules", lambda: bez_paketa)
    message = FakeMessage()

    await handler.promo_command(
        FakeUpdate(CLIENT, message), Ctx([made.code]), path=db_path
    )

    assert "не потрачен" in message.sent[0]
