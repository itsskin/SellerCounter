# OTA-обновление прошивки — скачивает файлы с GitHub (raw.githubusercontent.com
# и jsDelivr как независимое зеркало того же репозитория), сверяет по sha256
# и заменяет локальные файлы. Ручное — по кнопке в веб-интерфейсе, не в фоне
# само по себе (сломанный релиз на удалённой плате без присмотра — так себе
# идея, особенно на раннем этапе проекта).
#
# Источники нарочно два и независимых друг от друга: raw.githubusercontent.com
# и cdn.jsdelivr.net иногда блокируются российскими провайдерами по отдельности
# (то один, то другой, то оба сразу, ситуация меняется) — если первый не
# ответил, пробуем следующий, а не считаем обновление недоступным сразу.
#
# ota_manifest.json (см. tools/gen_ota_manifest.py) содержит {"version": int,
# "files": {"relative/path.py": "sha256hex", ...}} — генерируется на
# компьютере из содержимого firmware/, коммитится вместе с изменениями кода.
# Версия, которая реально СТОИТ на плате, хранится отдельно в
# /ota_version.txt — не в самом коде (иначе обновлять версию было бы негде
# взять ДО того, как код обновился).
#
# Что НЕ обновляется через OTA (см. gen_ota_manifest.py EXCLUDE_PREFIXES) —
# display/assets/ (свой фон, свои координаты текста — данные пользователя).
# notifications/ наоборот — в манифесте: мелодии из firmware/notifications/
# дефолтные и идут с прошивкой; добавленные пользователем прямо на плате
# файлы OTA не трогает (apply() пишет только файлы манифеста, лишнего не
# удаляет).

import os
import time
import binascii

try:
    import uhashlib as hashlib
except ImportError:
    import hashlib

try:
    import uasyncio as asyncio
except ImportError:
    import asyncio

import sc_http as requests

# Дополнительные источники — собственные серверы (если GitHub недоступен или
# репозиторий закрыт). Серверы самоподписанные: плата доверяет только
# сертификату конкретного сервера из его файла в прошивке (OWN_SERVERS), так
# что подмена сервера по сети не пройдёт. GitHub и jsDelivr проверяются только
# по sha256 из манифеста (как раньше). Новый сервер = строка здесь + его
# сертификат ota_server_N.pem в firmware/ + tools/deploy_update_server.sh.
OWN_SERVERS = (
    ("https://194.76.137.210:8443/", "/ota_server.pem"),
    ("https://83.147.216.82:8443/", "/ota_server_2.pem"),
)

# Третий источник — зеркало на нашем VPS (monik.u-bix.ru, Россия, обычный сертификат
# Let's Encrypt; проверка файлов — по sha256 из манифеста, как у GitHub). Нужен, когда
# GitHub и jsDelivr недоступны; кладётся tools/deploy_vps_mirror.sh при каждом релизе.
OTA_SOURCES = (
    "https://raw.githubusercontent.com/itsskin/SellerCounter/main/firmware/",
    "https://cdn.jsdelivr.net/gh/itsskin/SellerCounter@main/firmware/",
    "https://monik.u-bix.ru/fw/",
) + tuple(url for url, _ in OWN_SERVERS)

# Названия источников для веб-интерфейса (адреса своих серверов не показываем).
SOURCE_NAMES = ("GitHub", "jsDelivr", "Сервер UBIX") + tuple(
    "Резервный сервер %d" % (i + 1) for i in range(len(OWN_SERVERS))
)
# Короче, чем MANIFEST_TIMEOUT_SEC: проверяются все источники подряд.
STATUS_TIMEOUT_SEC = 6

VERSION_PATH = "/ota_version.txt"
# Таймаут одного источника — сумма (все источники таймаутят) не должна
# приближаться к WDT_TIMEOUT_MS (30с, см. main.py): пока идёт синхронный
# HTTP-запрос, event loop полностью стоит, кормление watchdog не может
# случиться. 10с * 2 источника = 20с худший случай, с запасом от 30с.
MANIFEST_TIMEOUT_SEC = 10
FILE_TIMEOUT_SEC = 20


class OtaError(Exception):
    pass


def current_version():
    try:
        with open(VERSION_PATH) as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        # Ни разу не обновлялись через OTA — версия "0", любой манифест с
        # version >= 1 будет считаться обновлением.
        return 0


def _set_current_version(v):
    with open(VERSION_PATH, "w") as f:
        f.write(str(v))


def _headers():
    return {"User-Agent": "SellerCounter-ESP32/1.0"}


def _own_server_cadata(url):
    """Сертификат собственного сервера (PEM-файл -> DER) для проверки TLS;
    None — для обычных источников (GitHub, jsDelivr)."""
    for base, cert_path in OWN_SERVERS:
        if url.startswith(base):
            with open(cert_path) as f:
                lines = [l.strip() for l in f if l.strip() and not l.startswith("-----")]
            return binascii.a2b_base64("".join(lines))
    return None


