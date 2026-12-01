"""Маленький веб-сервер в том же процессе, что и бот: приём оплаты и документы.

Приём оплаты это `POST /pay/webhook`, туда стучится Prodamus с уведомлением
об оплате. GET на тот же адрес получает отказ 405 «метод не поддержан»:
уведомление приходит только POST'ом, и отвечать на любопытный заход
браузером нам нечего.

Документы оператора (политика, согласия, оферта) живут на `GET /docs`. Они
оказались здесь потому, что сервер уже есть, он на российской ноде и с
готовым сертификатом, а прежнее место публикации из России не открывается
(подробности и причины в `core/legal`). Всё остальное по-прежнему 404.

Почему сервер живёт рядом с ботом, а не отдельным процессом: так советует
хостинг, и так проще. Боту нужны та же база и тот же Telegram, а второй
процесс означал бы вторую копию и очереди, и расписания.

Порт берётся из окружения, и он же решает, запускать сервер вообще. Нет
`PORT` - сервера нет: локально при разработке лишний слушающий порт не
нужен, а на хостинге переменную передаёт платформа.

Почему aiohttp, а не «сами разберём запрос»: Prodamus шлёт уведомление
`multipart/form-data`, и разбирать его руками значит написать свой парсер
многочастного тела. Ошибка в нём выглядела бы как неверная подпись, то есть
как потерянная оплата.

Текстов для клиента тут нет и теперь: страницы документов собирает
`core/legal`, а сервер только раздаёт их и выбирает код ответа.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from aiohttp import web

from bot import payments
from core import audit, config, legal

logger = logging.getLogger(__name__)

# Путь уведомления. Тот же, что владелец впишет в настройках Prodamus.
PAY_PATH = "/pay/webhook"

# Документы: список и страница документа.
DOCS_PATH = legal.BASE
DOC_PATH = f"{legal.BASE}/{{slug}}"

# Браузеры и мессенджеры держат страницу документа недолго: редакция меняется
# редко, но когда меняется, человек должен увидеть новую, а не вчерашнюю.
DOCS_CACHE = "public, max-age=600"

# О незаданных реквизитах владельцу говорится один раз на запуск: страницу
# документа могут открывать много раз подряд, и чинится это всё равно одной
# правкой переменных.
_said_about: set[str] = set()

# Порт, который ждёт хостинг. Это его число, а не наша настройка: то же
# самое стоит в поле «Порт» карточки бота, снаружи на него проксируется 443,
# и поменять его в одном месте без другого нельзя.
DEFAULT_PORT = 3000

# Откуда берётся порт, по порядку. Своя переменная идёт первой, хостинговая
# второй: платформа передаёт PORT сама, но строить приём денег на честном
# слове чужой переменной нельзя. Не приехала - сервер молча не поднимется, и
# уведомления об оплате будут уходить в никуда, а узнаем мы об этом от
# клиента, который заплатил и не получил доступ. WEB_PORT это способ сказать
# прямо и не зависеть от того, передаёт платформа что-нибудь или нет.
PORT_VARS = ("WEB_PORT", "PORT")

# Заголовок с подписью уведомления.
SIGN_HEADER = "Sign"


def web_port() -> int:
    """Порт для входящих запросов. Ноль означает «сервер не поднимать»."""
    for name in PORT_VARS:
        raw = config.env(name)
        if not raw:
            continue
        try:
            port = int(raw)
        except ValueError:
            logger.warning("значение %s=%s не разобрать", name, raw)
            continue
        if 0 < port < 65536:
            return port
        logger.warning("значение %s=%s вне диапазона портов", name, raw)
    return 0


def make_app(app: Any, path: str | Path | None = None) -> web.Application:
    """Приложение aiohttp с единственным обработчиком оплаты."""
    receive = payments.make_receiver(app, path)

    async def handle(request: web.Request) -> web.Response:
        # `post()` сам разбирает и multipart, и обычную форму. Поля читаются
        # плоско, как их прислали: разворачивает их обратно в структуру уже
        # core.billing.payform, потому что по ней считается подпись.
        try:
            fields = dict(await request.post())
        except Exception:  # noqa: BLE001 - кривое тело это не наша авария
            logger.exception("не удалось разобрать тело уведомления об оплате")
            return web.Response(status=400, text="bad request")
        sign = request.headers.get(SIGN_HEADER, "")
        code, body = await receive(fields, sign)
        return web.Response(status=code, text=body)

    async def docs_index(request: web.Request) -> web.Response:
        return web.Response(
            text=legal.index(), content_type="text/html", charset="utf-8",
            headers={"Cache-Control": DOCS_CACHE},
        )

    async def doc_page(request: web.Request) -> web.Response:
        slug = request.match_info.get("slug", "")
        document = legal.find(slug)
        if document is None:
            # Чужой заход по выдуманному адресу это не событие: отвечаем тем
            # же, чем отвечает сервер на любой незнакомый путь.
            raise web.HTTPNotFound()
        nedostayot = legal.missing(document.slug)
        if nedostayot:
            if document.slug not in _said_about:
                _said_about.add(document.slug)
                audit.log(
                    "legal",
                    None,
                    f"Документ «{document.title}» не отдаётся: не заданы "
                    f"переменные {', '.join(nedostayot)}.",
                    level="error",
                )
            return web.Response(
                status=503, text=legal.not_ready_page(),
                content_type="text/html", charset="utf-8",
            )
        stranica = legal.page(document.slug)
        if stranica is None:
            # Документ только что нашёлся в реестре, то есть сюда не попасть.
            # Пустая страница вместо документа была бы хуже отказа: человек
            # решил бы, что документа нет, а владелец ничего бы не узнал.
            logger.error("документ %s нашёлся, но не собрался", document.slug)
            raise web.HTTPNotFound()
        return web.Response(
            text=stranica, content_type="text/html",
            charset="utf-8", headers={"Cache-Control": DOCS_CACHE},
        )

    served = web.Application()
    served.router.add_post(PAY_PATH, handle)
    served.router.add_get(DOCS_PATH, docs_index)
    # Со слешем на конце и без него: человек приходит по ссылке из письма или
    # из браузерной истории, и отказывать ему из-за слеша незачем.
    served.router.add_get(f"{DOCS_PATH}/", docs_index)
    served.router.add_get(DOC_PATH, doc_page)
    return served


async def start(app: Any, path: str | Path | None = None) -> Any:
    """Поднимает сервер, если порт задан. Возвращает runner или None.

    Сбой запуска сервера бота не роняет: без приёма оплаты бот работает
    по-прежнему, а владелец выдаёт доступ командой. Упасть целиком из-за
    занятого порта было бы хуже самой проблемы.
    """
    port = web_port()
    if not port:
        return None
    try:
        runner = web.AppRunner(make_app(app, path))
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", port).start()
    except Exception:  # noqa: BLE001 - бот важнее приёма оплаты
        logger.exception("не удалось поднять веб-сервер на порту %s", port)
        audit.log(
            "webserver",
            None,
            f"Веб-сервер на порту {port} не поднялся: уведомления об оплате "
            "приходить не будут, доступ придётся выдавать командой.",
            level="error",
        )
        return None
    audit.log(
        "webserver",
        None,
        f"Приём оплаты слушает порт {port}, путь {PAY_PATH}. "
        f"Документы отдаются по пути {DOCS_PATH}.",
    )
    return runner


async def stop(runner: Any) -> None:
    """Гасит сервер. Молча, если его и не было."""
    if runner is None:
        return
    try:
        await runner.cleanup()
    except Exception:  # noqa: BLE001 - остановку нечем чинить
        logger.exception("веб-сервер не остановился чисто")
