# Ozon Seller API.
# ВАЖНО: сверить с актуальной документацией перед использованием —
# https://docs.ozon.ru/api/seller/ (эндпоинты периодически меняются).
#
# /v1/analytics/data оказался недоступен на реальном аккаунте — стабильно
# отдавал 429 "rate limit exceeded" даже на самый первый запрос со свежим
# ключом (проверено curl'ом в обход платы). Похоже, метод требует Ozon
# Premium/Premium Plus. Поэтому считаем продажи сами — по спискам
# отправлений FBS и FBO за сегодня (оба метода не требуют Premium),
# суммируя оба канала. Схемы полей сверены с реальной Go-библиотекой
# github.com/diphantxm/ozon-api-client (ozon/fbs.go, ozon/fbo.go).
#
# "Заказы" здесь — количество отправлений (posting) за день, не сумма
# количества товаров в них (иначе не совпадало бы по смыслу с тем, как
# считает Wildberries-клиент). "Выручка" — валовая сумма (что заплатил
# покупатель), без вычета комиссии Ozon и логистики.

from marketplaces.base import MarketplaceClient, MarketplaceError
import time

from utils.http import request_json
from utils.time_sync import today_local_bounds, today_utc_bounds_z

# /v4/posting/fbs/list вместо v3 с 2026-10-19: /v3/posting/fbs/list часами
# отдавал HTTP 429 "rate limit per second" с `retry-after: 0` и
# `ratelimit-remaining: 0` (сбой на стороне Ozon — тот же сценарий, что в
# pyMarketPlan был у /v2/posting/fbo/list), а v4 в то же время отвечал 200 с
# `ratelimit-remaining: 49`. Контракт v4 проверен живыми запросами: тело ответа
# БЕЗ обёртки "result" ({"has_next", "cursor", "postings"}), пагинация через
# cursor, limit максимум 100, price — вложенный объект {"amount", "currency"}
# (как у FBO v3, см. _sum_postings), фильтр по "status" в теле игнорируется
# (вернулся delivered при status=awaiting_packaging) — статус проверяем сами.
FBS_URL = "https://api-seller.ozon.ru/v4/posting/fbs/list"
FBS_LIST_LIMIT = 100
FBS_MAX_PAGES = 5
# /v2/posting/fbo/list стабильно отдавал HTTP 429 "rate limit per second" на
# этом аккаунте много часов подряд, включая одиночные запросы с интервалом
# в несколько минут (не похоже на настоящий троттлинг по частоте) — завели
# тикет в поддержку Ozon, порекомендовали перейти на /v3/posting/fbo/list.
# Проверено вручную curl'ом в обход платы (реальный Client-Id/Api-Key,
# 2026-09-11): v3 отвечает 200 с реальными данными, пока v2 в это же время
# по-прежнему 429. У v3 другой контракт, оба момента учтены ниже:
#  - лимit максимум 100 за раз (валидатор v3 прямо ругается на 1000:
#    "invalid PostingFboListRequest.Limit: value must be inside range
#    (0, 100]"), у v2 было до 1000.
#  - тело ответа БЕЗ обёртки "result" — сразу {"has_next", "cursor",
#    "postings"} в корне, не {"result": [...]} как у v2.
#  - "products[].price" — не плоское число (как у FBS), а вложенный объект
#    {"amount": "1050", "currency": "RUB"} — учтено в _sum_postings.
FBO_URL = "https://api-seller.ozon.ru/v3/posting/fbo/list"
FBO_LIST_LIMIT = 100
CANCELLED_STATUS = "cancelled"
# Баланс счёта продавца — раздел «Финансы → Баланс» личного кабинета.
# Официальный метод из docs.ozon.ru/api/seller/ (категория BetaMethod,
# обсуждение: https://dev.ozon.ru/community/1732-Novyi-metod-polucheniia-dannykh-po-balansu/).
# Тело запроса — период date_from/date_to в формате YYYY-MM-DD (максимум
# 30 дней между датами); баланс «сейчас» — total.closing_balance («баланс
# на конец периода») на конец периода, оканчивающегося сегодня. Тело ответа
# БЕЗ обёртки "result" — корневой объект {"cashflows": ..., "total": ...}
# (сверено со схемой OpenAPI v1GetFinanceBalanceV1Response).
BALANCE_URL = "https://api-seller.ozon.ru/v1/finance/balance"
# Статусы FBS-отправления, при которых продавец ЕЩЁ должен его физически
# собрать — используется только для счётчика напоминания "Собрать FBS"
# (см. "fbs_orders" в fetch_daily_stats), не для orders/revenue (там считаем
# ВСЕ несортированные заказы, включая уже собранные и отправленные).
# "awaiting_packaging" — официальное имя статуса по документации Ozon
# (https://docs.ozon.ru/api/seller/, раздел posting.status): "ожидает
# сборки". После сборки статус переходит в "awaiting_deliver" (упаковано,
# ждёт передачи в доставку) — с этого момента продавцу по этому
# отправлению уже физически нечего делать, поэтому дальше в список не
# входит. ВАЖНО: сверить с актуальной документацией, если Ozon когда-нибудь
# переименует статусы.
PENDING_FBS_STATUS = "awaiting_packaging"
# TODO: если в день будет больше 1000 отправлений по FBS или больше
# FBO_LIST_LIMIT (100) по FBO — понадобится пагинация. У FBS она через
# offset (см. _fetch_fbs), у FBO v3 — ЧЕРЕЗ CURSOR (data["has_next"]/
# data["cursor"]), не offset (offset в теле запроса v3, похоже, просто
# игнорируется дальше первой страницы — не проверяли на практике, страниц
# больше одной пока не бывало). Для одного продавца с небольшим
# ассортиментом такое маловероятно, оставлено как есть.