def _get(url, timeout):
    cadata = _own_server_cadata(url)
    response = requests.request("GET", url, headers=_headers(), timeout=timeout, cadata=cadata)
    try:
        if response.status_code != 200:
            raise OtaError("HTTP %d от %s" % (response.status_code, url))
        return response.content
    finally:
        response.close()


async def check():
    """Опрашивает ВСЕ источники по очереди и берёт манифест с самой новой
    версией (при равенстве — первый по порядку в OTA_SOURCES). Раньше брался
    первый ответивший, но jsDelivr кэширует ветку и может отдавать устаревший
    манифест, пока GitHub уже отдаёт новый (и наоборот — GitHub может быть
    недоступен, а запасные серверы нет).

    async и с await между источниками (не внутри самого блокирующего HTTP-
    запроса — sc_http синхронный) — чтобы между таймаутами event loop успевал
    кормить watchdog: каждый источник блокирует не дольше MANIFEST_TIMEOUT_SEC
    (10с), а не все вместе.

    Возвращает {"current_version", "available_version", "update_available",
    "manifest", "source"}. Бросает OtaError, если ни один источник не
    ответил вообще."""
    import ujson as json

    cur = current_version()
    errors = []
    best = None  # (version, manifest, base)
    for base in OTA_SOURCES:
        try:
            raw = _get(base + "ota_manifest.json", MANIFEST_TIMEOUT_SEC)
            manifest = json.loads(raw)
        except Exception as exc:
            print("ota: источник недоступен (%s): %s" % (base, exc))
            errors.append("%s: %s" % (base, exc))
            await asyncio.sleep_ms(0)
            continue
        version = manifest.get("version", 0)
        if best is None or version > best[0]:
            best = (version, manifest, base)
        await asyncio.sleep_ms(0)
    if best is None:
        raise OtaError("ни один источник не ответил: " + "; ".join(errors))
    available, manifest, base = best
    return {
        "current_version": cur,
        "available_version": available,
        "update_available": available > cur,
        "manifest": manifest,
        "source": base,
    }


def source_name(base):
    """Понятное название источника для интерфейса (адреса серверов не показываем)."""
    for name, src in zip(SOURCE_NAMES, OTA_SOURCES):
        if src == base:
            return name
    return "?"


# Результат последней проверки источников — для постоянного показа в веб-
# интерфейсе без запроса на каждое открытие страницы: {"at": time.time(),
# "sources": [...]}. Обновляется фоновой задачей (main.py) и по кнопке.
last_sources = {"at": None, "sources": []}


async def refresh_sources():
    sources = await check_sources()
    last_sources["sources"] = sources
    last_sources["at"] = time.time()
    return sources


async def check_sources():
    """Доступность каждого источника обновлений: [{"name", "online",
    "version", "ms", "error"}]. Источники опрашиваются по очереди с await
    между ними (см. check() — чтобы watchdog успевал кормиться)."""
    import ujson as json

    results = []
    for name, base in zip(SOURCE_NAMES, OTA_SOURCES):
        started = time.ticks_ms()
        try:
            manifest = json.loads(_get(base + "ota_manifest.json", STATUS_TIMEOUT_SEC))
            results.append({
                "name": name,
                "online": True,
                "version": manifest.get("version"),
                "ms": time.ticks_diff(time.ticks_ms(), started),
            })
        except Exception as exc:
            results.append({"name": name, "online": False, "error": str(exc)[:80]})
        await asyncio.sleep_ms(0)
    return results


def _local_hash(path):
    """sha256 уже лежащего на плате файла, или None если файла нет.
    Нужно, чтобы не перекачивать по сети файлы, которые и так уже
    актуальны (HW-подтверждено: полный набор из ~70 файлов, включая
    крупные шрифты, качается по TLS с GitHub несколько минут в основном
    из-за накладных расходов TLS-хендшейка на КАЖДЫЙ файл — большинство
    обновлений на практике меняют единицы файлов, а не все разом)."""
    try:
        with open(path, "rb") as f:
            h = hashlib.sha256()
            while True:
                chunk = f.read(512)
                if not chunk:
                    break
                h.update(chunk)
            return binascii.hexlify(h.digest()).decode()
    except OSError:
        return None


def _ensure_dirs(path):
    parts = path.strip("/").split("/")[:-1]
    cur = ""
    for p in parts:
        cur += "/" + p
        try:
            os.mkdir(cur)
        except OSError:
            pass  # уже существует


