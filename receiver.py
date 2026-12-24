"""受信の入口。「局を指定すると放送データ(TS)が流れてくる」ことだけを受け持つ。
Airspy Mini 1台でワンセグを受ける。受信そのものは、別に入れる airspy-oneseg の oneseg_record.py を
別のプロセスで動かし、TS をパイプで受け取る。
  open(station)        読み出し口(read と with が使えるもの)
  programs(station)    番組表(epg.py の辞書のリスト)
  program(pid)         番組1つの最新の情報"""
import atexit, collections, os, queue, signal, subprocess, threading, time
from pathlib import Path

import epg

Station = collections.namedtuple("Station", "id name ch sid")


def load_stations(path):
    L = collections.OrderedDict()
    for ln in Path(path).read_text(encoding="utf-8").splitlines():
        t = ln.split("#", 1)[0].split()
        if len(t) == 4:
            L[t[0]] = Station(t[0], t[1], int(t[2]), int(t[3]))
    return L


class ServiceFilter:
    """チャンネルの TS から、1つの局(サービス)の分だけを残す。ワンセグの局の案内(PMT)は PID 0x1FC8〜0x1FCF に
    決まっていて、局の一覧(PAT)は数秒おきにしか来ないので、PMT の番組番号で局を見分け、その局だけの PAT を
    作って PMT の前に入れる(元の PAT は捨てる)。同じチャンネルに局が2つあること(MX の 16ch)があるため"""

    def __init__(self, sid):
        self.sid, self.pmt, self.keep, self.tsid, self.cc, self.rest = sid, None, set(), 0, 0, b""

    @staticmethod
    def _section(pkt):
        if not pkt[1] & 0x40 or not pkt[3] & 0x10:
            return None
        o = 4 + (1 + pkt[4] if pkt[3] & 0x20 else 0)
        if o >= 188:
            return None
        o += 1 + pkt[o]
        return pkt[o:]

    def _pat(self):
        body = bytes([0, 0xB0, 13, self.tsid >> 8, self.tsid & 255, 0xC1, 0, 0,
                      self.sid >> 8, self.sid & 255, 0xE0 | self.pmt >> 8, self.pmt & 255])
        body += epg.crc32(body).to_bytes(4, "big")
        h = bytes([0x47, 0x40, 0x00, 0x10 | self.cc, 0])
        self.cc = (self.cc + 1) & 15
        return (h + body).ljust(188, b"\xff")

    def feed(self, b):
        b = self.rest + b
        n = len(b) - len(b) % 188
        self.rest, out = b[n:], bytearray()
        for o in range(0, n, 188):
            pkt = b[o:o + 188]
            if pkt[0] != 0x47:
                continue
            pid = (pkt[1] & 31) << 8 | pkt[2]
            if pid == 0:
                s = self._section(pkt)
                if s and len(s) > 8 and s[0] == 0:
                    self.tsid = s[3] << 8 | s[4]
                continue
            if 0x1FC8 <= pid <= 0x1FCF or pid == self.pmt:
                s = self._section(pkt)
                if s and len(s) > 12 and s[0] == 2 and (s[3] << 8 | s[4]) == self.sid:
                    self.pmt = pid
                    end = min(3 + ((s[1] & 15) << 8 | s[2]) - 4, len(s))
                    keep = {(s[8] & 31) << 8 | s[9]}                         # PCR
                    k = 12 + ((s[10] & 15) << 8 | s[11])
                    while k + 5 <= end:
                        keep.add((s[k + 1] & 31) << 8 | s[k + 2])
                        k += 5 + ((s[k + 3] & 15) << 8 | s[k + 4])
                    self.keep = keep
                    out += self._pat()
                if pid == self.pmt:
                    out += pkt
            elif pid in self.keep or 0x10 <= pid <= 0x14 or pid == 0x27:   # 映像・音声・字幕・PCR、局と番組の情報・時刻、ワンセグの番組情報
                out += pkt
        return bytes(out)


