#!/usr/bin/env python3
"""caption: 録画した TS から ARIB 字幕を文字で取り出す(標準ライブラリだけで動く)。

  ./caption.py 録画.ts        字幕を時刻付きで表示(確認用)

ワンセグ(プロファイル C)の日本語字幕が対象。放送局が描いた独自の文字(DRCS)は
文字に直せないので「〓」にする。
外字の表(GAIJI)は aribb24.js 1.11.2 による:
  Copyright (c) 2021 もにょ～ん / MIT License
"""
import sys

WRAP = 1 << 33          # PTS は 33bit で一周する
KANJI, ALNUM, HIRA, KATA, DRCS1, DRCS2, MACRO = range(7)
# 文字集合の終端符号 → (種類, 1文字のバイト数)
FINAL = {0x42: (KANJI, 2), 0x39: (KANJI, 2), 0x3A: (KANJI, 2), 0x3B: (KANJI, 2),
         0x4A: (ALNUM, 1), 0x36: (ALNUM, 1), 0x30: (HIRA, 1), 0x37: (HIRA, 1),
         0x31: (KATA, 1), 0x38: (KATA, 1)}
# ひらがな・カタカナ集合の 0x77 以降
KANA_TAIL = {0x79: "ー", 0x7A: "。", 0x7B: "「", 0x7C: "」", 0x7D: "、", 0x7E: "・"}
# 制御符号のあとに続く引数のバイト数
C0_ARG = {0x16: 1, 0x1C: 2}
C1_ARG = {0x8B: 1, 0x91: 1, 0x93: 1, 0x94: 1, 0x97: 1, 0x98: 1}


def decode(b):
    """本文のバイト列 → (画面を消すか, 文字列)"""
    g = [(DRCS1, 1), (ALNUM, 1), (KANJI, 2), (MACRO, 1)]   # プロファイル C の初期値
    gl, gr, single = 1, 2, None
    out, clear, i, n = [], False, 0, len(b)
    while i < n:
        c = b[i]
        if 0x21 <= c <= 0x7E or 0xA1 <= c <= 0xFE:
            kind, size = g[single if single is not None else (gl if c < 0x80 else gr)]
            single = None
            if i + size > n:
                break
            out.append(char(kind, b[i] & 0x7F, b[i + 1] & 0x7F if size == 2 else 0))
            i += size
            continue
        i += 1
        if c == 0x0C:                       # 画面を消す。ここまでの文字も消える
            clear, out = True, []
        elif c in (0x0A, 0x0D):
            out.append("\n")
        elif c in (0x20, 0xA0):
            out.append("\u3000")
        elif c == 0x0F:
            gl = 0
        elif c == 0x0E:
            gl = 1
        elif c == 0x19:
            single = 2
        elif c == 0x1D:
            single = 3
        elif c == 0x1B:
            i, gl, gr = escape(b, i, g, gl, gr)
        elif c == 0x90:                     # 色。0x20 のときだけ引数が2つ
            i += 2 if b[i:i + 1] == b"\x20" else 1
        elif c == 0x9D:                     # 時間の制御
            i += 2 if b[i:i + 1] in (b"\x20", b"\x28") else 1
        elif c == 0x95:                     # マクロの定義。終わりの印まで飛ばす
            j = b.find(b"\x95\x4F", i)
            i = n if j < 0 else j + 2
        elif c == 0x9B:                     # CSI。終端の文字まで飛ばす
            while i < n and not 0x40 <= b[i] <= 0x7E:
                i += 1
            i += 1
        else:
            i += C0_ARG.get(c, 0) or C1_ARG.get(c, 0)
    return clear, "".join(out)


def escape(b, i, g, gl, gr):
    """ESC のあと。戻り値は (次の位置, GL, GR)"""
    c = b[i] if i < len(b) else 0
    if c in (0x6E, 0x6F):
        return i + 1, c - 0x6C, gr
    if c in (0x7C, 0x7D, 0x7E):
        return i + 1, gl, {0x7E: 1, 0x7D: 2, 0x7C: 3}[c]
    size = 1
    if c == 0x24:
        size = 2
        i += 1
        c = b[i] if i < len(b) else 0
    slot = 0
    if 0x28 <= c <= 0x2B:
        slot = c - 0x28
        i += 1
        c = b[i] if i < len(b) else 0
    if c == 0x20:                           # DRCS・マクロ
        i += 1
        c = b[i] if i < len(b) else 0
        g[slot] = (MACRO, 1) if c == 0x70 else (DRCS2 if size == 2 else DRCS1, size)
    else:
        g[slot] = FINAL.get(c, (DRCS1, size))
    return i + 1, gl, gr