async def apply(manifest, base_url, progress=None):
    """Скачивает и проверяет ВСЕ файлы манифеста во временные копии
    (*.ota_new) ПЕРЕД тем, как тронуть хоть один настоящий файл — если
    скачивание/проверка чего-то одного из 70+ файлов сорвётся на середине
    (сеть моргнула, источник отдал не то), плата остаётся на старой,
    рабочей версии целиком, а не в смеси старого и нового.

    Файлы, чей локальный sha256 уже совпадает с манифестом, вообще не
    скачиваются — см. _local_hash.

    await asyncio.sleep_ms(0) после каждого файла — отдаём управление event
    loop, чтобы кормление аппаратного watchdog (main.py._feed_watchdog) и
    веб-сервер не простаивали 70+ синхронных HTTP-запросов подряд (HW-
    подтверждено на другом сценарии в этом проекте: длинная синхронная
    работа без await реально роняет плату по watchdog).

    Голый except (не except Exception) — HW-подтверждено: KeyboardInterrupt
    (например Ctrl-C от raw-REPL сессии диагностики) НЕ ловится
    except Exception в этой прошивке, и без голого except недокачанные
    .ota_new оставались бы мусором на флеше навсегда."""
    files = manifest["files"]
    total = len(files)
    downloaded = []
    try:
        for i, rel_path in enumerate(sorted(files.keys())):
            expected_hash = files[rel_path]
            if progress:
                progress(i, total, rel_path)
            dest = "/" + rel_path
            if _local_hash(dest) == expected_hash:
                await asyncio.sleep_ms(0)
                continue
            data = _get(base_url + rel_path, FILE_TIMEOUT_SEC)
            actual_hash = binascii.hexlify(hashlib.sha256(data).digest()).decode()
            if actual_hash != expected_hash:
                raise OtaError(
                    "%s: хэш не совпал (ожидали %s, получили %s)"
                    % (rel_path, expected_hash, actual_hash)
                )
            _ensure_dirs(dest)
            tmp = dest + ".ota_new"
            with open(tmp, "wb") as f:
                f.write(data)
            downloaded.append((tmp, dest))
            await asyncio.sleep_ms(0)
    except:
        # Подчищаем недокачанные .ota_new — настоящие файлы ещё не тронуты,
        # плата остаётся в рабочем состоянии на старой версии. Голый except
        # (см. докстринг) — ловит и KeyboardInterrupt тоже.
        for tmp, _dest in downloaded:
            try:
                os.remove(tmp)
            except OSError:
                pass
        raise

    if progress:
        progress(total, total, "применяю...")
    # Все файлы скачаны и проверены — переименование локальное, без сети,
    # быстрое и не может сорваться на середине от плохого интернета.
    for tmp, dest in downloaded:
        os.rename(tmp, dest)

    _set_current_version(manifest["version"])


# ─── Установка из файла (на случай, когда GitHub недоступен) ──────────────
# Браузер читает файл обновления (его собирает tools/make_update_bundle.py)
# и шлёт файлы по одному: begin -> stage × N -> commit. Каждый файл сверяется
# с sha256 из манифеста файла-обновления, настоящие файлы подменяются только
# в commit, когда всё уже лежит рядом проверенным — как в apply().

# Данные пользователя и служебные файлы — перезаписывать нельзя ни при каких
# обстоятельствах, даже если они окажутся в чужом файле обновления.
# notifications/ уже не защищён: дефолтные мелодии идут с прошивкой и должны
# ставиться и из .scupd-бандла тоже (свои, добавленные на плате, бандл всё
# равно не удалит — он пишет только свои файлы).
_PROTECTED_PREFIXES = ("display/assets/",)
_PROTECTED_NAMES = ("config.json", "config.json.tmp", "ota_version.txt",
                    "last_stats.json", "last_poll_at.txt")

_staged = []  # [(tmp, dest), ...]


def _check_rel_path(rel_path):
    if (not rel_path or rel_path.startswith("/") or ".." in rel_path
            or "\\" in rel_path or rel_path.endswith(".ota_new")):
        raise OtaError("недопустимый путь: %s" % rel_path)
    if rel_path.startswith(_PROTECTED_PREFIXES) or rel_path in _PROTECTED_NAMES:
        raise OtaError("этот файл обновлением не заменяется: %s" % rel_path)


def abort_staging():
    for tmp, _dest in _staged:
        try:
            os.remove(tmp)
        except OSError:
            pass
    del _staged[:]


def begin_staging():
    abort_staging()


def stage_file(rel_path, data, expected_hash):
    """Кладёт data рядом с настоящим файлом как *.ota_new после проверки
    sha256. Возвращает True, если файл записан, False — если на плате уже
    лежит такой же и писать нечего."""
    _check_rel_path(rel_path)
    actual = binascii.hexlify(hashlib.sha256(data).digest()).decode()
    if actual != expected_hash:
        raise OtaError("%s: хэш не совпал (передача повредила файл)" % rel_path)
    dest = "/" + rel_path
    if _local_hash(dest) == expected_hash:
        return False
    _ensure_dirs(dest)
    tmp = dest + ".ota_new"
    with open(tmp, "wb") as f:
        f.write(data)
    _staged.append((tmp, dest))
    return True


def commit_staging(version):
    for tmp, dest in _staged:
        os.rename(tmp, dest)
    count = len(_staged)
    del _staged[:]
    _set_current_version(version)
    return count
