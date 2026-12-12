# Мини-декодер PNG прямо на устройстве — конвертирует PNG в 1bpp
# MONO_HLSB-совместимые байты (bit=1 -> тёмный пиксель), без PIL/freetype
# (их на MicroPython нет). Раньше конвертация делалась офлайн на компьютере
# (см. assets/convert_bg_200x200.py) — теперь можно просто закинуть .png в
# display/assets/ на самой плате, см. check_new_background() в
# layout_200x200.py.
#
# Поддержано: PNG без интерлейса (Adam7 не реализован — большинство
# редакторов по умолчанию сохраняют без него), 8 бит/канал, color type
# 0 (grayscale), 2 (RGB), 3 (palette + опционально tRNS), 4 (grayscale+alpha),
# 6 (RGBA). Распаковка zlib — через встроенный модуль `deflate`
# (MICROPY_PY_DEFLATE, есть в стандартных сборках ESP32 из последних лет).
#
# Не пытается быть универсальным PNG-декодером — ровно то, что нужно для
# простых чёрно-белых макетов экрана.

import io

try:
    import deflate
except ImportError:
    deflate = None

_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_CHANNELS_BY_COLOR_TYPE = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}

# Потолок размера картинки для ПОЛНОГО декода на плате: попиксельный цикл
# на ESP32 — десятки секунд на 400x300 и минуты на мегапиксельных PNG, всё
# это время event loop заблокирован (watchdog не кормится). Картинки больше
# отсекаются по заголовку сразу (png_size ниже / проверка в check_new_
# background), так что декодеру достаются заведомо небольших размеров.
_MAX_PIXELS = 300_000


def png_size(path):
    """(width, height) только из чанка IHDR — читается сотня байт начала
    файла, без inflate и попиксельного цикла. Нужен, чтобы check_new_
    background() отсеивал картинки чужого размера за миллисекунды, а не
    после полного декода (который на плате может идти минуты и ронять плату
    по watchdog)."""
    with open(path, "rb") as f:
        head = f.read(64)
    if head[:8] != _SIGNATURE:
        raise ValueError("не похоже на PNG (нет сигнатуры)")
    if head[12:16] != b"IHDR":
        raise ValueError("первый чанк не IHDR — странный файл")
    width = int.from_bytes(head[16:20], "big")
    height = int.from_bytes(head[20:24], "big")
    if width <= 0 or height <= 0:
        raise ValueError("нулевые размеры в IHDR")
    return width, height


# --- inflate zlib-потока -------------------------------------------------
# Встроенный модуль `deflate` на плате оказался капризным (HW-проверено
# 2026-12-12 на PNG из Photoshop с прозрачностью): для одного zlib-потока
# он отдавал EOFError сразу, для другого вешал плату целиком (флаг AUTO),
# хотя host zlib оба читает. Поэтому: сначала пробуем встроенный (он быстрый,
# C), а при любом отказе — чистый Python-inflate ниже. Медленнее (~10-30 c
# на 400x300 RGBA на плате), но не зависает и не падает; это в пределах
# watchdog-запаса (3 мин).
_LENGTH_BASE = (3, 4, 5, 6, 7, 8, 9, 10, 11, 13, 15, 17, 19, 23, 27, 31,
                35, 43, 51, 59, 67, 83, 99, 115, 131, 163, 195, 227, 258)
_LENGTH_EXTRA = (0, 0, 0, 0, 0, 0, 0, 0, 1, 1, 1, 1, 2, 2, 2, 2,
                 3, 3, 3, 3, 4, 4, 4, 4, 5, 5, 5, 5, 0)
_DIST_BASE = (1, 2, 3, 4, 5, 7, 9, 13, 17, 25, 33, 49, 65, 97, 129, 193,
              257, 385, 513, 769, 1025, 1537, 2049, 3073, 4097, 6145, 8193,
              12289, 16385, 24577)
_DIST_EXTRA = (0, 0, 0, 0, 1, 1, 2, 2, 3, 3, 4, 4, 5, 5, 6, 6,
               7, 7, 8, 8, 9, 9, 10, 10, 11, 11, 12, 12, 13, 13)
_CLORDER = (16, 17, 18, 0, 8, 7, 9, 6, 10, 5, 11, 4, 12, 3, 13, 2, 14, 1, 15)


def _inflate(data):
    """zlib-поток (RFC1950) -> bytes: сначала встроенный `deflate`, при
    отказе — чистый Python. Проверка adler32 намеренно опущена: PNG-чанки
    и так проходят по CRC, а цена проверки в Python заметна."""
    if deflate is not None:
        try:
            d = deflate.DeflateIO(io.BytesIO(data), deflate.ZLIB)
            out = bytearray()
            while True:
                chunk = d.read(16384)
                if not chunk:
                    break
                out += chunk
            if out:
                return bytes(out)
            raise ValueError("deflate: пустой вывод")
        except (EOFError, ValueError, OSError) as exc:
            print("png_to_bin: встроенный deflate отказал (%s) — чистый Python inflate" % exc)
    return _py_inflate(data)