def char(kind, a, z):
    if kind == KANJI:
        x = GAIJI.get(a - 32, {}).get(z - 32)
        if x:
            return x
        try:
            return bytes([a | 0x80, z | 0x80]).decode("euc_jp")
        except UnicodeDecodeError:
            return "〓"
    if kind == ALNUM:
        return {0x5C: "¥", 0x7E: "‾"}.get(a, chr(a))
    if kind in (HIRA, KATA):
        if a in KANA_TAIL:
            return KANA_TAIL[a]
        if a == 0x77:
            return "ゝ" if kind == HIRA else "ヽ"
        if a == 0x78:
            return "ゞ" if kind == HIRA else "ヾ"
        return chr((0x3041 if kind == HIRA else 0x30A1) + a - 0x21)
    return "" if kind == MACRO else "〓"


def crc16(b):
    c = 0
    for x in b:
        c ^= x << 8
        for _ in range(8):
            c = (c << 1 ^ 0x1021 if c & 0x8000 else c << 1) & 0xFFFF
    return c


def statement(pes):
    """字幕の PES → (PTS, 画面を消すか, 文字列)。本文でない・壊れているなら None"""
    if len(pes) < 14 or pes[:3] != b"\0\0\1" or not pes[7] & 0x80:
        return None
    p = pes[9:14]
    pts = (p[0] >> 1 & 7) << 30 | p[1] << 22 | p[2] >> 1 << 15 | p[3] << 7 | p[4] >> 1
    d = pes[9 + pes[8]:]
    if len(d) < 3 or d[0] != 0x80:          # 0x80: 同期型の字幕
        return None
    d = d[3 + (d[2] & 15):]
    if len(d) < 7 or d[0] >> 2 & 31 != 1:   # 1: 第1言語の本文(0 は管理データ)
        return None
    end = 5 + (d[3] << 8 | d[4])
    if len(d) < end + 2 or crc16(d[:end + 2]):
        return None
    b = d[5:end]
    k = 6 if b[0] >> 6 in (1, 2) else 1
    u = b[k + 3:k + 3 + int.from_bytes(b[k:k + 3], "big")]
    clear, text, i = False, "", 0
    while i + 5 <= len(u):
        size = int.from_bytes(u[i + 2:i + 5], "big")
        if u[i] == 0x1F and u[i + 1] == 0x20:
            c, x = decode(u[i + 5:i + 5 + size])
            clear, text = clear or c, x if c else text + x
        i += 5 + size
    return pts, clear, text


def sections(q, start):
    """PSI の表がこのパケットから始まるなら、その中身"""
    if start and q and len(q) > 1 + q[0]:
        return q[1 + q[0]:]
    return b""


def pes_packets(path):
    """TS のファイルから字幕の PES を順に返す"""
    rd = PesReader()
    with open(path, "rb") as f:
        while True:
            block = f.read(188 * 4096)
            if len(block) < 188:
                break
            yield from rd.feed(block)