class Guard:
    """Airspy を使わない時間と、受信中の CPU の余裕を見る。
    - AVOID_TIMES に書いた時間は使わない
    - 受信中に CPU の空きが MIN_IDLE % 未満の状態が2回続いたら止めて、HEALTH_PAUSE 分は使わない"""

    def __init__(self, conf, log):
        # 「2027-01-04T11:50-12:05」を空白区切りで並べる
        self.windows = []       # [(始まり, 終わり, 理由)]
        for x in conf.get("AVOID_TIMES", "").split():
            try:
                d, t = x.split("T", 1)
                a, e = (time.mktime(time.strptime(d + " " + v, "%Y-%m-%d %H:%M")) for v in t.split("-", 1))
                self.windows.append((a, e if e > a else e + 86400, f"設定した時間({d} {t.replace('-', '〜')})"))
            except ValueError:
                log(f"AVOID_TIMES を読めません: {x}")
        self.min_idle = float(conf.get("MIN_IDLE") or "0")
        self.pause_len = float(conf.get("HEALTH_PAUSE") or "30") * 60
        self.pause, self.low, self.cpu = (0, ""), 0, None

    def until(self):
        """使えない時間が終わる時刻(続きの予定もつなげる)。いま使えるなら None"""
        now = time.time()
        end = self.pause[0] if now < self.pause[0] else now
        for a, e, _ in sorted(self.windows):
            if a <= end < e:
                end = e
        return end if end > now else None

    def busy(self):
        """いま Airspy を使ってはいけなければ、その理由。よければ None"""
        now = time.time()
        if now < self.pause[0]:
            return self.pause[1]
        for a, e, why in self.windows:
            if a <= now < e:
                return why
        return None

    def _idle(self):
        with open("/proc/stat") as f:
            v = [int(x) for x in f.readline().split()[1:]]
        idle, total = v[3] + v[4], sum(v)
        old, self.cpu = self.cpu, (idle, total)
        if not old or total == old[1]:
            return 100.0
        return 100.0 * (idle - old[0]) / (total - old[1])

    def health(self):
        """受信中に呼ぶ。CPU の余裕が無ければ、止める理由を返す"""
        if self.min_idle <= 0:
            return None
        idle = self._idle()
        self.low = self.low + 1 if idle < self.min_idle else 0
        if self.low < 2:
            return None
        why = f"CPU の空きが {idle:.0f}% しかない"
        self.pause, self.low = (time.time() + self.pause_len, why), 0
        return why

    def reset(self):
        """受信を始めるときに、CPU を測り直す"""
        self.low, self.cpu = 0, None
        self._idle()


