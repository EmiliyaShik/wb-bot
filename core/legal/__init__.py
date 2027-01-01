"""Документы оператора на своём адресе: политика, согласия, оферта.

Зачем свой адрес. Политика и согласия лежали на telegra.ph, а он из России
не открывается вовсе: проверено с машины владельца, обычные сайты отвечают,
а этот домен не отвечает ни одной страницей. Внутри Telegram ссылка всё ещё
открывается, потому что страницу рисуют серверы Telegram, и поэтому беду
было не видно. Человек же, открывший ту же ссылку в браузере на компьютере,
не видел ничего, а политику закон требует держать в свободном доступе
(152-ФЗ, ст. 18.1), а согласие, текст которого нельзя прочитать, это слабое
согласие.

Отдаёт документы тот бот, у которого уже есть веб-сервер для приёма оплаты,
и живёт он на российской ноде с готовым сертификатом. Второго сервера ради
четырёх страниц заводить незачем.

Реквизитов ИП в этих файлах нет: репозиторий публичный. В тексте стоят
подстановки с именами переменных окружения (`{{SELLER_INN}}` и подобные), а
значения приезжают из окружения при отдаче страницы. Если какого-то значения
нет, документ не отдаётся вовсе: политика без названного оператора это не
политика, и пустое место в ней хуже отсутствия страницы.

Ссылки внутри документов относительные (`/docs/politika`). Так они не зависят
ни от домена, ни от переменной: страница лежит на том же сайте. Абсолютные
адреса нужны только кнопкам в Telegram, и их боту даёт окружение.

Разметка документов это Markdown, но переводит её в HTML свой маленький
перевод, а не библиотека: нужны ровно заголовки, абзацы, списки, цитаты,
жирное, код и ссылки. Чего перевод не знает, то он не выбрасывает, а
показывает текстом и пишет строку в журнал: потерянный абзац в документе
хуже некрасивого.
"""

from __future__ import annotations

import functools
import html
import logging
import re
from dataclasses import dataclass
from pathlib import Path

from core import config

logger = logging.getLogger(__name__)

FOLDER = Path(__file__).parent / "documents"

# Адрес, по которому живёт список документов. То же слово стоит в ссылках
# внутри самих документов, поэтому меняется оно в двух местах сразу.
BASE = "/docs"


@dataclass(frozen=True)
class Document:
    """Документ как он лежит в папке: имя файла, заголовок и строка для списка."""

    slug: str
    title: str
    file: str
    about: str


DOCUMENTS: tuple[Document, ...] = (
    Document(
        "politika",
        "Политика обработки персональных данных",
        "politika.md",
        "Какие данные собирают сервисы оператора, зачем, сколько хранят и кому передают.",
    ),
    Document(
        "soglasie-pd",
        "Согласие на обработку персональных данных",
        "soglasie-pd.md",
        "Текст, который человек принимает кнопкой в боте. Обязательное согласие.",
    ),
    Document(
        "soglasie-novosti",
        "Согласие на новости и специальные предложения",
        "soglasie-novosti.md",
        "Отдельное согласие на рекламные сообщения. Необязательное, отказ ничему не мешает.",
    ),
    Document(
        "oferta-sytyj-minus",
        "Публичная оферта «Сытый минус»",
        "oferta-sytyj-minus.md",
        "Условия доступа к боту «Сытый минус»: что входит, сколько стоит, как вернуть деньги.",
    ),
    # «Сытый минус» в мессенджере MAX: тот же сервис, но другой мессенджер, и
    # данные идут через другую компанию. Поэтому тексты свои, а не общие.
    # Адрес бота в MAX содержит ИНН, и в файлах он собран из подстановки.
    Document(
        "oferta-sytyj-minus-max",
        "Публичная оферта «Сытый минус» в MAX",
        "oferta-sytyj-minus-max.md",
        "Условия доступа к боту «Сытый минус» в мессенджере MAX.",
    ),
    Document(
        "politika-sytyj-minus-max",
        "Политика обработки персональных данных: «Сытый минус» в MAX",
        "politika-sytyj-minus-max.md",
        "Какие данные собирает бот в MAX, зачем, сколько хранит и кому передаёт.",
    ),
    Document(
        "soglasie-pd-sytyj-minus-max",
        "Согласие на обработку персональных данных: «Сытый минус» в MAX",
        "soglasie-pd-sytyj-minus-max.md",
        "Текст, который человек принимает кнопкой в боте в MAX. Обязательное согласие.",
    ),
    Document(
        "soglasie-novosti-sytyj-minus-max",
        "Согласие на новости и специальные предложения: «Сытый минус» в MAX",
        "soglasie-novosti-sytyj-minus-max.md",
        "Отдельное согласие на рекламные сообщения в MAX. Необязательное.",
    ),
)