def _py_inflate(data):
    """Минимальный inflate (RFC1950/1951) на чистом Python — запасной путь
    для потоков, которые встроенный `deflate` не переварил (см. _inflate).
    Только то, что нужно PNG: stored/fixed/dynamic блоки, безdictionary-полей
    и прерванного чтения по требованию."""
    n = len(data)
    st = [2, 0, 0]  # [позиция в data, битовый буфер, значащих бит]

    def getbits(need):
        while st[2] < need:
            if st[0] >= n:
                raise ValueError("обрезанный zlib-поток")
            st[1] |= data[st[0]] << st[2]
            st[0] += 1
            st[2] += 8
        st[2] -= need
        value = st[1] & ((1 << need) - 1)
        st[1] >>= need
        return value

    def build_huff(lengths):
        next_code = [0] * 16
        code = 0
        for bits in range(1, 16):
            # канонический код: на каждом разряде code += count[bits-1] << 1,
            # но count[0] (длина 0 = код отсутствует) по определению ноль
            prev = 0 if bits == 1 else _bl_count(lengths, bits - 1)
            code = (code + prev) << 1
            next_code[bits] = code
        table = [None] * 16
        for bits in range(1, 16):
            table[bits] = {}
        for sym, bits in enumerate(lengths):
            if bits:
                table[bits][next_code[bits]] = sym
                next_code[bits] += 1
        return table

    def decode_sym(table):
        code = 0
        for bits in range(1, 16):
            code = (code << 1) | getbits(1)
            sym = table[bits].get(code)
            if sym is not None:
                return sym
        raise ValueError("некорректный код Huffman")

    out = bytearray()
    while True:
        last = getbits(1)
        btype = getbits(2)
        if btype == 0:  # stored
            st[1] = 0
            st[2] = 0
            ln = data[st[0]] | (data[st[0] + 1] << 8)
            st[0] += 4
            out += data[st[0]:st[0] + ln]
            st[0] += ln
        elif btype in (1, 2):
            if btype == 1:  # фиксированный Huffman
                lit = build_huff([8] * 144 + [9] * 112 + [7] * 24 + [8] * 8)
                dist = build_huff([5] * 30)
            else:  # динамический
                hlit = getbits(5) + 257
                hdist = getbits(5) + 1
                hclen = getbits(4) + 4
                clens = [0] * 19
                for i in range(hclen):
                    clens[_CLORDER[i]] = getbits(3)
                clht = build_huff(clens)
                lengths = []
                while len(lengths) < hlit + hdist:
                    sym = decode_sym(clht)
                    if sym < 16:
                        lengths.append(sym)
                    elif sym == 16:
                        lengths += [lengths[-1]] * (getbits(2) + 3)
                    elif sym == 17:
                        lengths += [0] * (getbits(3) + 3)
                    else:
                        lengths += [0] * (getbits(7) + 11)
                lit = build_huff(lengths[:hlit])
                dist = build_huff(lengths[hlit:hlit + hdist])
            while True:
                sym = decode_sym(lit)
                if sym < 256:
                    out.append(sym)
                elif sym == 256:
                    break
                else:
                    sym -= 257
                    length = _LENGTH_BASE[sym] + getbits(_LENGTH_EXTRA[sym])
                    dsym = decode_sym(dist)
                    distance = _DIST_BASE[dsym] + getbits(_DIST_EXTRA[dsym])
                    start = len(out) - distance
                    if distance >= length:
                        out += out[start:start + length]
                    else:
                        # перекрывающееся совпадение: удваиваем период
                        need = len(out) + length
                        while len(out) < need:
                            out += out[start:]
                        del out[need:]
        else:
            raise ValueError("неизвестный тип блока inflate")
        if last:
            break
    return bytes(out)


def _bl_count(lengths, bits):
    count = 0
    for value in lengths:
        if value == bits:
            count += 1
    return count