class _Tuner:
    """Airspy 1台を、同じチャンネルを見たい読み手で分け合う。
    読み手の強さ: 録画・ライブ視聴(強い)> 番組情報の巡回(scan)> 速報の見張り(weak。速報を録っていない間だけ譲る)。
    別のチャンネルを強い読み手が求めたら、譲れる読み手を切って受け直す。譲れない読み手がいればエラー"""

    def __init__(self, conf, log, store):
        self.conf, self.log, self.store, self.lock = conf, log, store, threading.Lock()
        self.proc, self.ch, self.readers, self.idle = None, None, [], None
        self.guard = Guard(conf, log)
        self.paused = None

    def start(self):
        atexit.register(self.shutdown)
        threading.Thread(target=self.watch, daemon=True).start()

    def watch(self):
        """使わない時間になったり、CPU の余裕が無くなったりしたら、受信中でも止める(録画も切れる)"""
        while True:
            with self.lock:
                running = self.proc is not None and self.proc.poll() is None
            why = self.guard.health() if running else None
            if why:
                self.log(f"{why}。受信を止め、しばらく使いません")
            why = why or self.guard.busy()
            if why and why != self.paused:
                self.log(f"{why} のため Airspy を使いません")
            elif not why and self.paused:
                self.log(f"{self.paused} が明けたので Airspy を使えます")
            self.paused = why
            if why:
                with self.lock:
                    rs, p = self.readers, self.proc
                    self.readers, self.proc = [], None
                for r in rs:
                    r.kick()
                if p and p.poll() is None:
                    self._end(p)
            time.sleep(30)

    def shutdown(self):
        """dtvpod が終わるときに受信のプロセスを止める(Airspy を開いたまま残さない)"""
        p = self.proc
        if p and p.poll() is None:
            self._end(p)

    def python(self):
        return os.path.expanduser(self.conf.get("ONESEG_PYTHON") or "python3")

    def script(self):
        f = Path(self.conf.get("ONESEG_RECORD") or "oneseg_record.py").expanduser()
        if not f.is_file():
            raise OSError("受信コマンド oneseg_record.py が見つかりません(dtvpod.conf の ONESEG_RECORD)")
        return f

    def cmd(self, ch, fd):
        c = self.conf
        a = [self.python(), str(self.script()), "--ch", str(ch), "-q"]
        if c.get("AIRSPY_SERIAL"):
            a += ["--serial", c["AIRSPY_SERIAL"]]
        if c.get("RAW_FILE"):                  # 試験用: Airspy を使わず、記録した電波のファイルを読む
            a += ["--raw-file", c["RAW_FILE"]]
        for k in ("lna", "mix", "vga"):
            if c.get("GAIN_" + k.upper()):
                a += ["--" + k, c["GAIN_" + k.upper()]]
        return a + ["-o", f"/dev/fd/{fd}"]     # TS はパイプで受け取る

    def env(self):
        e, c = dict(os.environ), self.conf
        py = Path(self.python())
        if py.is_absolute():                       # conda などの環境の Python なら、その環境のものを先に使う
            e["PATH"] = str(py.parent) + ":" + e.get("PATH", "")
            lib = py.parent.parent / "lib/libairspy.so.0"
            if lib.is_file():
                e["ONESEG_LIBAIRSPY"] = str(lib)
        if c.get("LIBAIRSPY"):
            e["ONESEG_LIBAIRSPY"] = c["LIBAIRSPY"]
        if c.get("PROTECT_SERIALS"):
            e["ONESEG_PROTECT_SERIALS"] = c["PROTECT_SERIALS"]
        return e

    @staticmethod
    def _yields(r, joiner):
        if r.kind == "scan":
            return joiner.kind == "strong"
        if r.kind == "weak":
            return joiner.kind in ("strong", "scan") and r.weak()
        return False

    def join(self, ch, rd):
        why = self.guard.busy()
        if why:
            raise OSError(f"{why} のため Airspy を使いません")
        old = None
        with self.lock:
            if self.idle:
                self.idle.cancel()
                self.idle = None
            if self.proc and self.proc.poll() is None and self.ch != ch:
                if not all(self._yields(r, rd) for r in self.readers):
                    raise OSError(f"{self.ch}ch を受信中のため {ch}ch は受けられません(Airspy は1台)")
                for r in self.readers:
                    r.kick()
                self.readers, old = [], self.proc
                self.proc = None
                if rd.kind != "scan":
                    self.log(f"{self.ch}ch から {ch}ch に切り替えます")
        if old:
            self._end(old)
        with self.lock:
            if self.proc and self.proc.poll() is None and self.ch != ch:
                raise OSError(f"{self.ch}ch を受信中です")
            if not self.proc or self.proc.poll() is not None:
                self.guard.reset()
                script = self.script()
                r, w = os.pipe()
                if rd.kind != "scan":
                    self.log(f"{ch}ch の受信を始めます")
                try:
                    self.proc = subprocess.Popen(self.cmd(ch, w), env=self.env(), pass_fds=(w,), stdin=subprocess.DEVNULL,
                                                 stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                                 cwd=str(script.parent))
                except OSError:
                    os.close(r)
                    raise
                finally:
                    os.close(w)
                self.ch = ch
                threading.Thread(target=self.pump, args=(self.proc, r), daemon=True).start()
                threading.Thread(target=self.errors, args=(self.proc,), daemon=True).start()
            self.readers.append(rd)

    def errors(self, p):
        for ln in p.stderr:
            t = ln.decode("utf-8", "replace").strip()
            if t and "buffer_double_mapped" not in t and "VITERBI" not in t:
                self.log("受信: " + t[:200])

    def pump(self, p, fd):
        sec = epg.Sections()
        with os.fdopen(fd, "rb", buffering=0) as f:
            while True:
                b = f.read(188 * 256)
                if not b:
                    break
                try:
                    for s in sec.feed(b):
                        self.store.add(s)
                except Exception as e:
                    self.log(f"番組情報の読み取りエラー {e!r}")
                    sec = epg.Sections()
                with self.lock:
                    rs = [r for r in self.readers] if self.proc is p else []
                for rd in rs:
                    rd.put(b)
        p.wait()
        with self.lock:
            rs = [r for r in self.readers] if self.proc is p else []
        for rd in rs:
            rd.put(None)                        # 終わりの印

    def leave(self, rd):
        with self.lock:
            if rd in self.readers:
                self.readers.remove(rd)
            if not self.readers and self.proc and self.proc.poll() is None:
                # すぐにつなぎ直す読み手のために少し待ってから止める
                self.idle = threading.Timer(5, self.stop)
                self.idle.daemon = True
                self.idle.start()

    def _end(self, p):
        p.send_signal(signal.SIGINT)
        try:
            p.wait(10)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()

    def stop(self):
        with self.lock:
            if self.readers or not self.proc or self.proc.poll() is not None:
                return
            p, self.proc = self.proc, None
        self._end(p)

    def busy(self):
        with self.lock:
            return [r.kind for r in self.readers]