class PesReader:
    """TS を少しずつ渡すと、字幕の PES を返す(受信しながら読むときにも使う)"""

    def __init__(self):
        self.pmts, self.pid_cap, self.cc, self.buf, self.rest = set(), None, None, None, b""

    def feed(self, block):
        if self.rest:
            block = self.rest + block
        n = len(block) - len(block) % 188
        self.rest = block[n:]
        for o in range(0, n, 188):
            if block[o] != 0x47 or block[o + 1] & 0x80:
                continue
            pid = (block[o + 1] & 31) << 8 | block[o + 2]
            # ワンセグの PMT は PAT に載らないことがある(0x1FC8〜)
            psi = pid == 0 or pid in self.pmts or 0x1FC8 <= pid <= 0x1FCF
            if pid != self.pid_cap and not psi:
                continue
            flags = block[o + 3]
            if not flags & 0x10:
                continue
            q = block[o + 4 + (1 + block[o + 4] if flags & 0x20 else 0):o + 188]
            start = bool(block[o + 1] & 0x40)
            if pid == 0:
                s = sections(q, start)
                if len(s) > 8 and s[0] == 0:
                    end = min(3 + ((s[1] & 15) << 8 | s[2]) - 4, len(s))
                    for k in range(8, end - 3, 4):
                        if s[k] or s[k + 1]:
                            self.pmts.add((s[k + 2] & 31) << 8 | s[k + 3])
            elif psi:
                self.pid_cap = caption_pid(sections(q, start)) or self.pid_cap
            else:
                n2 = flags & 15
                if self.cc is not None and n2 == self.cc:
                    continue            # 同じパケットの再送
                if self.cc is not None and n2 != (self.cc + 1) & 15:
                    self.buf = None     # 途中が欠けた
                self.cc = n2
                if start:
                    if self.buf:
                        yield bytes(self.buf)
                    self.buf = bytearray(q)
                elif self.buf is not None:
                    self.buf += q
                if self.buf and len(self.buf) >= 6:
                    size = 6 + (self.buf[4] << 8 | self.buf[5])
                    if len(self.buf) >= size > 6:
                        yield bytes(self.buf[:size])
                        self.buf = None


def caption_pid(s):
    """PMT → 字幕の PID(部品番号 0x87: ワンセグ、0x30: フルセグ)"""
    if len(s) < 12 or s[0] != 2:
        return None
    end = min(3 + ((s[1] & 15) << 8 | s[2]) - 4, len(s))
    k = 12 + ((s[10] & 15) << 8 | s[11])
    while k + 5 <= end:
        size = (s[k + 3] & 15) << 8 | s[k + 4]
        d, j = s[k + 5:k + 5 + size], 0
        while s[k] == 6 and j + 2 < len(d):
            if d[j] == 0x52 and d[j + 2] in (0x87, 0x30):
                return (s[k + 1] & 31) << 8 | s[k + 2]
            j += 2 + d[j + 1]
        k += 5 + size
    return None