def decode_to_1bpp(path, threshold=128):
    """Возвращает (width, height, bytearray) — 1bpp построчно, MSB первый,
    как ожидает framebuf.MONO_HLSB. Бросает ValueError с понятным текстом,
    если PNG не поддержан (интерлейс, экзотичный формат и т.п.). Встроенный
    `deflate` не обязателен: без него (и когда он поток не переварил)
    распаковку берёт на себя _py_inflate (см. _inflate)."""
    with open(path, "rb") as f:
        data = f.read()

    if data[:8] != _SIGNATURE:
        raise ValueError("не похоже на PNG (нет сигнатуры)")

    width = height = bit_depth = color_type = interlace = None
    palette = None
    trns = None
    idat = bytearray()

    pos = 8
    n = len(data)
    while pos + 8 <= n:
        length = int.from_bytes(data[pos : pos + 4], "big")
        ctype = data[pos + 4 : pos + 8]
        chunk = data[pos + 8 : pos + 8 + length]
        pos += 8 + length + 4  # + 4 байта CRC, не проверяем

        if ctype == b"IHDR":
            width = int.from_bytes(chunk[0:4], "big")
            height = int.from_bytes(chunk[4:8], "big")
            bit_depth = chunk[8]
            color_type = chunk[9]
            interlace = chunk[12]
        elif ctype == b"PLTE":
            palette = chunk
        elif ctype == b"tRNS":
            trns = chunk
        elif ctype == b"IDAT":
            idat += chunk
        elif ctype == b"IEND":
            break

    if width is None:
        raise ValueError("не нашёл чанк IHDR")
    if interlace:
        raise ValueError("interlaced PNG не поддержан — пересохрани картинку без интерлейса")
    if bit_depth != 8:
        raise ValueError("поддержаны только 8 бит/канал, тут %d" % bit_depth)
    if width * height > _MAX_PIXELS:
        raise ValueError(
            "картинка слишком большая (%dx%d = %d пикселей, потолок %d) — "
            "уменьши её на компьютере" % (width, height, width * height, _MAX_PIXELS)
        )

    channels = _CHANNELS_BY_COLOR_TYPE.get(color_type)
    if channels is None:
        raise ValueError("неизвестный color type %d" % color_type)

    raw = _inflate(bytes(idat))

    row_bytes = width * channels
    out_row_bytes = (width + 7) // 8
    out = bytearray(out_row_bytes * height)

    prev_row = bytearray(row_bytes)
    idx = 0
    for y in range(height):
        filter_type = raw[idx]
        idx += 1
        row = bytearray(raw[idx : idx + row_bytes])
        idx += row_bytes
        _unfilter(row, prev_row, filter_type, channels)
        _write_row_1bpp(out, y * out_row_bytes, row, width, channels, color_type, palette, trns, threshold)
        prev_row = row

    return width, height, out


def _unfilter(row, prev_row, ftype, channels):
    n = len(row)
    if ftype == 0:
        return
    if ftype == 1:  # Sub
        for i in range(channels, n):
            row[i] = (row[i] + row[i - channels]) & 0xFF
    elif ftype == 2:  # Up
        for i in range(n):
            row[i] = (row[i] + prev_row[i]) & 0xFF
    elif ftype == 3:  # Average
        for i in range(n):
            a = row[i - channels] if i >= channels else 0
            row[i] = (row[i] + (a + prev_row[i]) // 2) & 0xFF
    elif ftype == 4:  # Paeth
        for i in range(n):
            a = row[i - channels] if i >= channels else 0
            c = prev_row[i - channels] if i >= channels else 0
            row[i] = (row[i] + _paeth(a, prev_row[i], c)) & 0xFF
    else:
        raise ValueError("неизвестный filter type %d" % ftype)


def _paeth(a, b, c):
    p = a + b - c
    pa = abs(p - a)
    pb = abs(p - b)
    pc = abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def _write_row_1bpp(out, out_offset, row, width, channels, color_type, palette, trns, threshold):
    for x in range(width):
        o = x * channels
        if color_type == 0:  # grayscale
            gray = row[o]
        elif color_type == 4:  # grayscale + alpha
            gray, a = row[o], row[o + 1]
            if a < 255:
                gray = (gray * a + 255 * (255 - a)) // 255
        elif color_type == 2:  # RGB
            gray = (row[o] * 299 + row[o + 1] * 587 + row[o + 2] * 114) // 1000
        elif color_type == 6:  # RGBA
            r, g, b, a = row[o], row[o + 1], row[o + 2], row[o + 3]
            if a < 255:
                r = (r * a + 255 * (255 - a)) // 255
                g = (g * a + 255 * (255 - a)) // 255
                b = (b * a + 255 * (255 - a)) // 255
            gray = (r * 299 + g * 587 + b * 114) // 1000
        else:  # 3 -- palette
            pi = row[o]
            r = palette[pi * 3]
            g = palette[pi * 3 + 1]
            b = palette[pi * 3 + 2]
            a = trns[pi] if trns and pi < len(trns) else 255
            if a < 255:
                r = (r * a + 255 * (255 - a)) // 255
                g = (g * a + 255 * (255 - a)) // 255
                b = (b * a + 255 * (255 - a)) // 255
            gray = (r * 299 + g * 587 + b * 114) // 1000

        if gray < threshold:
            out[out_offset + x // 8] |= 1 << (7 - (x % 8))