# Переменные окружения, значения которых подставляются в документы. Список
# свой, а не из `config.seller_details()`: там реквизиты для счёта, и нехватка
# любого из них означает «счёт не собрать». Здесь набор другой, и путать их
# нельзя, иначе владелец получит сообщение про невыставленный счёт из-за
# отсутствующей запятой в адресе документа.
#
# Имя оператора берётся из `SELLER_FIO`, а не из `SELLER_NAME`, и это не
# придирка. В `SELLER_NAME` лежит имя получателя платежа, как его держит
# банк: заглавными и со словом «индивидуальный предприниматель» внутри. В
# счёте оно обязано быть таким, иначе платёж не дойдёт, а в документе
# получается «индивидуальный предприниматель ИНДИВИДУАЛЬНЫЙ ПРЕДПРИНИМАТЕЛЬ
# ИВАНОВА МАРИЯ ПЕТРОВНА»: и крик, и дубль. Приводить банковскую форму к
# человеческой кодом нельзя: это чужое имя, и угадывать его падежи и
# сокращения мы не вправе.
FIELDS = (
    "SELLER_FIO",
    "SELLER_NAME_DATIVE",
    "SELLER_INN",
    "SELLER_OGRNIP",
    "SELLER_ADDRESS",
    "SELLER_EMAIL",
    "SELLER_ACCOUNT",
    "SELLER_BANK",
    "SELLER_BIK",
    "SELLER_CORR_ACCOUNT",
)

PLACEHOLDER = re.compile(r"\{\{([A-Z_]+)\}\}")


def find(slug: str) -> Document | None:
    """Документ по адресу. Неизвестный адрес это None, а не исключение."""
    needle = str(slug or "").strip().lower()
    for item in DOCUMENTS:
        if item.slug == needle:
            return item
    return None


@functools.lru_cache(maxsize=None)
def source(slug: str) -> str:
    """Текст документа как он лежит в файле, с подстановками.

    Читается один раз на запуск: файлы свои, маленькие и меняются только
    вместе с кодом.
    """
    document = find(slug)
    if document is None:
        raise KeyError(slug)
    return (FOLDER / document.file).read_text(encoding="utf-8")


def used_fields(text: str) -> tuple[str, ...]:
    """Какие подстановки встречаются в тексте, по порядку и без повторов."""
    seen: list[str] = []
    for name in PLACEHOLDER.findall(text):
        if name not in seen:
            seen.append(name)
    return tuple(seen)


def missing(slug: str) -> tuple[str, ...]:
    """Каких значений не хватает, чтобы отдать документ целиком."""
    text = source(slug)
    return tuple(name for name in used_fields(text) if not config.env(name))