# Последние успешно полученные данные ПО КАЖДОМУ КАНАЛУ отдельно (FBS/FBO),
# на магазин (ключ — settings["key"], например "ozon-1" — на случай
# нескольких магазинов Ozon). У FBS кортеж (count, revenue, pending) — у
# FBO просто (count, revenue), см. _fetch_fbo: понятия "ещё не собран" для
# FBO не существует, заказ и так уже на складе Ozon. Модульный уровень, не
# атрибут
# OzonClient — build_enabled_clients() создаёт новый инстанс клиента на
# КАЖДЫЙ цикл опроса (см. marketplaces/registry.py), инстанс не переживает
# между опросами, а этот кэш должен.
#
# Нужен, потому что FBS и FBO — это два НЕЗАВИСИМЫХ HTTP-запроса, и один
# может сломаться, пока другой прекрасно работает (HW-подтверждено: Ozon
# реально отдавал 429 стабильно на /v2/posting/fbo/list несколько минут,
# пока /v3/posting/fbs/list на то же время отвечал нормально). Раньше
# fetch_daily_stats() был "всё или ничего" — сбой ЛЮБОГО из двух вызовов
# ронял исключение ДО return, и уже полученные данные рабочего канала
# просто выбрасывались, а не только сломанного. Теперь при сбое ОДНОГО
# канала берём последнее успешное значение ИМЕННО ЭТОГО канала (не 0) —
# рабочий канал при этом остаётся полностью свежим.
_last_good_fbs = {}
_last_good_fbo = {}
# ...и Balance — третий НЕЗАВИСИМЫЙ запрос цикла: при его сбое (метод в
# статусе Beta, лимиты у Ozon бывают капризными) строка баланса на экране
# не гаснет, а показывает последнее успешное значение — тот же принцип,
# что у FBS/FBO выше. None, если успешных значений ещё не было.
_last_good_balance = {}

# Валидация балансовой тождественности (см. _fetch_balance): closing_balance
# обязан равняться opening_balance + accrued + payments (payments бывают
# отрицательными — вывод средств). В реальных данных Ozon это тождество
# держится точно до копейки изо дня в день, НО на границе суток (пока
# Ozon доводит операции предыдущего дня) метод временно отдаёт
# рассогласованный closing_balance — HW-наблюдение 2026-12-19: монитор
# показал 35004.54, тогда как opening/accrued/payments того же ответа и
# кабинет Ozon давали 32673.34. Такой переход на экран не показываем:
# бросаем MarketplaceError, и fetch_daily_stats подставляет последнее
# успешное значение (см. except ниже). Допуск 1 ₽ — поля округлены до
# копеек, накопленная погрешность заведомо меньше.
_BALANCE_IDENTITY_TOLERANCE = 1.0
# Если тождество не сходится у одного магазина подряд _BALANCE_BAD_STREAK_LIMIT
# раз (при опросе раз в 5 мин — час), перестаём валидировать и принимаем
# значение как есть: упорное расхождение (баг Ozon или unexpected структура
# ответа) не должно навечно замораживать строку баланса на вчерашней цифре.
# Сбрасывается при первом же согласованном ответе.
_BALANCE_BAD_STREAK_LIMIT = 12
_balance_bad_streak = {}