class _Reader:
    """read() と with が使える読み出し口"""

    def __init__(self, tuner, ch, sid, kind="strong", weak=None):
        self.t, self.kind, self.weak = tuner, kind, weak or (lambda: True)
        self.q, self.f, self.done, self.buf = queue.Queue(maxsize=2000), ServiceFilter(sid), False, b""
        tuner.join(ch, self)

    def put(self, b):
        try:
            self.q.put_nowait(b)
        except queue.Full:                      # 読み手が遅いときは古い分を捨てる
            try:
                self.q.get_nowait()
                self.q.put_nowait(b)
            except (queue.Empty, queue.Full):
                pass

    def kick(self):
        """ほかの読み手にチャンネルを譲るので切る(read は b"" を返す)"""
        self.put(None)

    def read(self, n=-1):
        while not self.buf and not self.done:
            try:
                b = self.q.get(timeout=15)
            except queue.Empty:
                raise OSError("受信データが来ません")
            if b is None:
                self.done = True
            else:
                self.buf = self.f.feed(b)
        if n is None or n < 0:
            n = len(self.buf)
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def close(self):
        if self.t:
            self.t.leave(self)
            self.t = None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


class Receiver:
    """- 放送: 同時に受けられるのは1つのチャンネルだけ(同じチャンネルなら何か所からでも読める)
    - 番組表: ワンセグの番組情報(L-EIT)。受けている間はいつも読み、ほかの局は SCAN_MINUTES ごとに
      空いていれば SCAN_SECONDS 秒ずつ巡回して集める(数時間先までしか入っていない)"""

    def __init__(self, conf, stations, log=print, scan=True):
        self.log, self.st = log, stations
        base = Path(__file__).parent
        self.store = epg.Store({st.sid: st.id for st in stations.values()},
                               conf.get("EPG_FILE") or base / "epg" / "programs.json",
                               float(conf.get("EPG_HOURS") or "8"))
        self.tuner = _Tuner(conf, log, self.store)
        self.scan_min = float(conf.get("SCAN_MINUTES") or "30")
        self.scan_sec = float(conf.get("SCAN_SECONDS") or "20")
        self.tried = {}         # チャンネル → 巡回で最後に試した時刻
        if scan:
            self.tuner.start()
            if self.scan_min > 0:
                threading.Thread(target=self.scan, daemon=True).start()

    def open(self, st, weak=None):
        """weak を渡すと速報の見張り用: weak() が真の間は、ほかの読み手にチャンネルを譲る"""
        return _Reader(self.tuner, st.ch, st.sid, "weak" if weak else "strong", weak)

    def programs(self, st):
        if st.id not in self.store.seen:
            raise OSError("まだこの局の番組情報を受けていません")
        return self.store.programs(st.id)

    def program(self, pid):
        return self.store.program(pid)

    def scan(self):
        """番組情報を集めるために、空いている時間にチャンネルを巡回する。1分ごとに、番組情報が
        SCAN_MINUTES 分より古いチャンネルを1つだけ SCAN_SECONDS 秒受ける(古い順)。
        Airspy が空いた時間にすぐ集められ、速報の見張りが途切れるのも1回に1チャンネル分だけで済む"""
        time.sleep(60)
        while True:
            try:
                self.scan_once()
            except Exception as e:
                self.log(f"巡回のエラー {e!r}")
            time.sleep(60)

    def scan_once(self):
        chs = {}
        for st in self.st.values():
            chs.setdefault(st.ch, []).append(st.id)
        now = time.time()
        # チャンネルごとに、いちばん古い局の受けた時刻。古い順に並べる
        # 受けられなかったチャンネル(同期できない等)ばかり試さないよう、試した時刻も数える
        old = sorted((max(self.tried.get(ch, 0), min(self.store.seen.get(s, 0) for s in sids)), ch, sids)
                     for ch, sids in chs.items())
        for t, ch, sids in old:
            if now - t < self.scan_min * 60:
                break
            if self.tuner.guard.busy():
                return
            try:
                with _Reader(self.tuner, ch, self.st[sids[0]].sid, "scan") as r:
                    self.tried[ch] = time.time()
                    end = time.time() + self.scan_sec
                    while time.time() < end and r.read(188 * 64):
                        pass
                self.store.save()
            except OSError:
                pass            # 録画中などで使えないときは、次の回に回す
            return
