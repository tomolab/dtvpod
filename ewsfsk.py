"""緊急警報放送(EWS)の信号を見つける。numpy だけで動く(Python 3.8)。

信号の形(昭和60年郵政省告示第405号。転記した資料による):
- 1 を 1024Hz、0 を 640Hz で表す音(FSK)。64 ビット/秒(1ビット 15.625ms)
- 1ブロック 100ビット = 前置符号4 + (固定符号16 + 区分符号16) × 3
  区分符号は 地域・月日・年時 の3つ
- 前置符号: 開始 1100、終了 0011
- 固定符号: 第1種開始と終了 0000111001101101、第2種開始(津波警報) 1111000110010010
- 区分符号: 開始は 10/010/011 で始まり 00 で終わる。終了は 01/100/101 で始まり 11 で終わる
- 開始信号はブロックを4回以上、終了信号は2回以上続ける
- NHK の毎月の試験放送(毎月1日、1月は4日の 11:59)は終了信号と同じ形

見つけ方: 音を 1/5 ビットずつずらして 640Hz と 1024Hz の強さを比べ、0/1 の列にする。
その中で固定符号(1ビットまでの誤りを許す)と、続く区分符号の形が合うものを数える。
10秒の中で同じ種類が NEED 回そろえば知らせる"""
import numpy as np

RATE = 8000
BIT = RATE // 64                # 1ビット = 125 サンプル
SUB = 5                         # 1ビットを5つに分けて、区切りのずれに強くする
STEP = BIT // SUB
F0, F1 = 640.0, 1024.0
FIXED1 = "0000111001101101"     # 第1種開始・終了(試験)
FIXED2 = "1111000110010010"     # 第2種開始(津波警報)
NEED = 4                        # 10秒の中で、固定符号と区分符号の組がこの数そろえば知らせる
WINDOW = 10.0
HOLD = 60.0                     # 1度知らせたら、同じ種類はこの秒数は知らせない
MIN_TONE = 0.15                 # 640Hz か 1024Hz が全体の音のこの割合以上ある部分だけ使う

KIND = {"start1": "第1種開始信号(避難の呼びかけなど)", "start2": "第2種開始信号(津波警報)",
        "end": "終了信号(または試験信号)"}


def _pat(s):
    return np.array([c == "1" for c in s])


P1, P2 = _pat(FIXED1), _pat(FIXED2)
_t = np.arange(BIT) / RATE
_K0, _K1 = np.exp(-2j * np.pi * F0 * _t), np.exp(-2j * np.pi * F1 * _t)


def soft(x):
    """STEP ごとに、そこから1ビット分の音の (1024Hz−640Hz の強さの差, 2つの音の割合)"""
    n = (len(x) - BIT) // STEP + 1
    if n <= 0:
        return np.zeros(0), np.zeros(0)
    idx = np.arange(n)[:, None] * STEP + np.arange(BIT)[None, :]
    f = np.ascontiguousarray(x[idx], dtype=np.float64)
    a, b = np.abs(f @ _K0), np.abs(f @ _K1)
    total = np.sqrt((f * f).sum(1) * BIT / 2) + 1e-9
    return (b - a) / total, (a + b) / total


def classify(word):
    """固定符号の次の16ビット(区分符号)の形から、開始か終了かを決める。合わなければ None"""
    if word[-2:] == "00" and (word[:2] == "10" or word[:3] in ("010", "011")):
        return "start"
    if word[-2:] == "11" and (word[:2] == "01" or word[:3] in ("100", "101")):
        return "end"
    return None


def decode_date(words):
    """月日区分符号から (月, 日) を読む(値は下の桁から先に送られる)。読めなければ None"""
    for w in words:
        if w[0] != "A" and w[:3] in ("010", "100"):
            day = int(w[3:8][::-1], 2)
            month = int(w[9:14][::-1], 2)
            if 1 <= day <= 31 and 1 <= month <= 12:
                return month, day
    return None


