"""Документы оператора: подстановки, разметка и отдача по HTTP.

Проверяется не «похожа ли страница на документ», а свойства, из-за которых
документ мог бы навредить: реквизиты в публичном репозитории, пустое место
вместо имени оператора, мёртвая ссылка внутри текста и показ незнакомой
разметки.

Сторож реквизитов нарочно не знает ни одного настоящего значения: иначе он
сам принёс бы их в публичный репозиторий, то есть ровно ту беду, от которой
стоит. Он сравнивает файлы с тем, что лежит в окружении, и проверяет общие
правила: длинных номеров и чужих адресов почты в документах быть не должно.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from core import config, legal

ZNACHENIYA = {
    "SELLER_FIO": "Иванова Мария Петровна",
    "SELLER_NAME_DATIVE": "Ивановой Марии Петровне",
    "SELLER_INN": "000000000000",
    "SELLER_OGRNIP": "000000000000000",
    "SELLER_ADDRESS": "123456, г. Тестовый, ул. Примерная, д. 1",
    "SELLER_EMAIL": "pochta@example.com",
    "SELLER_ACCOUNT": "00000000000000000000",
    "SELLER_BANK": "Тестовый банк",
    "SELLER_BIK": "000000000",
    "SELLER_CORR_ACCOUNT": "00000000000000000000",
}

# Номера, которые в документах стоят законно: это идентификаторы тех, кому
# оператор передаёт данные, и названы они по требованию закона. Реквизиты
# самого оператора в этот список попасть не могут, им место в переменных.
CHUZHIE_NOMERA = {
    "1215156909",  # ООО «Продамус», платёжный сервис
    "1111215003460",  # ОГРН ООО «Продамус»
    "318650100029452",  # ИП, который держит хостинг
    "9714058267",  # ООО «МАХ», мессенджер
    "1247700595230",  # ОГРН ООО «МАХ»
}


@pytest.fixture
def rekvizity(monkeypatch):
    for key, value in ZNACHENIYA.items():
        monkeypatch.setenv(key, value)


# --- сами файлы --------------------------------------------------------------


def test_every_document_has_its_file():
    for item in legal.DOCUMENTS:
        assert (legal.FOLDER / item.file).exists(), f"нет файла у {item.slug}"
        assert legal.source(item.slug).strip(), f"пустой документ {item.slug}"


def nastoyashchie_znacheniya() -> dict[str, str]:
    """Реквизиты, как они заданы у разработчика: окружение и файл `.env`.

    Файл читается нарочно: pytest его не загружает, и сторож, смотрящий
    только в окружение, молчал бы ровно там, где документы и готовятся.
    """
    found = {name: config.env(name) for name in legal.FIELDS}
    env_file = Path(__file__).resolve().parent.parent / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key, value = key.strip(), value.strip().strip("'\"")
            if key in legal.FIELDS and value and not found.get(key):
                found[key] = value
    return found


def test_what_lies_in_the_environment_is_not_in_the_files():
    """Репозиторий публичный: значение переменной не должно попасть в файл."""
    for name, value in nastoyashchie_znacheniya().items():
        if len(value) < 6:  # короткое значение совпало бы со словом из текста
            continue
        for item in legal.DOCUMENTS:
            assert value not in legal.source(item.slug), (
                f"{item.file}: в репозитории лежит значение {name}"
            )


def test_long_numbers_belong_to_counterparties_only():
    """Длинный номер в документе это реквизит, и своих тут быть не может."""
    for item in legal.DOCUMENTS:
        for number in re.findall(r"\b\d{9,20}\b", legal.source(item.slug)):
            assert number in CHUZHIE_NOMERA, f"{item.file}: номер {number}"


def test_the_only_addresses_are_placeholders():
    """Почта оператора подставляется, а не вписывается в текст."""
    for item in legal.DOCUMENTS:
        text = legal.source(item.slug)
        for adres in re.findall(r"[\w.+-]+@[\w-]+\.[\w.]+", text):
            pytest.fail(f"{item.file}: адрес почты {adres} вписан прямо в текст")


def test_documents_do_not_point_at_the_blocked_site():
    """Прежнее место публикации из России не открывается: ссылок на него нет."""
    for item in legal.DOCUMENTS:
        assert "telegra.ph" not in legal.source(item.slug), item.file


def test_links_inside_documents_lead_to_existing_documents():
    """Относительная ссылка на документ обязана вести на живой адрес."""
    izvestnye = {f"{legal.BASE}/{one.slug}" for one in legal.DOCUMENTS}
    for item in legal.DOCUMENTS:
        for url in re.findall(r"\]\((/[^)]*)\)", legal.source(item.slug)):
            assert url in izvestnye, f"{item.file}: ссылка {url} ведёт в никуда"


def test_all_placeholders_are_known():
    """Опечатка в имени подстановки оставила бы в документе фигурные скобки."""
    for item in legal.DOCUMENTS:
        for name in legal.used_fields(legal.source(item.slug)):
            assert name in legal.FIELDS, f"{item.file}: неизвестная подстановка {name}"


def test_the_bank_form_of_the_name_is_not_used_in_documents():
    """`SELLER_NAME` это получатель платежа, как его держит банк.

    Там заглавные буквы и слово «индивидуальный предприниматель» внутри: в
    счёте так и надо, иначе платёж не дойдёт, а в документе выходит
    «индивидуальный предприниматель ИНДИВИДУАЛЬНЫЙ ПРЕДПРИНИМАТЕЛЬ ИВАНОВА
    МАРИЯ ПЕТРОВНА». Один раз мы это уже опубликовали.
    """
    assert "SELLER_NAME" not in legal.FIELDS
    for item in legal.DOCUMENTS:
        assert "{{SELLER_NAME}}" not in legal.source(item.slug), item.file


def test_each_document_names_the_operator():
    """Документ без названного оператора ничего не значит."""
    for item in legal.DOCUMENTS:
        text = legal.source(item.slug)
        imena = legal.used_fields(text)
        assert "SELLER_FIO" in imena or "SELLER_NAME_DATIVE" in imena, item.file


MAX_DOKUMENTY = [one for one in legal.DOCUMENTS if one.slug.endswith("-max")]


def test_max_documents_are_about_max(rekvizity):
    """Документы бота в MAX не должны вести человека в Telegram и обратно."""
    assert len(MAX_DOKUMENTY) == 4
    for item in MAX_DOKUMENTY:
        html = legal.page(item.slug)
        adres = f"https://max.ru/id{ZNACHENIYA['SELLER_INN']}_bot"
        assert f'href="{adres}"' in html, item.file
        assert "{{" not in html, item.file
        assert "@sytyminus_bot" not in html, item.file
        telegram = [s for s in legal.source(item.slug).splitlines() if "Telegram" in s]
        # Единственное законное упоминание: оплата в Telegram идёт отдельно.
        assert len(telegram) == (1 if item.slug.startswith("oferta") else 0), item.file


# --- подстановка -------------------------------------------------------------


def test_details_are_substituted(rekvizity):
    text = legal.fill(legal.source("politika"))

    assert ZNACHENIYA["SELLER_FIO"] in text
    assert "{{" not in text


def test_a_missing_detail_is_named(monkeypatch):
    monkeypatch.setenv("SELLER_FIO", ZNACHENIYA["SELLER_FIO"])
    monkeypatch.delenv("SELLER_INN", raising=False)

    nedostayot = legal.missing("politika")

    assert "SELLER_INN" in nedostayot
    assert "SELLER_FIO" not in nedostayot


def test_an_empty_detail_leaves_the_placeholder_visible(monkeypatch):
    """Пустое место вместо ИНН хуже видимой подстановки: беда должна быть видна."""
    monkeypatch.delenv("SELLER_INN", raising=False)

    assert legal.fill("ИНН {{SELLER_INN}}.") == "ИНН {{SELLER_INN}}."


def test_an_unknown_name_is_left_alone():
    assert legal.fill("{{ЧЕГОНЕТ}}") == "{{ЧЕГОНЕТ}}"


# --- разметка ----------------------------------------------------------------


def test_headings_lists_quotes_and_links():
    html = legal.to_html(
        "# Заголовок\n\n"
        "Абзац из двух\nстрок.\n\n"
        "- первый\n- второй\n\n"
        "> цитата\n\n"
        "**жирное** и [ссылка](/docs/politika)\n"
    )

    assert "<h1>Заголовок</h1>" in html
    assert "<p>Абзац из двух строк.</p>" in html
    assert "<ul><li>первый</li><li>второй</li></ul>" in html
    assert "<blockquote>цитата</blockquote>" in html
    assert "<strong>жирное</strong>" in html
    assert '<a href="/docs/politika">ссылка</a>' in html


def test_a_wrapped_list_item_stays_one_item():
    """Длинный пункт переносится по ширине, и список не должен рассыпаться."""
    html = legal.to_html("- первый пункт\n  с переносом\n- второй")

    assert "<ul><li>первый пункт с переносом</li><li>второй</li></ul>" == html


def test_every_list_in_the_documents_renders_as_a_list():
    """В политике такие переносы есть, и однажды они уже всё сломали."""
    for item in legal.DOCUMENTS:
        html = legal.to_html(legal.source(item.slug))
        for kusok in html.split("<p>")[1:]:
            abzac = kusok.split("</p>")[0]
            assert not abzac.lstrip().startswith("- "), (
                f"{item.file}: список показан абзацем: {abzac[:60]}"
            )


def test_a_separator_becomes_a_line_not_three_dashes():
    assert "<hr>" in legal.to_html("Абзац\n\n---\n\nДругой абзац")
    # Список при этом остаётся списком: у его строк после дефиса есть текст.
    assert "<hr>" not in legal.to_html("- первый\n- второй")


def test_html_in_the_text_is_escaped():
    html = legal.to_html("Текст с <script>alert(1)</script> внутри")

    assert "<script>" not in html
    assert "&lt;script&gt;" in html


def test_a_dangerous_link_loses_its_href():
    html = legal.to_html("[нажми](javascript:alert(1))")

    assert "javascript" not in html
    assert "нажми" in html


def test_an_unknown_construct_is_shown_as_text_not_dropped():
    """Таблиц перевод не знает, но терять строки документа нельзя."""
    html = legal.to_html("| один | два |")

    assert "один" in html and "два" in html


# --- страница ----------------------------------------------------------------


def test_page_is_a_whole_document(rekvizity):
    html = legal.page("politika")

    assert html.startswith("<!DOCTYPE html>")
    assert "<title>Политика обработки персональных данных</title>" in html
    assert ZNACHENIYA["SELLER_EMAIL"] in html
    assert "<script" not in html


def test_the_page_asks_nothing_from_the_outside(rekvizity):
    """Документ должен открываться там, где половина интернета не открывается."""
    html = legal.page("politika")

    for tag in ("<script", "<link", "<img", "@import", "url("):
        assert tag not in html, f"страница тянет чужое: {tag}"


def test_a_link_to_another_site_without_a_scheme_is_dropped():
    """`//чужой-сайт` выглядит своим адресом, а ведёт наружу."""
    html = legal.to_html("[нажми](//example.com/a)")

    assert "example.com" not in html
    assert "нажми" in html


def test_an_address_with_a_query_is_not_escaped_twice():
    html = legal.to_html("[тут](https://example.com/a?x=1&y=2)")

    assert "x=1&amp;y=2" in html
    assert "amp;amp;" not in html


def test_a_quote_cannot_break_out_of_the_address():
    html = legal.to_html('[тут](/a" onmouseover=alert(1) x="b)')

    assert "onmouseover=alert(1)" not in html.split(">")[0]
    assert "&quot;" in html


def test_the_page_is_not_for_search_engines(rekvizity):
    """В документе стоит адрес предпринимателя, у ИП обычно домашний."""
    assert 'content="noindex"' in legal.page("politika")


def test_an_unknown_document_is_none():
    assert legal.page("нетакого") is None
    assert legal.find("нетакого") is None


def test_the_index_lists_every_document():
    html = legal.index()

    for item in legal.DOCUMENTS:
        assert f'href="{legal.BASE}/{item.slug}"' in html
        assert item.title in html


# --- отдача по HTTP ----------------------------------------------------------


def _klient(db_path):
    from aiohttp.test_utils import TestClient, TestServer

    from bot import webserver

    webserver._said_about.clear()
    return TestClient(TestServer(webserver.make_app(None, db_path)))


@pytest.mark.asyncio
async def test_documents_are_served(db_path, rekvizity):
    async with _klient(db_path) as klient:
        spisok = await klient.get(legal.BASE)
        assert spisok.status == 200
        assert "Политика" in await spisok.text()

        stranica = await klient.get(f"{legal.BASE}/politika")
        assert stranica.status == 200
        assert stranica.content_type == "text/html"
        assert ZNACHENIYA["SELLER_INN"] in await stranica.text()


@pytest.mark.asyncio
async def test_a_trailing_slash_works_too(db_path, rekvizity):
    async with _klient(db_path) as klient:
        assert (await klient.get(f"{legal.BASE}/")).status == 200


@pytest.mark.asyncio
async def test_an_unknown_document_is_404(db_path, rekvizity):
    async with _klient(db_path) as klient:
        assert (await klient.get(f"{legal.BASE}/нетакого")).status == 404


@pytest.mark.asyncio
async def test_nothing_else_is_served(db_path, rekvizity):
    """Обещание сервера не изменилось: всё остальное получает отказ.

    Адрес оплаты отвечает на GET отказом 405, а не 404: путь существует, но
    уведомление приходит только POST'ом. Браузеру от этого не легче, а нам
    важно, что страницы там нет.
    """
    async with _klient(db_path) as klient:
        assert (await klient.get("/")).status == 404
        assert (await klient.get("/docs/politika/lishnee")).status == 404
        assert (await klient.get("/pay/webhook")).status == 405


@pytest.mark.asyncio
async def test_without_details_the_document_is_not_served(db_path, monkeypatch):
    """Политика без названного оператора это не политика."""
    for key in legal.FIELDS:
        monkeypatch.delenv(key, raising=False)

    async with _klient(db_path) as klient:
        otvet = await klient.get(f"{legal.BASE}/politika")

        assert otvet.status == 503
        text = await otvet.text()
        assert "{{" not in text, "подстановки чужому не показываются"
        assert "SELLER_" not in text, "имена переменных чужому не показываются"
