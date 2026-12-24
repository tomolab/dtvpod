"""epg: ワンセグの電波に入っている番組情報(L-EIT、PID 0x27)を読んで、番組表にする。
標準ライブラリだけで動く(Python 3.8)。

ワンセグには何日も先までの番組表は無く、L-EIT に「今」と、その後の数時間ぶん(局によって2〜5時間ほど)が
入っている。受けるたびに足し、時刻が重なる古い番組は消す(放送の延長・差し替えに合わせる)。
ロゴは入っていない。

番組1つは次の辞書で表す:
  id     番組の番号(ネットワーク・サービス・イベントの番号をつないだ整数)
  start  始まる時刻(秒)      dur   長さ(秒)
  name   番組名(囲み文字つき)  desc  説明      genre  ジャンル(大分類の番号)"""
import datetime, json, os, threading, time
from pathlib import Path

import caption as C

PID = 0x27


def crc32(b):
    c = 0xFFFFFFFF
    for x in b:
        c ^= x << 24
        for _ in range(8):
            c = (c << 1) ^ 0x04C11DB7 if c & 0x80000000 else c << 1
            c &= 0xFFFFFFFF
    return c


def text(b):
    """番組情報の文字(ARIB の 8 単位符号。初期値は G0 漢字・G1 英数・G2 ひらがな・G3 カタカナ、GL=G0、GR=G2)"""
    g = [(C.KANJI, 2), (C.ALNUM, 1), (C.HIRA, 1), (C.KATA, 1)]
    gl, gr, single, out, i, n = 0, 2, None, [], 0, len(b)
    while i < n:
        c = b[i]
        if 0x21 <= c <= 0x7E or 0xA1 <= c <= 0xFE:
            kind, size = g[single if single is not None else (gl if c < 0x80 else gr)]
            single = None
            out.append(C.char(kind, c & 0x7F, b[i + 1] & 0x7F if size == 2 and i + 1 < n else 0))
            i += size
            continue
        i += 1
        if c in (0x20, 0xA0):
            out.append(" ")
        elif c in (0x0A, 0x0D):
            out.append("\n")
        elif c == 0x0F:
            gl = 0
        elif c == 0x0E:
            gl = 1
        elif c == 0x19:
            single = 2
        elif c == 0x1D:
            single = 3
        elif c == 0x1B:
            i, gl, gr = C.escape(b, i, g, gl, gr)
    return "".join(out)


def _bcd(x):
    return (x >> 4) * 10 + (x & 15)


def _start(b):
    """MJD + BCD(日本時間)→ 秒。未定なら None"""
    if b[2:5] == b"\xff\xff\xff":
        return None
    d = datetime.date(1858, 11, 17) + datetime.timedelta(days=b[0] << 8 | b[1])
    return time.mktime((d.year, d.month, d.day, _bcd(b[2]), _bcd(b[3]), _bcd(b[4]), 0, 0, -1))


def events(sec):
    """EIT のセクション → (サービスID, ネットワークID, [番組の辞書])"""
    sid, nid = sec[3] << 8 | sec[4], sec[10] << 8 | sec[11]
    end = 3 + ((sec[1] & 15) << 8 | sec[2]) - 4
    k, out = 14, []
    while k + 12 <= end:
        eid = sec[k] << 8 | sec[k + 1]
        st = _start(sec[k + 2:k + 7])
        du = sec[k + 7:k + 10]
        dur = None if du == b"\xff\xff\xff" else _bcd(du[0]) * 3600 + _bcd(du[1]) * 60 + _bcd(du[2])
        dl = (sec[k + 10] & 15) << 8 | sec[k + 11]
        d, j, p = sec[k + 12:k + 12 + dl], 0, {"event": eid, "name": "", "desc": "", "genre": 15}
        while j + 2 <= len(d):
            tag, ln = d[j], d[j + 1]
            q = d[j + 2:j + 2 + ln]
            if tag == 0x4D and len(q) >= 5:             # 短形式イベント記述子(番組名と説明)
                nl = q[3]
                p["name"] = text(q[4:4 + nl])
                if 4 + nl < len(q):
                    p["desc"] = text(q[5 + nl:5 + nl + q[4 + nl]])
            elif tag == 0x54 and len(q) >= 2:           # ジャンル
                p["genre"] = q[0] >> 4
            j += 2 + ln
        if st is not None and dur:
            p.update(start=int(st), dur=dur)
            out.append(p)
        k += 12 + dl
    return sid, nid, out


def program_id(nid, sid, event):
    return nid << 32 | sid << 16 | event