def _balance_money(obj):
    """{value, currency_code} -> float; None, если поля нет или value не число."""
    if not isinstance(obj, dict):
        return None
    try:
        return float(obj.get("value", 0))
    except (TypeError, ValueError):
        return None


# Лимит Ozon "request rate limit per second" (HTTP 429) прилетает даже при
# спокойном опросе: пул лимита общий со всеми, кто ходит с тем же ключом (другие
# программы, личный кабинет), а мы делаем 3 запроса подряд за цикл. Как в
# pyMarketPlan (supply_planner._post): на 429 ждём Retry-After (если Ozon
# прислал; иначе 1 с) + 0,2 с и повторяем тот же запрос, а не бросаем канал
# до следующего цикла. На плате ожидание блокирующее, поэтому потолок
# паузы 3 с и не больше двух повторов (худший случай ~6 с на запрос — в
# пределах watchdog), плюс короткая пауза между запросами цикла.
_RATE_LIMIT_RETRIES = 2
_RATE_LIMIT_MAX_WAIT_SEC = 3.0
_BETWEEN_REQUESTS_MS = 300


def _post_json(url, headers, body):
    for attempt in range(_RATE_LIMIT_RETRIES + 1):
        try:
            return request_json("POST", url, headers=headers, json_body=body)
        except MarketplaceError as exc:
            if "HTTP 429" not in str(exc) or attempt >= _RATE_LIMIT_RETRIES:
                raise
            wait = exc.retry_after_sec if exc.retry_after_sec else 1.0
            wait = min(max(float(wait), 0.5) + 0.2, _RATE_LIMIT_MAX_WAIT_SEC)
            print("ozon: HTTP 429, жду %.1f с и повторяю (%d/%d)" % (wait, attempt + 1, _RATE_LIMIT_RETRIES))
            time.sleep_ms(int(wait * 1000))


def debug_balance_total(client_id, api_key, date_str):
    """Диагностика: запросить /v1/finance/balance за ОДИН день и вернуть
    сырой объект `total` (opening_balance / closing_balance и все поля, что
    отдал Ozon) БЕЗ обработки. Нужен веб-эндпоинту /api/debug/ozon-balance,
    чтобы сравнивать баланс по соседним дням и разбирать расхождения на
    границе суток (почему в начале нового дня сумма "уезжает")."""
    headers = {
        "Client-Id": client_id,
        "Api-Key": api_key,
        "Content-Type": "application/json",
    }
    body = {"date_from": date_str, "date_to": date_str}
    data = _post_json(BALANCE_URL, headers, body)
    total = data.get("total")
    if total is None:
        total = (data.get("result") or {}).get("total")
    return total


def _fetch_fbs_pages(headers, since_iso, to_iso):
    """Все отправления FBS за окно (v4: страницы по FBS_LIST_LIMIT через
    cursor, не больше FBS_MAX_PAGES страниц — до 500 отправлений)."""
    postings = []
    cursor = ""
    for page in range(FBS_MAX_PAGES):
        body = {
            "dir": "ASC",
            "filter": {"since": since_iso, "to": to_iso, "status": ""},
            "limit": FBS_LIST_LIMIT,
            "with": {"financial_data": False},
        }
        if cursor:
            body["cursor"] = cursor
        if page:
            time.sleep_ms(_BETWEEN_REQUESTS_MS)
        data = _post_json(FBS_URL, headers, body)
        postings.extend(data.get("postings", []))
        cursor = data.get("cursor") or ""
        if not data.get("has_next") or not cursor:
            break
    return postings

