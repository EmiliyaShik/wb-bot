"""Промокод: бесплатный доступ, который владелец выдаёт лично.

Код не анонсируется в боте и не продаётся: владелец выдаёт его человеку сам,
а тот гасит его командой. Поэтому здесь нет ни цен, ни счетов, ни оплаты:
промокод это просто ещё одно основание для той же самой выдачи доступа.

Дверь к доступу остаётся одна. Промокод не трогает таблицу доступов сам, он
зовёт `core.access.grant_access` с собственным `payment_ref` вида
`PROMO-<код>`. Из этого следуют два удобных свойства даром: выдача видна в
журнале наравне с оплатой, а повтор того же кода ничего не продлевает, даже
если отметка о погашении почему-то не записалась.

Одноразовость держит не проверка перед выдачей, а сама запись: отметка
ставится условным UPDATE, и второй погасить уже не сможет. Проверка чтением
перед записью пропустила бы два одновременных нажатия.
"""

from __future__ import annotations

import logging
import secrets
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from core import access, audit, billing, config, db

logger = logging.getLogger(__name__)

# Без похожих знаков: код диктуют голосом и переписывают руками, а ноль с
# буквой О и единица с I путаются чаще всего.
ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
LENGTH = 10

DEFAULT_MODULE = "all"
DEFAULT_MONTHS = 3

PREFIX = "PROMO-"


class PromoError(Exception):
    """Код погасить нельзя. Причина в `reason`, текст подбирает хендлер."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


UNKNOWN = "unknown"
USED = "used"
# Код настоящий и свободен, но модуль, который он даёт, из конфига убрали.
GONE = "gone"


@dataclass(frozen=True)
class Promo:
    """Код как он лежит в базе."""

    code: str
    module: str
    months: int
    note: str
    used_by: int | None
    used_at: str | None

    @property
    def used(self) -> bool:
        return bool(self.used_at)


@dataclass(frozen=True)
class Redeemed:
    """Чем кончилось погашение: что выдано и до какого числа."""

    code: str
    module: str
    months: int
    days: int
    until: datetime | None


def make_code() -> str:
    """Случайный код. Берётся `secrets`, а не `random`: код это пропуск."""
    return "".join(secrets.choice(ALPHABET) for _ in range(LENGTH))


def _row_to_promo(row) -> Promo:
    return Promo(
        code=str(row["code"]),
        module=str(row["module"]),
        months=int(row["months"]),
        note=str(row["note"] or ""),
        used_by=int(row["used_by"]) if row["used_by"] is not None else None,
        used_at=row["used_at"],
    )


def create(
    *,
    module: str = DEFAULT_MODULE,
    months: int = DEFAULT_MONTHS,
    note: str = "",
    path: str | Path | None = None,
) -> Promo:
    """Заводит новый код. Модуль проверяется здесь, а не при погашении.

    Несуществующий модуль обязан отваливаться в момент создания: иначе
    владелец отдал бы человеку код, который сломается у того в руках.
    """
    module = str(module)
    if module not in config.modules():
        raise KeyError(f"нет такого модуля: {module}")
    months = int(months)
    if months < 1:
        raise ValueError("промокод выдаётся минимум на месяц")

    admin = db.admin_repo(path)
    code = make_code()
    admin.promo_add(code, module, months, note)
    audit.log("promo", None, f"создан промокод на {module}, месяцев {months}", path=path)
    return Promo(code=code, module=module, months=months, note=note, used_by=None, used_at=None)


def find(code: str, *, path: str | Path | None = None) -> Promo | None:
    row = db.admin_repo(path).promo(normalize(code))
    return _row_to_promo(row) if row is not None else None


def listing(limit: int = 50, *, path: str | Path | None = None) -> list[Promo]:
    return [_row_to_promo(row) for row in db.admin_repo(path).promos(limit)]


def normalize(code: str) -> str:
    """Код из сообщения: без пробелов и в верхнем регистре.

    Человек перепишет его как угодно, и отказывать ему из-за регистра значит
    терять клиента на ровном месте.
    """
    return str(code or "").strip().upper().replace(" ", "")


def redeem(
    code: str,
    client_id: int,
    *,
    now: datetime | None = None,
    path: str | Path | None = None,
) -> Redeemed:
    """Гасит код и включает доступ. Второй раз тем же кодом не выйдет."""
    code = normalize(code)
    admin = db.admin_repo(path)
    row = admin.promo(code)
    if row is None:
        raise PromoError(UNKNOWN)

    promo = _row_to_promo(row)
    moment = now or datetime.now()

    # Свой же код, погашенный раньше: это повтор, а не чужая попытка.
    # Выдача ниже идемпотентна по payment_ref, поэтому повтор безопасен и
    # просто вернёт уже выданный доступ.
    svoy = promo.used and promo.used_by == int(client_id)
    if promo.used and not svoy:
        raise PromoError(USED)

    # Модуль проверяется ещё раз, уже перед погашением. Код мог пролежать
    # месяц, а модуль за это время убрали из конфига: тогда `grant_access`
    # откажет, но код уже был бы помечен использованным, то есть человек
    # потерял бы подарок на ровном месте.
    if promo.module not in config.modules():
        raise PromoError(GONE)

    if not svoy:
        vzyal = admin.promo_take(code, client_id, moment.strftime("%Y-%m-%d %H:%M:%S"))
        if not vzyal:
            # Кто-то успел между чтением и записью.
            raise PromoError(USED)

    days = billing.months_to_days(promo.months, moment.date())
    granted = access.grant_access(
        client_id,
        promo.module,
        days,
        f"{PREFIX}{code}",
        method="promo",
        actor="promo",
        now=moment,
        path=path,
    )
    audit.log(
        "promo",
        client_id,
        f"промокод погашен: {promo.module} на {promo.months} мес, дней {days}",
        path=path,
    )
    return Redeemed(
        code=code,
        module=promo.module,
        months=promo.months,
        days=days,
        until=getattr(granted, "until", None),
    )