class Sections:
    """TS → 指定した PID のセクション(CRC を確かめたもの)"""

    def __init__(self, pid=PID):
        self.pid, self.buf, self.rest = pid, None, b""

    def feed(self, block):
        block = self.rest + block
        n = len(block) - len(block) % 188
        self.rest = block[n:]
        for o in range(0, n, 188):
            p = block[o:o + 188]
            if p[0] != 0x47 or ((p[1] & 31) << 8 | p[2]) != self.pid or not p[3] & 0x10:
                continue
            k = 4 + (1 + p[4] if p[3] & 0x20 else 0)
            if k >= 188:
                continue
            pay = p[k:]
            if p[1] & 0x40:
                ptr = pay[0]
                if self.buf is not None:
                    self.buf += pay[1:1 + ptr]
                    yield from self._flush()
                self.buf = bytearray(pay[1 + ptr:])
            elif self.buf is not None:
                self.buf += pay
            yield from self._flush()

    def _flush(self):
        while self.buf and len(self.buf) >= 3 and self.buf[0] != 0xFF:
            n = 3 + ((self.buf[1] & 15) << 8 | self.buf[2])
            if len(self.buf) < n:
                return
            s = bytes(self.buf[:n])
            del self.buf[:n]
            if crc32(s) == 0:
                yield s
        if self.buf is not None and (not self.buf or self.buf[0] == 0xFF):
            self.buf = None


class Store:
    """局ごとの番組表。stations: {ワンセグのサービスID: 局ID}。path に保存して、再起動しても残す。
    hours: 受けた時刻からこの時間より先に始まる番組は入れない(番組表を軽くする。0 なら絞らない)"""

    def __init__(self, stations, path, hours=8):
        self.by_sid, self.path, self.lock = stations, Path(path), threading.Lock()
        self.hours = hours
        self.data, self.seen, self.dirty, self.saved = {}, {}, False, 0
        try:
            d = json.loads(self.path.read_text(encoding="utf-8"))
            self.data, self.seen = d.get("programs", {}), d.get("seen", {})
        except (OSError, ValueError):
            pass

    def add(self, sec):
        if sec[0] not in (0x4E, 0x4F):
            return
        sid, nid, ps = events(sec)
        st = self.by_sid.get(sid)
        if not st or not ps:
            return
        now = time.time()
        with self.lock:
            L = self.data.setdefault(st, [])
            for p in ps:
                pid = program_id(nid, sid, p.pop("event"))
                if self.hours and p["start"] > now + self.hours * 3600:
                    # 入れないが、同じ番組の古い情報があれば外す(放送が先へ移った)
                    L[:] = [q for q in L if q["id"] != pid]
                    continue
                p["id"] = pid
                a, e = p["start"], p["start"] + p["dur"]
                # 同じ番組の古い情報と、時刻が重なる別の番組(差し替え・延長で消えたもの)を外す
                L[:] = [q for q in L if q["id"] != p["id"]
                        and not (q["start"] < e and a < q["start"] + q["dur"])]
                L.append(p)
            L[:] = sorted((q for q in L if q["start"] + q["dur"] > now - 3600), key=lambda q: q["start"])
            self.seen[st] = now
            self.dirty = True
        if now - self.saved > 60:
            self.save()

    def save(self):
        with self.lock:
            if not self.dirty:
                return
            s = json.dumps({"programs": self.data, "seen": self.seen}, ensure_ascii=False)
            self.dirty, self.saved = False, time.time()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        w = Path(str(self.path) + ".tmp")
        w.write_text(s, encoding="utf-8")
        os.replace(w, self.path)

    def programs(self, st):
        with self.lock:
            return [dict(p) for p in self.data.get(st, [])]

    def program(self, pid):
        with self.lock:
            for L in self.data.values():
                for p in L:
                    if p["id"] == pid:
                        return dict(p)
        raise KeyError(pid)


if __name__ == "__main__":      # 確認用: python3 epg.py 録画.ts … で番組情報を表示
    import sys
    seen = set()
    for f in sys.argv[1:]:
        sec = Sections()
        with open(f, "rb") as fp:
            for b in iter(lambda: fp.read(188 * 1000), b""):
                for s in sec.feed(b):
                    if s[0] not in (0x4E, 0x4F):
                        continue
                    sid, nid, ps = events(s)
                    for p in ps:
                        k = (sid, p["event"], p["start"], p["dur"])
                        if k not in seen:
                            seen.add(k)
                            print(sid, time.strftime("%m/%d %H:%M", time.localtime(p["start"])), p["dur"] // 60, "分", p["name"])
