"""NHK総合の音を聞き続けて、チャイムを見つける(緊急地震速報・ニュース速報)。
緊急地震速報は chime.py、緊急警報放送の信号音は ewsfsk.py。ニュース速報は赤文字テロップの「ポーン」で見るか、
見本の音(wav)を指定すればそれと聞き比べる。"""
import queue, subprocess, threading, wave
import numpy as np
import chime


class Sample:
    """見本の音と同じ鳴り方をした所を見つける。feed() は (見本の音を聞き終えた秒, 似ている度合い) を返す"""

    def __init__(self, path, threshold=0.6, hold=60.0):
        with wave.open(path) as w:
            rate, ch = w.getframerate(), w.getnchannels()
            x = np.frombuffer(w.readframes(w.getnframes()), "<i2").astype("f4") / 32768
        x = x.reshape(-1, ch).mean(1)
        if rate != chime.RATE:          # 8000Hz に間引く(見本は 8000 の倍数の標本化周波数で用意する)
            x = x[::rate // chime.RATE]
        d = chime.rises(chime.levels(x.astype("f4")))
        p = d - d.mean()
        self.tpl = (p / np.sqrt((p ** 2).sum())).astype("f4")
        self.span = len(self.tpl)
        self.th, self.hold = threshold, hold
        self.buf = np.zeros(0, "f4")
        self.lev = np.zeros((0, len(chime.MIDI)), "f4")
        self.pos, self.last, self.best = 0, -1e9, 0.0

    def score(self, d):
        n = len(d) - self.span + 1
        if n < 1:
            return np.zeros(0, "f4")
        w = np.lib.stride_tricks.as_strided(d, (n, self.span, d.shape[1]), (d.strides[0],) + d.strides,
                                            writeable=False)
        num = np.array(w, "f4", order="C").reshape(n, -1).dot(self.tpl.ravel())
        c1 = np.concatenate([[0], np.cumsum(d.sum(1, dtype="f8"))])
        c2 = np.concatenate([[0], np.cumsum((d.astype("f8") ** 2).sum(1))])
        k = self.span * d.shape[1]
        var = (c2[self.span:] - c2[:-self.span]) - (c1[self.span:] - c1[:-self.span]) ** 2 / k
        return num / np.sqrt(np.maximum(var, 20.0))

    def feed(self, x):
        self.buf = np.concatenate([self.buf, x])
        n = (len(self.buf) - chime.N) // chime.HOP + 1
        if n < 1:
            return []
        self.lev = np.concatenate([self.lev, chime.levels(self.buf)])
        self.buf = self.buf[n * chime.HOP:].copy()
        if len(self.lev) < chime.LAG + self.span:
            return []
        s = self.score(chime.rises(self.lev).astype("f4"))
        start = self.pos + chime.LAG
        self.lev = self.lev[len(s):].copy()
        self.pos += len(s)
        self.best = max(self.best, float(s.max()) if len(s) else 0)
        out = []
        for i in np.nonzero(s >= self.th)[0]:
            t = (start + i + self.span + chime.N // chime.HOP) / float(chime.FPS)
            if t - self.last > self.hold:
                out.append((t, float(s[i])))
            self.last = t
        return out


class Listener:
    """TS を put() で渡すと、音を取り出して調べ、見つかったら found(種類, 似ている度合い) を呼ぶ"""

    def __init__(self, ffmpeg, found, log, eew_th=0.4, news_wav=None, news_th=0.6, rinji_wav=None, rinji_th=0.5, fsk=True, pon_need=4, siren=True):
        self.ffmpeg, self.found, self.log = ffmpeg, found, log
        self.dets = {}
        if eew_th is not None:                  # 緊急地震速報のチャイム
            self.dets["eew"] = chime.Detector(eew_th, 2)
        if rinji_wav:                           # NHK の臨時放送チャイム(鉄琴の旋律、ラ・ド#・ミが中心、約5秒)
            try:
                self.dets["rinji"] = Sample(rinji_wav, rinji_th, hold=60)
            except Exception as e:
                log(f"臨時放送チャイムの見本を読めません: {e!r}(臨時放送チャイムは調べません)")
        if news_wav == "no":
            pass
        elif news_wav:
            try:
                self.dets["news"] = Sample(news_wav, news_th)
            except Exception as e:
                log(f"ニュース速報の見本の音を読めません: {e!r}(ニュース速報は調べません)")
        else:                                   # 見本が無ければ、赤文字テロップの「ポーン」で見る
            self.dets["news"] = Pon(need=pon_need)
        if siren:                               # 国民保護サイレン(高さが滑らかに上がり下がりする音)
            self.dets["siren"] = Siren()
        if fsk:                                 # 緊急警報放送の信号音(640/1024Hz の FSK)を音で読む
            self.dets["ews_audio"] = Fsk()
        self.q = queue.Queue(maxsize=400)       # 約20秒分。あふれたら捨てる(録画を止めないため)

    def start(self):
        threading.Thread(target=self.run, daemon=True).start()

    def put(self, b):
        try:
            self.q.put_nowait(b)
        except queue.Full:
            pass

    def run(self):
        while True:
            try:
                self.once()
            except Exception as e:
                self.log(f"チャイムの聞き取りのエラー: {e!r}(やり直します)")
            threading.Event().wait(5)

    def once(self):
        p = subprocess.Popen([self.ffmpeg, "-nostdin", "-v", "quiet", "-dual_mono_mode", "main",
                              "-f", "mpegts", "-i", "pipe:0", "-map", "0:a:0", "-ac", "1",
                              "-ar", str(chime.RATE), "-f", "s16le", "pipe:1"],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE)

        def pump():
            try:
                while True:
                    p.stdin.write(self.q.get())
            except Exception:
                p.kill()
        threading.Thread(target=pump, daemon=True).start()
        try:
            while True:
                b = p.stdout.read(chime.RATE * 2)       # 1秒ずつ
                if not b:
                    raise OSError("音の取り出しが止まりました")
                x = np.frombuffer(b[:len(b) // 2 * 2], "<i2").astype("f4") / 32768
                for k, d in self.dets.items():
                    for _, s in d.feed(x):
                        self.found(k, s)
        finally:
            p.kill()
            p.wait()


class Ews:
    """緊急警報放送を見つける。番組の案内(PMT)に入る「緊急情報記述子」(0xFC)の開始・終了の印を見る。
    feed() に TS を渡すと、変わったときに (on・end・off, 第1種なら1・第2種なら2) を返す。
    end は記述子があって印が「終了」のとき(試験放送はこの形で来る)、off は記述子が無くなったとき"""

    def __init__(self):
        self.pmt, self.on, self.buf = None, False, {}

    def feed(self, b):
        out = []
        for i in range(0, len(b) - 187, 188):
            p = b[i:i + 188]
            if p[0] != 0x47:
                continue
            pid = ((p[1] & 0x1F) << 8) | p[2]
            if pid != 0 and pid != self.pmt:
                continue
            if not p[1] & 0x40 or not p[3] & 0x10:     # 区切りの頭だけ見る(PMT は1パケットに収まる)
                continue
            k = 4 + (1 + p[4] if p[3] & 0x20 else 0)    # 調整欄を飛ばす
            if k >= 188:
                continue
            s = p[k + 1 + p[k]:]                        # 先頭の指し位置を飛ばす
            if len(s) < 12:
                continue
            n = ((s[1] & 0x0F) << 8) | s[2]
            if pid == 0 and s[0] == 0:
                for j in range(8, min(3 + n - 4, len(s) - 3), 4):
                    if (s[j] << 8) | s[j + 1]:
                        self.pmt = ((s[j + 2] & 0x1F) << 8) | s[j + 3]
            elif pid == self.pmt and s[0] == 2:
                pil = ((s[10] & 0x0F) << 8) | s[11]
                d, k, on, lv = s[12:12 + pil], 0, False, 0
                while k + 2 <= len(d):
                    if d[k] == 0xFC:
                        x = d[k + 2:k + 2 + d[k + 1]]
                        if len(x) >= 3:
                            st = "on" if x[2] & 0x80 else "end"
                            if on != "on":
                                on, lv = st, 2 if x[2] & 0x40 else 1
                    k += 2 + d[k + 1]
                if on != self.on:
                    self.on = on
                    out.append((on or "off", lv))
        return out


class Pon:
    """NHK の赤文字テロップ(地震の震度速報・重大ニュース)の「ポーン」を見つける。
    約523Hz(ド)の鐘のような音が約1秒おきに4回鳴る(実際の放送の音で測った)。
    同じ高さで0.6秒以上響き、その間ほぼずっとドがいちばん強い鳴り始めが、0.85〜1.15秒おきに3回続いたら1件
    (天気のコーナーの音楽のドに反応したため、いちばん強いことも条件にした)。feed() は [(秒, 回数)] を返す"""
    R, N, H = 8000, 1024, 80

    def __init__(self, need=3, hold=30.0):
        self.need, self.hold = need, hold
        self.x = np.zeros(0, "f4")
        self.t = 0.0            # self.x の先頭が何秒目か
        self.ons = []           # 見つけた鳴り始め(秒)
        self.last = -1e9
        f = np.fft.rfftfreq(self.N, 1.0 / self.R)
        self.tone, self.side = (f > 510) & (f < 545), (f > 300) & (f < 900)
        self.band = (f > 100) & (f < 2000)
        self.top = np.nonzero(self.tone[self.band])[0]       # 100〜2000Hz の中での、ドの位置
        self.win = np.hanning(self.N).astype("f4")

    def feed(self, x):
        self.x = np.concatenate([self.x, x])
        if len(self.x) < self.R * 3:
            return []
        N, H, R = self.N, self.H, self.R
        n = (len(self.x) - N) // H + 1
        fr = np.lib.stride_tricks.as_strided(self.x, (n, N), (self.x.strides[0] * H, self.x.strides[0]), writeable=False)
        S = np.abs(np.fft.rfft(fr * self.win, axis=1))
        tone = S[:, self.tone].max(1)
        ratio = tone / (np.median(S[:, self.side], 1) + 1e-3)
        lt = np.log(tone + 1e-3)
        dom = np.isin(S[:, self.band].argmax(1), self.top)  # ドがいちばん強い(音楽の中のドと分ける)
        for i in range(10, n - 60):                     # 後ろ0.6秒は次に回す(響きを確かめるため)
            if lt[i] - lt[i - 10] > 1.5 and ratio[i] > 8 and (ratio[i:i + 60] > 5).mean() >= 0.9 \
                    and dom[i:i + 60].mean() >= 0.8:
                t = self.t + i * H / R
                if not self.ons or t - self.ons[-1] > 0.5:
                    self.ons.append(t)
        keep = (n - 70) * H                             # 調べ終えた分を捨てる(少し重ねて残す)
        self.x = self.x[keep:].copy()
        self.t += keep / R
        self.ons = [t for t in self.ons if t > self.t - 6]
        out = []
        o = self.ons
        for i in range(len(o)):
            k = i
            while k + 1 < len(o) and 0.85 < o[k + 1] - o[k] < 1.15:
                k += 1
            if k - i + 1 >= self.need and o[i] - self.last > self.hold:
                out.append((o[k] + 0.6, k - i + 1))
                self.last = o[i]
        return out


class Fsk:
    """緊急警報放送の信号音を読む(ewsfsk.py)。feed は [(秒, 情報)] を返す。
    情報は {"kind": start1/start2/end, "count", "date", "area"}"""

    def __init__(self):
        import ewsfsk
        self.d = ewsfsk.Detector()

    def feed(self, x):
        return [(t, dict(info, kind=k)) for t, k, info in self.d.feed(x)]


class Siren:
    """国民保護サイレン(音の高さが数秒かけて滑らかに上がり、また下がる)を見つける。
    0.1秒ごとに、1秒前と今の音の並び(150〜1500Hz、1/48オクターブ刻み)をずらして比べ、全体が同じ向きに
    2刻み以上ずれていて形がよく似ていれば「滑っている」とする。30秒の中で上り2.5秒以上・下り2.5秒以上、
    合わせて8秒以上滑っていたら知らせる。feed は [(秒, 滑っていた秒数)]"""
    N, HOP, BPO = 4096, 800, 48

    def __init__(self, total=8.0, each=2.5, window=30.0, hold=120.0, min_corr=0.8):
        self.total, self.each, self.window, self.hold, self.min_corr = total, each, window, hold, min_corr
        fr = np.fft.rfftfreq(self.N, 1 / chime.RATE)
        edges = 150 * 2 ** (np.arange(0, int(np.log2(10) * self.BPO) + 2) / self.BPO)
        self.starts = np.searchsorted(fr, edges[:-1])
        self.stop = np.searchsorted(fr, edges[-1])
        self.win = np.hanning(self.N).astype("f4")
        self.buf, self.t, self.frames, self.glide, self.last, self.best = np.zeros(0, "f4"), 0.0, [], [], -1e9, 0.0

    def spec(self, x):
        s = np.abs(np.fft.rfft(x * self.win)) ** 2
        v = np.maximum.reduceat(s[:self.stop], self.starts)
        l = np.log(v + 1e-9)
        l -= l.mean()
        return l / (np.sqrt((l * l).sum()) + 1e-9), np.sqrt(s.mean())

    def feed(self, x):
        self.buf = np.concatenate([self.buf, np.asarray(x, "f4")])
        out = []
        while len(self.buf) >= self.N:
            l, rms = self.spec(self.buf[:self.N])
            self.buf = self.buf[self.HOP:]
            self.t += self.HOP / chime.RATE
            self.frames.append((l, rms))
            if len(self.frames) <= 10:
                continue
            (a, ra), (b, rb) = self.frames.pop(0), self.frames[-1]
            if min(ra, rb) < 0.005:
                continue
            n = len(a)
            cs = [(float(a[max(0, -k):n - max(0, k)] @ b[max(0, k):n - max(0, -k)]), k) for k in range(-12, 13)]
            c, k = max(cs)
            if c >= self.min_corr and abs(k) >= 2:
                self.glide.append((self.t, 1 if k > 0 else -1))
            self.glide = [g for g in self.glide if g[0] > self.t - self.window]
            up = sum(1 for g in self.glide if g[1] > 0) * self.HOP / chime.RATE
            dn = sum(1 for g in self.glide if g[1] < 0) * self.HOP / chime.RATE
            self.best = max(self.best, min(up + dn, 3 * min(up, dn)))
            if up >= self.each and dn >= self.each and up + dn >= self.total and self.t - self.last > self.hold:
                self.last = self.t
                out.append((round(self.t, 1), round(up + dn, 1)))
        return out