def fill(text: str) -> str:
    """Подставляет значения из окружения.

    Незнакомая подстановка остаётся как есть: это наша опечатка в документе,
    и показать её заметно лучше, чем молча стереть кусок предложения.
    """

    def swap(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in FIELDS:
            logger.warning("в документе подстановка %s, которой нет в списке", name)
            return match.group(0)
        return config.env(name) or match.group(0)

    return PLACEHOLDER.sub(swap, text)


# ----------------------------------------------------------------- разметка


def _href(url: str) -> str:
    """Пропускает только свои относительные адреса и http(s).

    Тексты наши, но ссылка это единственное место, где разметка документа
    превращается в поведение страницы, и проверить её дешевле, чем однажды
    не заметить `javascript:` в скопированном абзаце.

    Адрес с двух слешей (`//чужой-сайт`) отбрасывается вместе с чужими
    схемами: выглядит он как свой, а ведёт наружу.

    Экранируются только кавычки. Угловые скобки и амперсанд к этому моменту
    уже экранированы в `_inline`, и второй раз превратили бы `&` в `&amp;amp;`.
    """
    clean = url.strip()
    if clean.startswith("//"):
        return ""
    if clean.startswith("/") or clean.startswith("http://") or clean.startswith("https://"):
        return clean.replace('"', "&quot;").replace("'", "&#39;")
    return ""


def _inline(text: str) -> str:
    """Жирное, код и ссылки внутри строки. Сначала экранирование, потом теги."""
    out = html.escape(text, quote=False)
    out = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", out)
    out = re.sub(r"`([^`]+)`", r"<code>\1</code>", out)

    def link(match: re.Match[str]) -> str:
        body, url = match.group(1), _href(match.group(2))
        return f'<a href="{url}">{body}</a>' if url else body

    return re.sub(r"\[([^\]]+)\]\(([^)]+)\)", link, out)


def _blocks(source_text: str) -> list[list[str]]:
    """Делит текст на блоки по пустым строкам, заголовки отдельным блоком."""
    blocks: list[list[str]] = []
    current: list[str] = []
    for raw in source_text.splitlines():
        line = raw.rstrip()
        if not line.strip():
            if current:
                blocks.append(current)
                current = []
            continue
        if line.startswith("#"):
            if current:
                blocks.append(current)
                current = []
            blocks.append([line])
            continue
        current.append(line)
    if current:
        blocks.append(current)
    return blocks


def to_html(source_text: str) -> str:
    """Разметка документа в HTML. Незнакомое показывается текстом."""
    parts: list[str] = []
    for block in _blocks(source_text):
        first = block[0]
        if first.startswith("#"):
            level = min(len(first) - len(first.lstrip("#")), 6)
            parts.append(f"<h{level}>{_inline(first.lstrip('#').strip())}</h{level}>")
            continue
        if len(block) == 1 and set(first.strip()) == {"-"} and len(first.strip()) >= 3:
            parts.append("<hr>")
            continue
        if first.startswith("- "):
            # Строка, не начинающаяся с дефиса, это продолжение предыдущего
            # пункта: текст документа перенесён по ширине, и длинный пункт
            # занимает две строки. Без этого весь список слипался в абзац с
            # дефисами внутри.
            items: list[str] = []
            for line in block:
                if line.startswith("- "):
                    items.append(line[2:].strip())
                else:
                    items[-1] = f"{items[-1]} {line.strip()}"
            parts.append("<ul>" + "".join(f"<li>{_inline(one)}</li>" for one in items) + "</ul>")
            continue
        if first.startswith(">"):
            text = " ".join(line.lstrip(">").strip() for line in block)
            parts.append(f"<blockquote>{_inline(text)}</blockquote>")
            continue
        if any(line.startswith("|") for line in block):
            # Таблиц в документах нет, и перевод их не знает. Показываем
            # текстом и говорим об этом в журнал: потерянная таблица в
            # документе была бы хуже некрасивой.
            logger.warning("в документе встретилась таблица, она показана текстом")
        parts.append(f"<p>{_inline(' '.join(block))}</p>")
    return "\n".join(parts)


# ------------------------------------------------------------------ страница

# Оформление простое и своё: ни одного внешнего файла и ни одного шрифта со
# стороны. Документ должен открываться там, где половина интернета не
# открывается, поэтому зависеть он не должен ни от кого.
STYLE = """
:root { color-scheme: light dark; }
body {
  margin: 0 auto; padding: 24px 16px 48px; max-width: 42rem;
  font: 17px/1.6 -apple-system, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
  color: #1a1a1a; background: #fff;
}
h1 { font-size: 1.6rem; line-height: 1.25; margin: 0 0 1.2rem; }
h2 { font-size: 1.25rem; margin: 2rem 0 0.6rem; }
h3, h4 { font-size: 1.05rem; margin: 1.5rem 0 0.4rem; }
p, li { margin: 0.6rem 0; }
ul { padding-left: 1.3rem; }
blockquote {
  margin: 1rem 0; padding: 0.6rem 1rem; border-left: 3px solid #d0d0d0;
  background: #f6f6f6; border-radius: 0 6px 6px 0;
}
code { font-size: 0.95em; background: #f0f0f0; padding: 0.1em 0.3em; border-radius: 4px; }
a { color: #0a58ca; }
footer { margin-top: 3rem; padding-top: 1rem; border-top: 1px solid #e3e3e3; font-size: 0.95rem; }
@media (prefers-color-scheme: dark) {
  body { color: #e8e8e8; background: #17181a; }
  blockquote { background: #202225; border-left-color: #3a3d42; }
  code { background: #202225; }
  a { color: #7ab0ff; }
  footer { border-top-color: #2c2e33; }
}
"""

# Поисковикам страница не нужна: документ находят по ссылке из бота, с
# платёжной страницы и по прямому адресу, а закон требует доступности, а не
# индексации. В тексте стоит адрес предпринимателя, у ИП обычно домашний, и
# попадать ему в поисковую выдачу незачем.
SHELL = """<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>{title}</title>
<style>{style}</style>
</head>
<body>
{body}
{footer}
</body>
</html>
"""

FOOTER = f'<footer><a href="{BASE}">Все документы оператора</a></footer>'
INDEX_FOOTER = "<footer>Вопросы по документам: {email}</footer>"

NOT_READY = (
    "Документ временно недоступен: у сервиса не заданы реквизиты оператора. "
    "Напишите нам, и мы пришлём документ."
)


def page(slug: str) -> str | None:
    """Готовая страница документа. Неизвестный адрес это None."""
    document = find(slug)
    if document is None:
        return None
    body = to_html(fill(source(slug)))
    return SHELL.format(
        title=document.title, style=STYLE, body=body, footer=FOOTER
    )


def index() -> str:
    """Список документов. Он же корень `/docs`."""
    rows = []
    for item in DOCUMENTS:
        rows.append(
            f'<li><a href="{BASE}/{item.slug}">{html.escape(item.title)}</a>'
            f"<br>{html.escape(item.about)}</li>"
        )
    email = config.env("SELLER_EMAIL")
    footer = INDEX_FOOTER.format(email=html.escape(email)) if email else ""
    body = (
        "<h1>Документы</h1>"
        "<p>Документы индивидуального предпринимателя, который ведёт эти "
        "сервисы. Действующая редакция всегда здесь.</p>"
        f"<ul>{''.join(rows)}</ul>"
    )
    return SHELL.format(title="Документы", style=STYLE, body=body, footer=footer)


def not_ready_page() -> str:
    """Страница на случай незаданных реквизитов. Без подробностей для чужого."""
    return SHELL.format(
        title="Документ недоступен",
        style=STYLE,
        body=f"<h1>Документ недоступен</h1><p>{NOT_READY}</p>",
        footer=FOOTER,
    )