def extract(path, origin, longest=15.0):
    """[[始まり, 終わり, 文字列], ...](秒)。origin は録画の先頭の時刻(秒)。
    次の字幕か「消す」の合図まで出す。合図が来なくても longest 秒で消す"""
    L, now = [], None
    base = int(round(origin * 90000))

    def close(t):
        if now and t > now[0]:
            L.append([now[0], min(t, now[0] + longest), now[1]])

    for pes in pes_packets(path):
        r = statement(pes)
        if not r:
            continue
        # 一周をまたいでも正しい差になるようにする
        t = ((r[0] - base + WRAP // 2) % WRAP - WRAP // 2) / 90000
        clear, text = r[1], r[2].strip("\n")
        if now and text and text == now[1]:
            continue                        # 同じ内容の送り直し
        if not clear and text and now:      # 消さずに書き足す
            text = now[1] + "\n" + text
        if clear or text.strip():
            close(t)
            now = (t, text) if text.strip() else None
    close(float("inf"))
    return L


# 追加記号・追加漢字(区 → 点 → 文字)
GAIJI = {
    85: {1: '㐂', 2: '𠅘', 3: '份', 4: '仿', 5: '侚', 6: '俉', 7: '傜', 8: '儞', 9: '冼', 10: '㔟', 11: '匇', 12: '卡', 13: '卬', 14: '詹', 15: '𠮷', 16: '呍', 17: '咖', 18: '咜', 19: '咩', 20: '唎', 21: '啊', 22: '噲', 23: '囤', 24: '圳', 25: '圴', 26: '塚', 27: '墀', 28: '姤', 29: '娣', 30: '婕', 31: '寬', 32: '﨑', 33: '㟢', 34: '庬', 35: '弴', 36: '彅', 37: '德', 38: '怗', 39: '恵', 40: '愰', 41: '昤', 42: '曈', 43: '曙', 44: '曺', 45: '曻', 46: '桒', 47: '鿄', 48: '椑', 49: '椻', 50: '橅', 51: '檑', 52: '櫛', 53: '𣏌', 54: '𣏾', 55: '𣗄', 56: '毱', 57: '泠', 58: '洮', 59: '海', 60: '涿', 61: '淊', 62: '淸', 63: '渚', 64: '潞', 65: '濹', 66: '灤', 67: '𤋮', 68: '𤋮', 69: '煇', 70: '燁', 71: '爀', 72: '玟', 73: '玨', 74: '珉', 75: '珖', 76: '琛', 77: '琡', 78: '琢', 79: '琦', 80: '琪', 81: '琬', 82: '琹', 83: '瑋', 84: '㻚', 85: '畵', 86: '疁', 87: '睲', 88: '䂓', 89: '磈', 90: '磠', 91: '祇', 92: '禮', 93: '鿆', 94: '䄃'},
    86: {1: '鿅', 2: '秚', 3: '稞', 4: '筿', 5: '簱', 6: '䉤', 7: '綋', 8: '羡', 9: '脘', 10: '脺', 11: '舘', 12: '芮', 13: '葛', 14: '蓜', 15: '蓬', 16: '蕙', 17: '藎', 18: '蝕', 19: '蟬', 20: '蠋', 21: '裵', 22: '角', 23: '諶', 24: '跎', 25: '辻', 26: '迶', 27: '郝', 28: '鄧', 29: '鄭', 30: '醲', 31: '鈳', 32: '銈', 33: '錡', 34: '鍈', 35: '閒', 36: '雞', 37: '餃', 38: '饀', 39: '髙', 40: '鯖', 41: '鷗', 42: '麴', 43: '麵'},
    90: {1: '⛌', 2: '⛍', 3: '❗', 4: '⛏', 5: '⛐', 6: '⛑', 8: '⛒', 9: '⛕', 10: '⛓', 11: '⛔', 16: '🅿', 17: '🆊', 20: '⛖', 21: '⛗', 22: '⛘', 23: '⛙', 24: '⛚', 25: '⛛', 26: '⛜', 27: '⛝', 28: '⛞', 29: '⛟', 30: '⛠', 31: '⛡', 32: '⭕', 33: '㉈', 34: '㉉', 35: '㉊', 36: '㉋', 37: '㉌', 38: '㉍', 39: '㉎', 40: '㉏', 45: '⒑', 46: '⒒', 47: '⒓', 48: '🅊', 49: '🅌', 50: '🄿', 51: '🅆', 52: '🅋', 53: '🈐', 54: '🈑', 55: '🈒', 56: '🈓', 57: '🅂', 58: '🈔', 59: '🈕', 60: '🈖', 61: '🅍', 62: '🄱', 63: '🄽', 64: '⬛', 65: '⬤', 66: '🈗', 67: '🈘', 68: '🈙', 69: '🈚', 70: '🈛', 71: '⚿', 72: '🈜', 73: '🈝', 74: '🈞', 75: '🈟', 76: '🈠', 77: '🈡', 78: '🈢', 79: '🈣', 80: '🈤', 81: '🈥', 82: '🅎', 83: '㊙', 84: '🈀'},
    91: {1: '⛣', 2: '⭖', 3: '⭗', 4: '⭘', 5: '⭙', 6: '☓', 7: '㊋', 8: '〒', 9: '⛨', 10: '㉆', 11: '㉅', 12: '⛩', 13: '࿖', 14: '⛪', 15: '⛫', 16: '⛬', 17: '♨', 18: '⛭', 19: '⛮', 20: '⛯', 21: '⚓', 22: '✈', 23: '⛰', 24: '⛱', 25: '⛲', 26: '⛳', 27: '⛴', 28: '⛵', 29: '🅗', 30: 'Ⓓ', 31: 'Ⓢ', 32: '⛶', 33: '🅟', 34: '🆋', 35: '🆍', 36: '🆌', 37: '🅹', 38: '⛷', 39: '⛸', 40: '⛹', 41: '⛺', 42: '🅻', 43: '☎', 44: '⛻', 45: '⛼', 46: '⛽', 47: '⛾', 48: '🅼', 49: '⛿'},
    92: {1: '➡', 2: '⬅', 3: '⬆', 4: '⬇', 5: '⬯', 6: '⬮', 7: '年', 8: '月', 9: '日', 10: '円', 11: '㎡', 12: '㎥', 13: '㎝', 14: '㎠', 15: '㎤', 16: '🄀', 17: '⒈', 18: '⒉', 19: '⒊', 20: '⒋', 21: '⒌', 22: '⒍', 23: '⒎', 24: '⒏', 25: '⒐', 32: '🄁', 33: '🄂', 34: '🄃', 35: '🄄', 36: '🄅', 37: '🄆', 38: '🄇', 39: '🄈', 40: '🄉', 41: '🄊', 42: '㈳', 43: '㈶', 44: '㈲', 45: '㈱', 46: '㈹', 47: '㉄', 48: '▶', 49: '◀', 50: '〖', 51: '〗', 52: '⟐', 53: '²', 54: '³', 55: '🄭', 86: '🄬', 87: '🄫', 88: '㉇', 89: '🆐', 90: '🈦', 91: '℻'},
    93: {1: '㈪', 2: '㈫', 3: '㈬', 4: '㈭', 5: '㈮', 6: '㈯', 7: '㈰', 8: '㈷', 9: '㍾', 10: '㍽', 11: '㍼', 12: '㍻', 13: '№', 14: '℡', 15: '〶', 16: '⚾', 17: '🉀', 18: '🉁', 19: '🉂', 20: '🉃', 21: '🉄', 22: '🉅', 23: '🉆', 24: '🉇', 25: '🉈', 26: '🄪', 27: '🈧', 28: '🈨', 29: '🈩', 30: '🈔', 31: '🈪', 32: '🈫', 33: '🈬', 34: '🈭', 35: '🈮', 36: '🈯', 37: '🈰', 38: '🈱', 39: 'ℓ', 40: '㎏', 41: '㎐', 42: '㏊', 43: '㎞', 44: '㎢', 45: '㍱', 48: '½', 49: '↉', 50: '⅓', 51: '⅔', 52: '¼', 53: '¾', 54: '⅕', 55: '⅖', 56: '⅗', 57: '⅘', 58: '⅙', 59: '⅚', 60: '⅐', 61: '⅛', 62: '⅑', 63: '⅒', 64: '☀', 65: '☁', 66: '☂', 67: '⛄', 68: '☖', 69: '☗', 70: '⛉', 71: '⛊', 72: '♦', 73: '♥', 74: '♣', 75: '♠', 76: '⛋', 77: '⨀', 78: '‼', 79: '⁉', 80: '⛅', 81: '☔', 82: '⛆', 83: '☃', 84: '⛇', 85: '⚡', 86: '⛈', 88: '⚞', 89: '⚟', 90: '♬', 91: '☎'},
    94: {1: 'Ⅰ', 2: 'Ⅱ', 3: 'Ⅲ', 4: 'Ⅳ', 5: 'Ⅴ', 6: 'Ⅵ', 7: 'Ⅶ', 8: 'Ⅷ', 9: 'Ⅸ', 10: 'Ⅹ', 11: 'Ⅺ', 12: 'Ⅻ', 13: '⑰', 14: '⑱', 15: '⑲', 16: '⑳', 17: '⑴', 18: '⑵', 19: '⑶', 20: '⑷', 21: '⑸', 22: '⑹', 23: '⑺', 24: '⑻', 25: '⑼', 26: '⑽', 27: '⑾', 28: '⑿', 29: '㉑', 30: '㉒', 31: '㉓', 32: '㉔', 33: '🄐', 34: '🄑', 35: '🄒', 36: '🄓', 37: '🄔', 38: '🄕', 39: '🄖', 40: '🄗', 41: '🄘', 42: '🄙', 43: '🄚', 44: '🄛', 45: '🄜', 46: '🄝', 47: '🄞', 48: '🄟', 49: '🄠', 50: '🄡', 51: '🄢', 52: '🄣', 53: '🄤', 54: '🄥', 55: '🄦', 56: '🄧', 57: '🄨', 58: '🄩', 59: '㉕', 60: '㉖', 61: '㉗', 62: '㉘', 63: '㉙', 64: '㉚', 65: '①', 66: '②', 67: '③', 68: '④', 69: '⑤', 70: '⑥', 71: '⑦', 72: '⑧', 73: '⑨', 74: '⑩', 75: '⑪', 76: '⑫', 77: '⑬', 78: '⑭', 79: '⑮', 80: '⑯', 81: '❶', 82: '❷', 83: '❸', 84: '❹', 85: '❺', 86: '❻', 87: '❼', 88: '❽', 89: '❾', 90: '❿', 91: '⓫', 92: '⓬', 93: '㉛'},
}


if __name__ == "__main__":
    found = extract(sys.argv[1], 0)
    for a, e, x in found:
        print("%9.2f %5.2f秒 %s" % (a - found[0][0], e - a, x.replace("\n", " / ")))
