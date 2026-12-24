"""ライブ視聴。局の放送を受けながら、iPhone で再生できる形(HLS: 数秒ずつの小さなファイルと目次)に包み直す。
映像は作り直さずそのまま、音声だけ AAC に直す(途中で音声の形式が変わることがあるため)。
字幕は ffmpeg が読めないので、受けた放送を caption.py にも渡し、届いた時刻つきで並べる。
見ている人がいなくなったら(目次が IDLE 秒取りに来なければ)止める。録画とは別に受けるので、録画には影響しない。"""
import datetime, math, os, re, shutil, subprocess, threading, time
from pathlib import Path

import caption

IDLE = 40          # この秒数、見ている人がいなければ止める
SEG = 2            # 1つのファイルの長さ(秒)。短いほど遅れが小さい


class Session:
    def __init__(self, owner, st):
        self.o, self.st = owner, st
        # 止めてすぐ同じ局を見始めても、前の後片付けが新しい分を消さないよう、回ごとに別の置き場にする
        self.dir = owner.dir / f"{st.id}_{int(time.time() * 1000)}"
        self.last = time.time()
        self.cues = []          # [[通し番号, 表示時刻(PTS), 文字列], ...](新しい300件)
        self.map = None         # (区切りの放送時刻, その区切りの最初の映像の PTS)
        self.n = 0
        self.gen = 0            # 包み直しをやり直した回数(画面が読み込み直すため)
        self.error = ""
        self.done = False
        self.began = time.time()
        threading.Thread(target=self.run, daemon=True).start()

    @property
    def playlist(self):
        return self.dir / f"live_{self.st.id}.m3u8"

    def alive(self):
        return not self.done and time.time() - self.last < IDLE

    def ffmpeg(self):
        self.gen += 1
        shutil.rmtree(self.dir, ignore_errors=True)
        self.dir.mkdir(parents=True)
        cmd = [self.o.ff, "-hide_banner", "-loglevel", "fatal",
               "-analyzeduration", "3000000", "-probesize", "3000000",
               # 二か国語(副音声つき)の番組は主音声だけにする。普通のステレオには効かない
               "-dual_mono_mode", "main",
               "-f", "mpegts", "-i", "pipe:0", "-copyts",     # 放送の表示時刻を変えずに残す(字幕を合わせるため)
               "-map", "0:v:0", "-map", "0:a:0", "-c:v", "copy",
               "-c:a", "aac", "-ac", "2", "-ar", "48000", "-b:a", "96k",
               "-f", "hls", "-hls_time", str(SEG), "-hls_list_size", "8",
               "-hls_flags", "delete_segments+program_date_time+omit_endlist+independent_segments",
               # 小さなファイルは放送と同じ TS の形。MP4 の形(fMP4)にすると、放送の時刻の飛びが崩れて
               # iPhone で音声・映像・字幕がずれた。PC の Chrome が読めなかったのは最初の区切りのせいで、trim で外す
               "-hls_segment_filename", str(self.dir / f"live_{self.st.id}_%05d.ts"),
               str(self.playlist)]
        return subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                stderr=open(self.dir / "ffmpeg.log", "wb"))

    def caption(self, rd, b):
        for pes in rd.feed(b):
            r = caption.statement(pes)
            if not r:
                continue
            text = r[2].strip("\n").strip()
            # 放送は同じ字幕を送り直すことがある(空白が全角・半角で違うこともあった)。
            # 表示時刻が近く(1秒以内)、空白を除いた文が同じものは、直近の分まで見て除く
            key = re.sub(r"\s", "", text)
            W = 1 << 33
            if text and not any(abs((c[1] - r[0] + W // 2) % W - W // 2) <= 90000 and re.sub(r"\s", "", c[2]) == key
                                for c in self.cues[-20:]):
                self.n += 1
                self.cues.append([self.n, r[0], text])     # 放送で決められた表示時刻(PTS)
                del self.cues[:-300]

    def timed(self, after, m3u):
        """字幕に、目次と同じ物差しの放送時刻を付けて返す。字幕も映像も放送で表示時刻(PTS)が決まっているので、
        区切りの放送時刻と、その区切りの最初の映像の PTS から換算する(届いた時刻を使うと、映像は字幕より1〜2秒早く
        送られてくるので、字幕が遅れて出る)。まだ区切りが無ければ何も返さない"""
        m = re.findall(r"#EXT-X-PROGRAM-DATE-TIME:(\S+)\s+(\S+\.ts)", m3u)
        if m:
            try:
                pdt = datetime.datetime.strptime(m[-1][0], "%Y-%m-%dT%H:%M:%S.%f%z").timestamp()
                pts = first_pts(self.dir / m[-1][1])
                if pts is not None:
                    self.map = (pdt, pts)
            except (OSError, ValueError):
                pass
        if not self.map:
            return []
        pdt, pts = self.map
        W = 1 << 33
        return [[n, round(pdt + ((p - pts + W // 2) % W - W // 2) / 90000, 2), t] for n, p, t in self.cues if n > after]

    def run(self):
        o, p, cuts = self.o, None, 0
        o.log(f"ライブ視聴の開始 {self.st.name}")
        try:
            while self.alive():
                try:
                    if p is None:
                        p = self.ffmpeg()
                    rd = caption.PesReader()
                    with o.rx.open(self.st) as r:
                        while self.alive():
                            b = r.read(188 * 64)
                            if not b:
                                raise OSError("配信が途切れました")
                            self.error = ""         # 受け始めたら、前の理由は消す
                            p.stdin.write(b)
                            try:
                                self.caption(rd, b)
                            except Exception:
                                pass        # 字幕が読めなくても映像は続ける
                except Exception as e:
                    # つなぎ直すと放送の時刻が飛び、音声と映像がずれることがあるので、包み直しも最初からやり直す
                    if p is not None:
                        try:
                            p.stdin.close()
                        except Exception:
                            pass
                        p.kill()
                        p.wait()
                        p = None
                    cuts += 1
                    self.error = str(e)
                    if cuts <= 3:
                        o.log(f"ライブ視聴の受信エラー {self.st.name}: {e}(つなぎ直します)")
                    if cuts > 20:
                        break
                    time.sleep(3)
        finally:
            self.done = True
            if p:
                try:
                    p.stdin.close()
                except Exception:
                    pass
                try:
                    p.wait(10)
                except Exception:
                    p.kill()
            with o.lock:
                if o.S.get(self.st.id) is self:
                    del o.S[self.st.id]
            shutil.rmtree(self.dir, ignore_errors=True)
            o.log(f"ライブ視聴の終了 {self.st.name}({int(time.time() - self.began) // 60}分)")


def first_pts(path):
    """TS のファイルの最初の映像の表示時刻(PTS)"""
    with open(path, "rb") as f:
        b = f.read(188 * 400)
    for o in range(0, len(b) - 187, 188):
        if b[o] != 0x47 or not b[o + 1] & 0x40:
            continue
        k = o + 4 + (1 + b[o + 4] if b[o + 3] & 0x20 else 0)
        if b[k:k + 3] == b"\0\0\1" and b[k + 3] & 0xF0 == 0xE0 and b[k + 7] & 0x80:
            p = b[k + 9:k + 14]
            return (p[0] >> 1 & 7) << 30 | p[1] << 22 | p[2] >> 1 << 15 | p[3] << 7 | p[4] >> 1
    return None


def trim(m3u):
    m3u = fixed(m3u)
    return _trim(m3u)


def fixed(m3u):
    """区切りの最大の長さ(TARGETDURATION)を固定する。ffmpeg は長い区切りが出ると途中で増やすが、
    HLS の決まりでは途中で変えてはいけない(iPhone が乱れるおそれ)。区切りは映像の絵の切れ目でしか切れず、2秒を超えることがある"""
    n = max([4] + [math.ceil(float(x) - 0.5) for x in re.findall(r"#EXTINF:([\d.]+)", m3u)])
    return re.sub(r"#EXT-X-TARGETDURATION:\d+", f"#EXT-X-TARGETDURATION:{n}", m3u, 1)


def _trim(m3u):
    """目次から最初の区切り(番号0)を外す。最初の区切りは映像の始まりの絵が届くまで音声だけが入っていて、
    iPhone がそこから再生すると、音声と映像の始まりを揃えてしまい、ずれたままになる"""
    if "#EXT-X-MEDIA-SEQUENCE:0\n" not in m3u:
        return m3u
    return re.sub(r"#EXTINF:[^\n]*\n(?:#EXT-X-PROGRAM-DATE-TIME:[^\n]*\n)?[^#\n][^\n]*_00000\.(?:ts|m4s)\n", "", m3u, 1).replace(
        "#EXT-X-MEDIA-SEQUENCE:0\n", "#EXT-X-MEDIA-SEQUENCE:1\n")


class Live:
    def __init__(self, conf, rx, stations, log):
        shm = Path("/dev/shm")
        self.dir = Path(conf.get("LIVE_DIR") or (shm / "dtvpod-live" if shm.is_dir() else "/tmp/dtvpod-live"))
        shutil.rmtree(self.dir, ignore_errors=True)       # 前に動いていたときの残り
        self.max = int(conf.get("LIVE_MAX", "2"))
        self.ff, self.rx, self.st, self.log = conf["FFMPEG"], rx, stations, log
        self.S, self.lock = {}, threading.Lock()

    def start(self, sid):
        """見始める。同じ局をほかの人が見ていれば、それを使う"""
        if sid not in self.st:
            raise ValueError(sid)
        with self.lock:
            s = self.S.get(sid)
            if s and s.alive():
                s.last = time.time()
                return s
            on = [x for x in self.S.values() if x.alive()]
            if len(on) >= self.max:     # いっぱいなら、いちばん長く見られていない局を止めて切り替える
                old = min(on, key=lambda x: x.last)
                old.done = True
                self.log(f"ライブ視聴: {old.st.name} を止めて {self.st[sid].name} に切り替え")
            s = self.S[sid] = Session(self, self.st[sid])
            return s

    def stop(self, sid):
        """画面で別の局を選んだとき、閉じたときに、すぐ止める"""
        s = self.S.get(sid)
        if s:
            s.done = True

    def status(self, sid, after=0):
        s = self.S.get(sid)
        if not s or not s.alive():
            return {"on": False}
        s.last = time.time()
        try:        # 出来たばかりで1つ目しか無いと、再生に失敗することがある。3つたまったら知らせる
            m3u = trim(s.playlist.read_text())
        except OSError:
            m3u = ""
        ready = m3u.count("#EXTINF") >= 3
        # 最新の区切りの終わりが放送の何時か(画面が、再生位置から放送時刻を出すため)
        edge = None
        m = re.findall(r"#EXTINF:([\d.]+),\s*#EXT-X-PROGRAM-DATE-TIME:(\S+)", m3u)
        if m:
            try:
                edge = datetime.datetime.strptime(m[-1][1], "%Y-%m-%dT%H:%M:%S.%f%z").timestamp() + float(m[-1][0])
            except ValueError:
                pass
        return {"on": True, "ready": ready, "edge": edge, "gen": s.gen, "url": s.playlist.name, "since": int(s.began),
                "cues": s.timed(after, m3u),
                "error": s.error, "seg": SEG}

    def file(self, sid, name):
        """配るファイル。目次を取りに来たら、見ている印にする"""
        s = self.S.get(sid)
        if not s or s.done:
            return None
        if name.endswith(".m3u8"):
            s.last = time.time()
        f = s.dir / name
        return f if f.is_file() else None

    def watching(self):
        return [k for k, s in list(self.S.items()) if s.alive()]
