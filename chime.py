"""緊急地震速報のチャイムを音から見分ける(numpy だけで動く)。

チャイムは「ソ・ド・ミ・シ♭・レ♯」の駆け上がりと、その半音上の駆け上がりで1回分。
これが1.5秒おきに2回鳴る。音の高さと間隔は、実際の放送4件を測った値。
音そのものは持たず、下の数字から見本を作って照合する。"""
import numpy as np

RATE = 8000                 # 調べるときの標本化周波数
N, HOP = 512, 80            # 64ミリ秒の窓を10ミリ秒ずつずらす
FPS = RATE // HOP
MIDI = np.arange(62, 98)    # 調べる音の高さ(半音ごと)
LAG = 6                     # 60ミリ秒前より強くなった分を「鳴り始め」とみなす
REPEAT, SLACK = 150, 4      # 2回目までの間隔と許すずれ(コマ数)
FLOOR = 0.05                # これより小さい音は無視する(16bit 換算で約 -75dB)
# (鳴り始めの秒, 音の高さ)
NOTES = [(0.000, 67), (0.062, 72), (0.126, 76), (0.185, 82), (0.250, 87),
         (0.360, 68), (0.415, 73), (0.480, 77), (0.540, 83), (0.610, 88)]
SPAN = 70                   # 1回分の見本の長さ(コマ数)

_f = 440 * 2 ** ((MIDI - 69) / 12.0)
_W = np.exp(-2j * np.pi * np.outer(np.arange(N), _f) / RATE) * np.hanning(N)[:, None]
_WR, _WI = _W.real.astype("f4"), _W.imag.astype("f4")


def levels(x):
    """音の並び → コマごと・高さごとの強さ(対数)"""
    n = (len(x) - N) // HOP + 1
    fr = np.lib.stride_tricks.as_strided(
        x, (n, N), (x.strides[0] * HOP, x.strides[0]), writeable=False)
    fr = np.array(fr, "f4", order="C")      # 写してから掛ける(この方がずっと速い)
    return np.log(np.sqrt(fr.dot(_WR) ** 2 + fr.dot(_WI) ** 2) + FLOOR)


def rises(s):
    """強さ → 鳴り始めの強さ(60ミリ秒前からの増え方)。LAG コマ短くなる"""
    return np.clip(s[LAG:] - s[:-LAG], 0, 3)


def synth(amp=0.1, noise=0.0, repeat=2, lead=0.5, tail=1.0):
    """試験用のチャイムに似せた音(減っていく音を重ねただけ)"""
    n = int((lead + 1.5 * repeat + tail) * RATE)
    x = np.random.RandomState(0).randn(n) * noise
    for r in range(repeat):
        for t0, m in NOTES:
            i = int((lead + r * 1.5 + t0) * RATE)
            t = np.arange(n - i) / float(RATE)
            f = 440 * 2 ** ((m - 69) / 12.0)
            for h, a in ((1, 1.0), (2, 0.25)):
                x[i:] += amp * a * np.exp(-t / 0.35) * np.sin(2 * np.pi * f * h * t)
    return x.astype("f4")


def _template():
    d = rises(levels(synth(repeat=1, noise=1e-3)))
    a = int(0.5 * FPS) - N // HOP - LAG           # 窓に最初の音が入り始めるところから
    p = d[a:a + SPAN]
    p = p - p.mean()
    return (p / np.sqrt((p ** 2).sum())).astype("f4")


TEMPLATE = _template()


def similarity(d):
    """鳴り始めの表 → 各コマから始まる1回分が見本にどれだけ似ているか(最大1)"""
    n = len(d) - SPAN + 1
    if n < 1:
        return np.zeros(0, "f4")
    d = d.astype("f4")
    w = np.lib.stride_tricks.as_strided(
        d, (n, SPAN, d.shape[1]), (d.strides[0],) + d.strides, writeable=False)
    num = np.array(w, "f4", order="C").reshape(n, -1).dot(TEMPLATE.ravel())
    c1 = np.concatenate([[0], np.cumsum(d.sum(1, dtype="f8"))])
    c2 = np.concatenate([[0], np.cumsum((d.astype("f8") ** 2).sum(1))])
    k = SPAN * d.shape[1]
    var = (c2[SPAN:] - c2[:-SPAN]) - (c1[SPAN:] - c1[:-SPAN]) ** 2 / k
    return num / np.sqrt(np.maximum(var, 20.0))     # 無音に近いところは低く出す


class Detector:
    """音を少しずつ feed() に渡すと、見つかった時刻(渡した音の先頭からの秒)を返す。
    need=2 なら2回続けて鳴ったとき、need=1 なら1回で確定"""

    def __init__(self, threshold=0.5, need=2, hold=30.0):
        self.th, self.need, self.hold = threshold, need, hold
        self.buf = np.zeros(0, "f4")        # まだ調べていない音
        self.lev = np.zeros((0, len(MIDI)), "f4")   # 直前までの強さ
        self.pos = 0                        # lev の先頭が何コマ目か
        self.hist = np.zeros(REPEAT + SLACK, "f4")
        self.last = -1e9
        self.best = 0.0                     # 最近いちばん高かった値(様子見用)

    def feed(self, x):
        self.buf = np.concatenate([self.buf, np.asarray(x, "f4")])
        n = (len(self.buf) - N) // HOP + 1
        if n < 1:
            return []
        self.lev = np.concatenate([self.lev, levels(self.buf)])
        self.buf = self.buf[n * HOP:].copy()
        if len(self.lev) < LAG + SPAN:
            return []
        s = similarity(rises(self.lev))
        start = self.pos + LAG
        self.lev = self.lev[len(s):].copy()
        self.pos += len(s)
        h = np.concatenate([self.hist, s])
        self.hist = h[-(REPEAT + SLACK):]
        if self.need >= 2:                  # 1.5秒前にも似た音があったか(弱い方で判定)
            w = np.lib.stride_tricks.as_strided(
                h, (len(s), 2 * SLACK + 1), (h.strides[0],) * 2, writeable=False)
            s = np.minimum(s, w.max(1))
        self.score = s
        self.best = max(self.best, float(s.max()))
        out = []
        for i in np.nonzero(s >= self.th)[0]:
            t = (start + i + SPAN + N // HOP) / float(FPS)      # 聞き終えた時刻
            if t - self.last > self.hold:
                out.append((t, float(s[i])))
            self.last = t                   # 鳴り続けている間は1件とみなす
        return out