def find(bits, ok):
    """0/1 の列から (位置, 種類, 区分符号) を探す。ok はその位置の音が信号らしいか"""
    out = []
    n = len(bits) - 32
    if n <= 0:
        return out
    for pat, fixed in ((P1, "1"), (P2, "2")):
        # 固定符号との違いが1ビット以下の位置
        w = np.lib.stride_tricks.as_strided(bits, (n, 16), (bits.strides[0],) * 2)
        err = (w != pat).sum(1)
        for i in np.nonzero(err <= 1)[0]:
            if not ok[i:i + 32].all():
                continue
            word = "".join("1" if v else "0" for v in bits[i + 16:i + 32])
            c = classify(word)
            pre = "".join("1" if v else "0" for v in bits[max(0, i - 4):i])
            prev_fixed = i >= 32 and (bits[i - 32:i - 16] != pat).sum() <= 1
            if pre == ("1100" if c == "start" else "0011") and not prev_fixed:
                word = "A" + word       # 前置符号の直後 = 地域区分符号
            if c == "start":
                out.append((i, "start" + fixed, word))
            elif c == "end" and fixed == "1":
                out.append((i, "end", word))
    return out


class Detector:
    """feed(x) に 8kHz の音(-1〜1)を順に渡すと、見つけたとき [(時刻, 種類, 情報)] を返す"""

    def __init__(self, need=NEED):
        self.need = need
        self.buf = np.zeros(0, "f4")
        self.t0 = 0.0               # buf の先頭の時刻(秒)
        self.hits = []              # (時刻, 種類, 区分符号)
        self.last = {}              # 種類ごとの最後に知らせた時刻
        self.best = 0               # 10秒の中でそろった数の最大(1時間ごとの報告用)

    def feed(self, x):
        x = np.asarray(x, "f4")
        out = []
        for i in range(0, len(x), RATE // 2):     # 長い音も0.5秒ずつ(10秒の数え方をそろえるため)
            out += self._feed(x[i:i + RATE // 2])
        return out

    def _feed(self, x):
        self.buf = np.concatenate([self.buf, x])
        # 符号は 固定16+区分16 の32ビット。地域かどうかは、その前の36ビット(前置4+1つ前の固定)で決める。
        # 終わりの TAIL ビットは次の回に回し、頭の HEAD ビットは前の回に見たので見ない
        HEAD, TAIL = 36, 36
        keep = (HEAD + TAIL) * BIT
        if len(self.buf) < keep + RATE // 2:
            return []
        d, r = soft(self.buf)
        found = []
        for ph in range(SUB):
            bits, ok = d[ph::SUB] > 0, r[ph::SUB] > MIN_TONE
            for i, kind, word in find(bits, ok):
                t = self.t0 + (ph + i * SUB) * STEP / RATE
                if t >= self.t0 + (len(self.buf) - TAIL * BIT) / RATE:
                    continue        # 終わりに近いものは、次の回に残りと合わせて見る
                if i < HEAD and self.t0 > 0:
                    continue        # 頭に近いものは前の回に見た(前の符号が分からないので、ここでは読まない)
                if any(abs(t - h[0]) < 4 / 64 and h[1] == kind for h in self.hits + found):
                    continue        # 同じものを別のずらし方で見つけた
                found.append((t, kind, word))
        self.hits = [h for h in self.hits + found if h[0] > self.t0 + len(self.buf) / RATE - WINDOW]
        cut = len(self.buf) - keep
        self.buf = self.buf[cut:]
        self.t0 += cut / RATE
        out = []
        for kind in KIND:
            hs = [h for h in self.hits if h[1] == kind]
            self.best = max(self.best, len(hs))
            if len(hs) >= self.need and hs[-1][0] - self.last.get(kind, -1e9) > HOLD:
                self.last[kind] = hs[-1][0]
                words = [h[2] for h in hs]
                info = {"count": len(hs), "date": decode_date(words),
                        "area": sorted({w[3:15] for w in words if w[0] == "A"})}
                out.append((hs[0][0], kind, info))
        return out


def synth(kind="end", blocks=4, month=1, day=4, hour=11, year=7, area="001101001101"):
    """試験用の信号を作る(ファイルに書くだけにする。スピーカーで流したり放送したりしない)"""
    start = kind != "end"
    pre = "1100" if start else "0011"
    fixed = FIXED2 if kind == "start2" else FIXED1
    lsb = lambda v: format(v, "05b")[::-1]
    a = ("10" if start else "01") + area + ("00" if start else "11")
    md = ("010" if start else "100") + lsb(day) + "0" + lsb(month) + ("00" if start else "11")
    yh = ("011" if start else "101") + lsb(hour) + "0" + lsb(year) + ("00" if start else "11")
    block = pre + fixed + a + fixed + md + fixed + yh
    assert len(block) == 100
    bits = block * blocks
    f = np.repeat([F1 if b == "1" else F0 for b in bits], BIT)
    ph = 2 * np.pi * np.cumsum(f) / RATE        # 位相をつなげたまま音を変える
    return (0.5 * np.sin(ph)).astype("f4")