class OzonClient(MarketplaceClient):
    id = "ozon"
    name = "Ozon"
    short_label = "Oz"
    required_fields = ("client_id", "api_key")

    def fetch_daily_stats(self):
        headers = {
            "Client-Id": self.settings["client_id"],
            "Api-Key": self.settings["api_key"],
            "Content-Type": "application/json",
        }

        pending_error = None
        try:
            fbs_count, fbs_revenue, fbs_pending, pending_error = self._fetch_fbs(headers)
            _last_good_fbs[self.key] = (fbs_count, fbs_revenue, fbs_pending)
            fbs_error = None
        except MarketplaceError as exc:
            fbs_count, fbs_revenue, fbs_pending = _last_good_fbs.get(self.key, (0, 0.0, 0))
            fbs_error = exc

        try:
            fbo_count, fbo_revenue = self._fetch_fbo(headers)
            _last_good_fbo[self.key] = (fbo_count, fbo_revenue)
            fbo_error = None
        except MarketplaceError as exc:
            fbo_count, fbo_revenue = _last_good_fbo.get(self.key, (0, 0.0))
            fbo_error = exc

        if fbs_error is not None and fbo_error is not None:
            # Оба канала упали В ЭТОМ цикле — сообщить об ошибке целиком и
            # отдать разбираться дальше (см. stats_engine.poll_once —
            # у него есть свой, отдельный откат на last_good ВСЕГО
            # магазина, этого достаточно, не дублируем ту же подстраховку
            # тут ещё раз на уровне канала).
            raise MarketplaceError("FBS: %s; FBO: %s" % (fbs_error, fbo_error))

        # Баланс — ТРЕТИЙ независимый запрос (см. _fetch_balance): его сбой
        # не должен ни ронять опрос, ни обнулять строку на экране — при
        # ошибке берём последнее успешное значение (None, если его ещё не
        # было, тогда stats_engine скроет строку), а причину показываем в
        # partial_error — как у FBS/FBO выше.
        try:
            balance = self._fetch_balance(headers)
            _last_good_balance[self.key] = balance
            balance_error = None
        except MarketplaceError as exc:
            balance = _last_good_balance.get(self.key)
            balance_error = exc

        result = {
            "orders": fbs_count + fbo_count,
            "revenue": fbs_revenue + fbo_revenue,
            # ВАЖНО: это НЕ "все FBS-заказы за сегодня" (тот count уже учтён
            # в orders/revenue выше) — а только те, что ещё в статусе
            # PENDING_FBS_STATUSES, то есть продавцу ещё физически нужно их
            # собрать. Раньше тут был общий fbs_count, и напоминание
            # "Собрать FBS" на экране (см. StatsEngine._redraw,
            # www/index.html) не гасло весь день даже после того, как заказ
            # реально собрали и отправили — HW-подтверждено пользователем
            # (собрал и отправил, в личном кабинете 0 висящих, а на экране
            # надпись осталась). Тем же полем играется звук на новый
            # FBS-заказ (см. StatsEngine.poll_once) — рост НЕсобранных при
            # опросе работает для этого ничуть не хуже роста общего count.
            # FBO тут нет вообще — эти заказы уже на складе Ozon, продавцу
            # физически нечего "собирать". WB/Yandex такого разделения не
            # имеют (их API не различает FBS/FBO) — у них этого поля в
            # возвращаемом словаре просто нет, stats_engine трактует
            # отсутствие как 0.
            "fbs_orders": fbs_pending,
        }
        # Баланса может вообще не быть (первый опрос, запрос упал, кэма ещё
        # нет) — тогда ключа в словаре НЕТ (не 0!): stats_engine по
        # отсутствию ключа решает, рисовать ли строку баланса на экране.
        if balance is not None:
            result["balance"] = balance
        if (
            fbs_error is not None
            or fbo_error is not None
            or pending_error is not None
            or balance_error is not None
        ):
            # Ровно ОДИН канал упал (оба сразу — см. raise выше) — это уже
            # не "всё в порядке", хоть и не повод отбрасывать данные
            # рабочего канала (см. комментарий у _last_good_fbs/_last_good_fbo
            # выше). Раньше такой частичный сбой был вообще не виден в
            # веб-интерфейсе: fetch_daily_stats() просто возвращал числа как
            # ни в чём не бывало, а stats_engine.poll_once() пишет в
            # per_marketplace[...]["error"] только когда сюда прилетает
            # исключение (см. except MarketplaceError). Пользователь видел
            # "1 заказ" без единого намёка, что часть данных на самом деле
            # устаревшая (кэш _last_good_fbo, а не свежий ответ Ozon) —
            # обнаружили это только ручной диагностикой через serial, когда
            # в личном кабинете Ozon заказов было больше, чем на экране.
            # Отдаём эту причину отдельным полем — stats_engine добавляет
            # его в error без отбрасывания уже посчитанных orders/revenue.
            parts = []
            if fbs_error is not None:
                parts.append("FBS: %s" % fbs_error)
            if fbo_error is not None:
                parts.append("FBO: %s" % fbo_error)
            if pending_error is not None:
                parts.append("несобранные заказы: %s" % pending_error)
            if balance_error is not None:
                parts.append("баланс: %s" % balance_error)
            result["partial_error"] = "; ".join(parts)
        return result

    def _fetch_fbs(self, headers):
        # /v3/posting/fbs/list хочет since/to как настоящие UTC-моменты в
        # формате RFC3339 с "Z" на конце.
        since_iso, to_iso = today_utc_bounds_z(
            self.settings.get("timezone_offset_hours", 3),
            self.settings.get("day_offset", 0),
        )
        postings = _fetch_fbs_pages(headers, since_iso, to_iso)
        count, revenue = _sum_postings(postings)
        # Отдельный try/except — сбой ИМЕННО этого (более редкого, более
        # широкого) запроса не должен ронять уже успешно полученные
        # count/revenue выше. И сознательно НЕ откатываемся на последнее
        # успешное значение pending при сбое (в отличие от FBS/FBO целиком
        # ниже, см. fetch_daily_stats) — честный 0 тут меньшее зло, чем
        # риск залипшего реминдера "Собрать FBS", если заказ реально
        # собрали/отменили именно в момент этого сбоя. Подробное
        # объяснение того же решения — см. yandex.py fetch_daily_stats.
        try:
            pending = self._fetch_pending_fbs_count(headers)
            pending_error = None
        except MarketplaceError as exc:
            pending = 0
            pending_error = exc
        return count, revenue, pending, pending_error

    def _fetch_pending_fbs_count(self, headers, lookback_days=7):
        # ОТДЕЛЬНЫЙ запрос за более широкое окно (по умолчанию 7 дней) —
        # именно для счётчика "ещё не собран", НЕ для orders/revenue (те
        # остаются строго за сегодня, см. _fetch_fbs выше). Если ограничить
        # проверку "несобранности" только сегодняшними отправлениями, заказ,
        # оформленный вчера поздно вечером и до сих пор не собранный,
        # перестаёт учитываться ровно в полночь — просто выпадает из
        # диапазона запроса, хотя физически его всё ещё нужно собрать.
        # HW-подтверждено пользователем: заказ на Yandex в 23:56 корректно
        # засветил напоминание, а в 00:00 (новые сутки) оно погасло само,
        # хотя заказ так и остался несобранным — тот же принцип относится и
        # к Ozon. Фильтр по статусу передаём самому Ozon ("status":
        # "awaiting_packaging" вместо "") — сервер сам отдаёт уже
        # отфильтрованное, не нужно тащить все отправления за неделю ради
        # подсчёта.
        since_iso, _ = today_utc_bounds_z(
            self.settings.get("timezone_offset_hours", 3),
            self.settings.get("day_offset", 0) - lookback_days,
        )
        _, to_iso = today_utc_bounds_z(
            self.settings.get("timezone_offset_hours", 3),
            self.settings.get("day_offset", 0),
        )
        time.sleep_ms(_BETWEEN_REQUESTS_MS)
        postings = _fetch_fbs_pages(headers, since_iso, to_iso)
        # v4 не фильтрует по статусу на стороне Ozon — считаем сами
        return sum(1 for p in postings if p.get("status") == PENDING_FBS_STATUS)

    def _fetch_fbo(self, headers):
        # since/to — полноценный google.protobuf.Timestamp (RFC3339 с "Z"),
        # а не просто дата: так хотел ещё v2, и v3 требует то же самое.
        since_iso, to_iso = today_utc_bounds_z(
            self.settings.get("timezone_offset_hours", 3),
            self.settings.get("day_offset", 0),
        )
        body = {
            "filter": {"since": since_iso, "to": to_iso, "status": ""},
            "limit": FBO_LIST_LIMIT,
            "offset": 0,
        }
        time.sleep_ms(_BETWEEN_REQUESTS_MS)
        data = _post_json(FBO_URL, headers, body)
        # v3 отдаёт "postings" сразу в корне, БЕЗ обёртки "result" (та была
        # у v2) — см. комментарий у FBO_URL выше.
        postings = data.get("postings", [])
        return _sum_postings(postings)

    def _fetch_balance(self, headers):
        """Баланс счёта «сейчас» (раздел «Финансы → Баланс» кабинета).

        Метод принимает период date_from/date_to (YYYY-MM-DD, максимум 30
        дней); баланс на КОНЕЦ периода — total.closing_balance. Для «сейчас»
        берём период в один день: date_from == date_to == сегодня (локальные
        сутки, тот же timezone/day_offset, что и у остальных методов).

        Дополнительно сверяем балансовое тождество
        closing == opening + accrued + payments (см. комментарий у
        _BALANCE_IDENTITY_TOLERANCE): на границе суток Ozon временно отдаёт
        рассогласованный closing_balance, и такое значение на экран не
        показываем — бросаем MarketplaceError, fetch_daily_stats подставит
        последнее успешное. Возвращает float (рубли). При валюте, отличной
        от RUB, — значение как есть с предупреждением в консоль: проект
        везде предполагает рубли (выручка/заказы), молча пересчитывать в
        рубли по курсу из воздуха нельзя."""
        _, _, date_str = today_local_bounds(
            self.settings.get("timezone_offset_hours", 3),
            self.settings.get("day_offset", 0),
        )
        body = {"date_from": date_str, "date_to": date_str}
        time.sleep_ms(_BETWEEN_REQUESTS_MS)
        data = _post_json(BALANCE_URL, headers, body)
        # Схема OpenAPI описывает корневой объект {"cashflows", "total"}, но
        # часть методов Ozon исторически оборачивает тело в "result" (см.
        # историю FBO v2 выше) — на всякий случай читаем оба варианта.
        total = data.get("total")
        if total is None:
            total = (data.get("result") or {}).get("total")
        total = total or {}
        closing = total.get("closing_balance") or {}
        currency = closing.get("currency_code", "RUB")
        if currency != "RUB":
            print("ozon: баланс в валюте %s — показываем как есть" % currency)
        try:
            balance = float(closing.get("value", 0))
        except (TypeError, ValueError):
            balance = 0.0

        # Валидация тождества closing == opening + accrued + payments.
        # Валидируем только если все слагаемые реально распарсились — при
        # неожиданной структуре ответа (чего-то нет) сверять не с чем, тогда
        # принимаем значение как раньше, без проверок.
        opening = _balance_money(total.get("opening_balance"))
        accrued = _balance_money(total.get("accrued"))
        payments_raw = total.get("payments") or []
        payments = 0.0
        payments_ok = isinstance(payments_raw, list)
        if payments_ok:
            for p in payments_raw:
                v = _balance_money(p)
                if v is None:
                    payments_ok = False
                    break
                payments += v
        if opening is not None and accrued is not None and payments_ok:
            expected = opening + accrued + payments
            if abs(balance - expected) > _BALANCE_IDENTITY_TOLERANCE:
                streak = _balance_bad_streak.get(self.key, 0) + 1
                _balance_bad_streak[self.key] = streak
                if streak < _BALANCE_BAD_STREAK_LIMIT:
                    raise MarketplaceError(
                        "баланс рассогласован: closing %.2f != opening %.2f + accrued %.2f + payments %.2f"
                        % (balance, opening, accrued, payments)
                    )
                if streak == _BALANCE_BAD_STREAK_LIMIT:
                    print(
                        "ozon: тождество баланса не сходится %d раз подряд — "
                        "больше не валидирую, принимаю как есть (closing %.2f != %.2f)"
                        % (streak, balance, expected)
                    )
            else:
                _balance_bad_streak[self.key] = 0
        return balance


def _sum_postings(postings):
    count = 0
    revenue = 0.0
    for posting in postings:
        if posting.get("status") == CANCELLED_STATUS:
            continue
        count += 1
        for product in posting.get("products", []):
            price_field = product.get("price", 0)
            # FBS (v3) отдаёт price ПЛОСКИМ числом/строкой ("293.0000").
            # FBO (v3) отдаёт вложенный объект {"amount": "1050",
            # "currency": "RUB"} — разные контракты у формально одной и той
            # же версии API, HW-подтверждено сравнением реальных ответов.
            if isinstance(price_field, dict):
                price_field = price_field.get("amount", 0)
            try:
                price = float(price_field)
            except (TypeError, ValueError):
                price = 0.0
            revenue += price * int(product.get("quantity", 1))
    return count, revenue
