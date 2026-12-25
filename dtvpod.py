#!/usr/bin/env python3
"""dtvpod: テレビの番組をワンセグで録り、字幕付きの動画 Podcast にする。
  dtvpod.py           常駐(録画・変換・配信・古い回の削除)
  dtvpod.py --list    これから録る番組の一覧(-v で理由も)
Python 3.8 以上 / 標準ライブラリだけで動く(速報の音の聞き取りだけ numpy を使う)。"""
import hashlib, json, os, queue, re, shutil, signal, struct, subprocess, sys, threading, time, unicodedata
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlparse
from xml.sax.saxutils import escape, quoteattr

import caption
import eew
import live
import receiver
import rules
import web
from rules import clean

BASE = Path(__file__).resolve().parent
WD = "月火水木金土日"
TYPES = {".mp4": "video/mp4", ".xml": "application/rss+xml; charset=utf-8",
         ".png": "image/png", ".html": "text/html; charset=utf-8",
         ".vtt": "text/vtt; charset=utf-8"}

# 画面の部品。録画の置き場所ではなく、プログラムと同じ場所から渡す
PAGES = {"index.html": ("ui.html", TYPES[".html"]), "manifest.json": ("manifest.json", "application/manifest+json"),
         "app_icon.png": ("app_icon.png", "image/png"), "cover.png": ("cover.png", "image/png")}


def load_conf():
    c = {}
    for f in ("dtvpod.conf", "stations.conf", "keywords.txt"):
        if not (BASE / f).is_file():
            raise SystemExit(f"{f} がありません。{f}.example を {f} という名前で写し、中身を直してください")
    for ln in (BASE / "dtvpod.conf").read_text(encoding="utf-8").splitlines():
        m = re.match(r'\s*([A-Z0-9_]+)\s*=\s*"?([^"]*)"?\s*$', ln)
        if m:
            v = m.group(2)
            c[m.group(1)] = os.path.expanduser(v) if v.startswith("~") else v
    return c


C = load_conf()
# できあがった動画の置き場所(OUT_DIR)と、録画中・変換中の置き場所
OUT, WORK = Path(C.get("OUT_DIR") or BASE / "out"), BASE / "work"
ST = receiver.load_stations(BASE / "stations.conf")
RX = None                          # 受信の入口(main で用意する)
LIVE = None                        # ライブ視聴
KEYWORDS, MANUAL = BASE / "keywords.txt", BASE / "manual.json"   # manual は画面からの個別の指定
LOGOS = BASE / "logos"             # 局のロゴ(局ID.png。電波には入っていないので、使うなら自分で置く)
HISTORY = BASE / "history.json"    # 録り始めた番組(once の判定に使う。2日で消す)
JOBS = queue.Queue()
ACTIVE = {}              # 番組ID -> 終了時刻(録画中)
REC = {}                 # 番組ID -> 録画中の番組の情報(画面用)
DONE, STOPPED = set(), set()     # 録り始めた番組、画面から止めた番組
EEW = None
FEED_LOCK = threading.Lock()


def log(s):
    print(time.strftime("%m/%d %H:%M:%S"), s, flush=True)


class Guide:
    """番組表と録る予定。局を名指しした行がある局は1分ごと、ほかは5分ごとに取り直す"""
    def __init__(self):
        self.data, self.got, self.err, self.warned = {}, {}, {}, set()
        self.planned, self.feeds, self.lock = [], [], threading.Lock()

    def warn(self, s):
        if s not in self.warned:
            self.warned.add(s)
            log(s)

    def plan(self, now, fetch=True):
        R, nots = rules.load(KEYWORDS, self.warn, ST)
        named = set().union(*(r.stations for r in R if r.stations))
        for sid, st in ST.items() if fetch else ():
            if now - self.got.get(sid, 0) < (55 if sid in named else 295):
                continue
            try:
                self.data[sid] = RX.programs(st)
                self.got[sid] = now
                self.err[sid] = 0
            except Exception as e:          # 取れない間は、前に取れた番組表を使う
                self.err[sid] = self.err.get(sid, 0) + 1
                if self.err[sid] in (1, 20):
                    log(f"番組表を取れません {st.name}: {e}")
        with self.lock:
            self.feeds = list(dict.fromkeys(r.feed for r in R if r.feed))
            self.planned = rules.select(self.data, R, nots, now, history(), manual())
        return self.planned


def history(add=None):
    try:
        L = json.loads(HISTORY.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        L = []
    if add:
        L = [h for h in L if h["pid"] != add["pid"]
             and h["start"] > time.time() - 2 * 86400] + [add]
        w = Path(str(HISTORY) + ".tmp")
        w.write_text(json.dumps(L, ensure_ascii=False), encoding="utf-8")
        os.replace(w, HISTORY)
    return L


MANUAL_LOCK = threading.Lock()


def manual(pid=None, action=None, end=0):
    """画面からの個別の指定。引数なしなら読むだけ"""
    with MANUAL_LOCK:
        try:
            M = json.loads(MANUAL.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            M = {}
        if pid is not None:
            M = {k: v for k, v in M.items() if v["end"] > time.time() - 86400}
            M.pop(str(pid), None)
            if action != "clear":
                M[str(pid)] = {"action": action, "end": end}
            w = Path(str(MANUAL) + ".tmp")
            w.write_text(json.dumps(M), encoding="utf-8")
            os.replace(w, MANUAL)
        return M


GUIDE = Guide()


def record(p):
    """番組1つを録る。放送時間の変更は録りながら番組表で追いかける"""
    pid, name, st = p["id"], p["title"], ST[p["station"]]
    start = p["start"]
    ts = WORK / (time.strftime("%Y%m%d_%H%M", time.localtime(start))
                 + f"_{pid}_{int(time.time())}.ts")
    stop = threading.Event()

    def follow():
        while not stop.wait(20):
            try:
                q = RX.program(pid)
                end = (q["start"] + q["dur"])
                if q["dur"] > 1 and abs(end - ACTIVE[pid]) > 1 and pid not in STOPPED:
                    log(f'終了時刻の変更 {name}: '
                        f'{time.strftime("%H:%M:%S", time.localtime(end))}')
                    ACTIVE[pid] = end
                    REC[pid]["end"] = int(end)
            except Exception:
                pass     # 一時的に取れなくても、わかっている時刻まで録る

    begun = time.time()
    REC[pid] = {"station": st.id, "title": name, "start": int(start), "end": int(ACTIVE[pid])}
    threading.Thread(target=follow, daemon=True).start()
    log(f"録画開始 [{st.name}] {name}")
    post = float(C.get("POST_SECONDS", "10"))
    size = cuts = 0

    def going():
        return pid not in STOPPED and time.time() < ACTIVE[pid] + post

    try:
        with open(ts, "wb") as f:
            while going():
                try:
                    with RX.open(st) as r:
                        while going():
                            b = r.read(188 * 64)
                            if not b:
                                raise OSError("配信が途切れました")
                            f.write(b)
                            size += len(b)
                except Exception as e:
                    cuts += 1
                    if cuts <= 3:
                        log(f"受信エラー {name}: {e}(つなぎ直します)")
                    time.sleep(3)
    finally:
        stop.set()
        end = min(ACTIVE[pid], time.time())
        REC.pop(pid, None)
        ACTIVE.pop(pid)
    log(f"録画終了 {name} {size // 1000000}MB 中断{cuts}回")
    meta = {"pid": pid, "name": name, "start": start, "end": end,
            "begun": begun, "ts": str(ts),
            "station": st.id, "feeds": p["feeds"], "keep": p.get("keep"),
            "desc": unicodedata.normalize("NFKC", p.get("desc") or "")}
    Path(str(ts) + ".json").write_text(
        json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    JOBS.put(meta)


def run(cmd, **kw):
    return subprocess.run(["nice", "-n", "15"] + cmd, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, **kw)


def is_dual(ts):
    """二か国語(左が日本語・右が外国語)か。音声の見出しのチャンネル構成が
    0 のものが主なら二か国語とみなす(終わりで普通の音声に戻ることがある)"""
    d = run([C["FFMPEG"], "-nostdin", "-v", "quiet", "-i", ts, "-map", "0:a:0",
             "-c", "copy", "-f", "adts", "-"]).stdout
    i = n = zero = 0
    while i + 7 < len(d):
        if d[i] != 0xFF or d[i + 1] & 0xF6 != 0xF0:
            i += 1
            continue
        ln = ((d[i + 3] & 3) << 11) | (d[i + 4] << 3) | (d[i + 5] >> 5)
        if ln < 7:
            i += 1
            continue
        n += 1
        zero += (((d[i + 2] & 1) << 2) | (d[i + 3] >> 6)) == 0
        i += ln
    return n > 0 and zero > n * 0.3


def sec(s):
    h, m, x = s.split(":")
    return int(h) * 3600 + int(m) * 60 + float(x.replace(",", "."))


def stamp(v):
    ms = int(round(v * 1000))
    return "%02d:%02d:%02d,%03d" % (ms // 3600000, ms // 60000 % 60,
                                    ms // 1000 % 60, ms % 1000)


def captions(ts, srt, skip):
    """字幕を文字で取り出して srt に書く。件数を返す(無ければ 0)"""
    r = run([C["FFMPEG"], "-nostdin", "-hide_banner", "-i", str(ts)])
    m = re.search(r"Duration: [^,]+, start: (-?[\d.]+)",
                  r.stderr.decode("utf-8", "replace"))
    if not m:
        raise RuntimeError("録画の先頭の時刻が分かりません")
    L = [[max(a - skip, 0), e - skip, x]
         for a, e, x in caption.extract(ts, float(m.group(1))) if e > skip]
    with open(srt, "w", encoding="utf-8") as o:
        for i, (a, e, x) in enumerate(L):
            # 一瞬で消えるものは、次の字幕にかからない範囲で少し延ばす
            e = max(e, min(a + 1, L[i + 1][0] if i + 1 < len(L) else a + 1))
            o.write(f"{i + 1}\n{stamp(a)} --> {stamp(e)}\n{x}\n\n")
    return len(L)


def boxes(d, a, b):
    """MP4 の箱を順に返す(種類, 中身の始まり, 終わり)"""
    while a + 8 <= b:
        n, t, h = int.from_bytes(d[a:a + 4], "big"), bytes(d[a + 4:a + 8]), 8
        if n == 1:
            n, h = int.from_bytes(d[a + 8:a + 16], "big"), 16
        if n < h:
            return
        yield t, a + h, a + n
        a += n


def box(d, a, b, *path):
    for t, s, e in boxes(d, a, b):
        if t == path[0]:
            return (s, e) if len(path) == 1 else box(d, s, e, *path[1:])
    raise ValueError(f"MP4 に {path[0]} がありません")


def subs_top(path):
    """字幕(tx3g)を映像の上部に出す。位置の項目だけを書き換えるので、
    映像・音声・字幕の中身とファイルの大きさは変わらない"""
    d = bytearray(Path(path).read_bytes())
    width = height = 0
    sub = None
    for t, s, e in boxes(d, *box(d, 0, len(d), b"moov")):
        if t != b"trak":
            continue
        tk = box(d, s, e, b"tkhd")[1]
        if d[box(d, s, e, b"mdia", b"hdlr")[0] + 8:][:4] == b"vide":
            width, height = (x >> 16 for x in struct.unpack(">II", d[tk - 8:tk]))
        sd = box(d, s, e, b"mdia", b"minf", b"stbl", b"stsd")[0]
        if d[sd + 12:sd + 16] == b"tx3g":
            sub = tk, sd + 24
    if not width or not sub:
        raise ValueError("映像か字幕が見つかりません")
    tk, p = sub
    bh = height // 3
    flags = struct.unpack(">I", d[p:p + 4])[0] | 0x20000000
    struct.pack_into(">I", d, p, flags)          # 縦の位置はトラックの指定に従う
    d[p + 4], d[p + 5] = 1, 0                    # 横は中央、縦は上
    struct.pack_into(">4h", d, p + 10, 0, 0, bh, width)     # 枠: 上・左・下・右
    struct.pack_into(">II", d, tk - 8, width << 16, bh << 16)
    struct.pack_into(">9i", d, tk - 44, 1 << 16, 0, 0, 0, 1 << 16, 0, 0, 0, 1 << 30)
    w = Path(str(path) + ".top")
    w.write_bytes(d)
    os.replace(w, path)


def vtt_top(path):
    """ブラウザ用の字幕も上に出す"""
    s = Path(path).read_text(encoding="utf-8")
    s = re.sub(r"^(\S+ --> \S+)[^\n]*$", r"\1 line:0", s, flags=re.M)
    Path(path).write_text(s, encoding="utf-8")


def convert(m):
    ts, lt = m["ts"], time.localtime(m["start"])
    key = f'{time.strftime("%Y%m%d_%H%M", lt)}_{m["pid"]}'
    n, k0 = 1, key
    while (OUT / f"{key}.mp4").exists():        # 止めてから録り直した回を上書きしない
        n += 1
        key = f"{k0}_{n}"
    tmp, srt = WORK / f"{key}.mp4", WORK / f"{key}.srt"
    # 先頭の数秒は音声の切れ端が混じるので捨てる
    skip = float(C.get("PRE_SECONDS", "5")) - 1
    skip = max(skip, 3)
    t0 = time.time()
    try:
        nsub = captions(ts, srt, skip)
        sub_err = ""
    except Exception as e:
        nsub, sub_err = 0, str(e)
        log(f'字幕を取り出せません {m["name"]}: {e}(字幕なしで続けます)')
    dual = is_dual(ts)
    cmd = [C["FFMPEG"], "-nostdin", "-v", "error", "-y", "-ss", str(skip), "-i", ts]
    if nsub:
        cmd += ["-i", str(srt)]
    cmd += ["-map", "0:v:0", "-map", "0:a:0"]
    if nsub:
        cmd += ["-map", "1:0", "-c:s", "mov_text", "-disposition:s:0", "default",
                "-metadata:s:s:0", "language=jpn"]
    if C.get("BAND", "no") == "yes":
        cmd += ["-vf", "pad=320:240:0:0:black", "-threads", "2", "-c:v", "libx264",
                "-preset", "veryfast", "-crf", "21", "-pix_fmt", "yuv420p"]
    else:
        cmd += ["-c:v", "copy"]
    # 途中で音声の形式が変わることがあるので、音声は必ず変換する
    cmd += (["-af", "pan=mono|c0=c0", "-b:a", "64k"] if dual
            else ["-ac", "2", "-b:a", "96k"])
    if str(m["pid"]).startswith("eew"):         # 地震の速報は、ふつうの時刻で書く
        day = f"{lt.tm_mon}/{lt.tm_mday}({WD[lt.tm_wday]}) {lt.tm_hour}:{lt.tm_min:02d}"
    else:
        bd = time.localtime(m["start"] - 5 * 3600)
        day = f'{bd.tm_mon}/{bd.tm_mday}({WD[bd.tm_wday]}) {rules.hm(m["start"])}'
    title = f'{day} {m["name"]}'
    cmd += ["-c:a", "aac", "-ar", "48000", "-metadata", f"title={title}",
            "-metadata", f'artist={station_name(m)}', "-metadata:s:a:0", "language=jpn",
            "-movflags", "+faststart", str(tmp)]
    r = run(cmd, timeout=3600)
    probe = run([C["FFMPEG"], "-nostdin", "-hide_banner", "-i", str(tmp)])
    d = re.search(r"Duration: (\d+:\d+:[\d.]+)", probe.stderr.decode("utf-8", "replace"))
    dur = sec(d.group(1)) if d else 0
    want = m["end"] - m["start"]
    if dur < 20:
        err = r.stderr.decode("utf-8", "replace").strip()[-300:]
        log(f'失敗 {title}: 長さ{dur:.0f}秒(予定{want:.0f}秒) {err}')
        # 調べられるように元の録画を残す(古いものは掃除で消える)
        (WORK / "failed").mkdir(exist_ok=True)
        os.replace(ts, WORK / "failed" / Path(ts).name)
        for f in (tmp, srt, Path(ts + ".json")):
            f.unlink() if f.exists() else None
        return
    note = []
    if m["begun"] > m["start"] + 5:
        note.append("途中から")
    if dur < want * 0.9 and not note:
        note.append("一部欠け")
    if note:
        title += f'({"・".join(note)})'
    top = nsub and C.get("SUB_TOP", "yes") == "yes" and C.get("BAND", "no") != "yes"
    if top:
        try:
            subs_top(tmp)
        except Exception as e:
            log(f"字幕の位置を変えられません {title}: {e}(下に出ます)")
    # OUT は別のディスクのことがあるので、写し終えてから本来の名前にする
    part = OUT / f"{key}.mp4.part"
    shutil.copyfile(str(tmp), str(part))
    os.replace(part, OUT / f"{key}.mp4")
    tmp.unlink()
    if nsub:
        run([C["FFMPEG"], "-nostdin", "-v", "error", "-y", "-i", str(srt),
             str(OUT / f"{key}.vtt")])
        if top and (OUT / f"{key}.vtt").is_file():
            vtt_top(OUT / f"{key}.vtt")
    info = {"file": f"{key}.mp4", "title": title, "start": m["start"], "end": m["end"],
            "duration": dur, "subs": nsub, "dual": dual, "desc": m["desc"],
            "origin": round(m["begun"] + skip, 2),     # 動画の頭が放送の何時か(字幕に放送時刻を出すため)
            "station": m["station"], "feeds": m.get("feeds", []), "keep": m.get("keep")}
    w = OUT / f"{key}.json.tmp"
    w.write_text(json.dumps(info, ensure_ascii=False), encoding="utf-8")
    os.replace(w, OUT / f"{key}.json")
    if str(m["pid"]).startswith("eew") and C.get("ALERT_ARCHIVE"):
        # 速報系の録画を、元の TS ごと別のフォルダにも残す(Podcast から消しても残る)
        try:
            arc = Path(C["ALERT_ARCHIVE"]) / "alerts"
            arc.mkdir(parents=True, exist_ok=True)
            for f in (Path(ts), OUT / f"{key}.mp4", OUT / f"{key}.vtt", OUT / f"{key}.json"):
                if f.is_file():
                    shutil.copy2(str(f), str(arc / (key + (".ts" if f.suffix == ".ts" else f.suffix))))
            log(f"速報の録画を保存 {arc}/{key}.*")
        except OSError as e:
            log(f"速報の録画を保存できません: {e!r}")
    for f in (srt, Path(ts), Path(ts + ".json")):
        f.unlink() if f.exists() else None
    log(f'完成 {title} {dur / 60:.1f}分 字幕{nsub}件 '
        f'{"二か国語→日本語 " if dual else ""}'
        f'{(OUT / info["file"]).stat().st_size // 1000000}MB 変換{time.time() - t0:.0f}秒'
        + (" 字幕エラー" if sub_err else ""))
    feed()


def station_name(x):
    st = ST.get(x["station"])
    return st.name if st else x["station"]


def items():
    L = []
    for j in OUT.glob("*.json"):
        try:
            x = json.loads(j.read_text(encoding="utf-8"))
            if (OUT / x["file"]).is_file():
                L.append((x, j))
        except (OSError, ValueError, KeyError):
            pass
    return sorted(L, key=lambda a: a[0]["start"], reverse=True)


def feed_names():
    return list(dict.fromkeys(GUIDE.feeds + [f for x, _ in items() for f in x.get("feeds", [])]))


def remove(x, j):
    """録画1本を消す"""
    j.unlink()           # 先にフィードから外す
    for f in (OUT / x["file"], OUT / (Path(x["file"]).stem + ".vtt")):
        if f.exists():
            f.unlink()


def feed_file(name):
    return "feed_k_" + hashlib.md5(name.encode("utf-8")).hexdigest()[:8] + ".xml"


def rss(title, L):
    B = C["BASE_URL"].rstrip("/")
    o = ['<?xml version="1.0" encoding="UTF-8"?>',
         '<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd">'
         f"<channel><title>{escape(title)}</title><link>{escape(B)}/</link>"
         "<description>ワンセグ・字幕付き(個人用)</description><language>ja</language>"
         "<itunes:author>dtvpod</itunes:author><itunes:explicit>false</itunes:explicit>"
         f"<itunes:block>Yes</itunes:block><itunes:image href={quoteattr(B + '/cover.png')}/>"]
    for x in L:
        n = (OUT / x["file"]).stat().st_size
        s = int(x["duration"])
        note = f'{station_name(x)}・{"字幕あり" if x.get("subs") else "字幕なし"}'
        o.append(
            f'<item><title>{escape(x["title"])}</title>'
            f'<description>{escape((x.get("desc") or "") + " [" + note + "]")}</description>'
            f'<enclosure url={quoteattr(B + "/" + x["file"])} length="{n}" type="video/mp4"/>'
            f'<guid isPermaLink="false">dtvpod-{escape(x["file"])}</guid>'
            f'<pubDate>{formatdate(x["start"], localtime=True)}</pubDate>'
            f"<itunes:duration>{s // 3600}:{s // 60 % 60:02d}:{s % 60:02d}</itunes:duration></item>")
    o.append("</channel></rss>")
    return "\n".join(o)


def feed():
    """全部入りの feed.xml と、feed= やキーワードごとの feed_k_*.xml を作る"""
    with FEED_LOCK:
        L = [x for x, _ in items()]
        names = list(dict.fromkeys(GUIDE.feeds
                                   + [f for x in L for f in x.get("feeds", [])]))
        out = {"feed.xml": rss(C.get("FEED_TITLE", "dtvpod"), L)}
        for n in names:
            out[feed_file(n)] = rss(n, [x for x in L if n in x.get("feeds", [])])
        for f in OUT.glob("feed_k_*.xml"):
            if f.name not in out:
                f.unlink()
        for name, text in out.items():
            (OUT / (name + ".tmp")).write_text(text, encoding="utf-8")
            os.replace(OUT / (name + ".tmp"), OUT / name)


def cleanup():
    default = float(C.get("KEEP_DAYS", "0"))
    gone = 0
    for x, j in items():
        days = default if x.get("keep") is None else x["keep"]
        if days > 0 and x["end"] < time.time() - days * 86400:      # 0 なら消さない
            remove(x, j)
            gone += 1
    # 失敗した録画と、途中で止まって使えなくなった録画(3日残す)
    for f in list((WORK / "failed").glob("*.ts")) + list(WORK.glob("*.ts")):
        if f.stat().st_mtime < time.time() - 3 * 86400:
            f.unlink()
    if gone:
        log(f"古い回を削除 {gone}本")
        feed()


def worker():
    """変換は1本ずつ"""
    while True:
        m = JOBS.get()
        try:
            convert(m)
        except Exception as e:
            log(f'変換エラー {m.get("name")}: {e!r}')
        finally:
            JOBS.task_done()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 60

    def log_message(self, *a):
        pass

    def reply(self, code, data, kind="application/json; charset=utf-8", cache="no-cache"):
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def api(self, fn, *a):
        try:
            if not web.host_ok(self.headers.get("Host")):
                raise web.Bad("この名前ではアクセスできません")
            code, x = 200, fn(sys.modules[__name__], *a)
        except (web.Bad, KeyError, ValueError, TypeError) as e:
            code, x = 400, {"error": str(e) if isinstance(e, web.Bad) else "指定の誤り"}
        except Exception as e:
            log(f"画面の操作のエラー {self.path}: {e!r}")
            code, x = 500, {"error": "サーバーのエラー"}
        self.reply(code, json.dumps(x, ensure_ascii=False).encode("utf-8"))

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        if self.headers.get("X-Dtvpod") != "1" or not 0 < n < 1000000:
            self.close_connection = True
            return self.reply(403, b'{"error":"forbidden"}')
        body = self.rfile.read(n)
        self.api(lambda d, p: web.post(d, p, json.loads(body.decode("utf-8"))), urlparse(self.path).path)

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        u = urlparse(self.path)
        if u.path.startswith("/api/"):
            return self.api(web.get, u.path, dict(parse_qsl(u.query)))
        name = unquote(u.path).lstrip("/") or "index.html"
        ext = os.path.splitext(name)[1]
        m = re.match(r"live_([A-Za-z0-9]+)(_\d+|_init)?\.(m3u8|ts|m4s|mp4)$", name)
        if m:
            f = LIVE.file(m.group(1), name)
            if not f:
                return self.send_error(404)
            try:
                data = f.read_bytes()
            except OSError:
                return self.send_error(404)
            if m.group(3) == "m3u8":
                return self.reply(200, live.trim(data.decode()).encode(), "application/vnd.apple.mpegurl")
            kind = {"ts": "video/mp2t", "mp4": "video/mp4", "m4s": "video/iso.segment"}[m.group(3)]
            return self.reply(200, data, kind, "max-age=60")
        m = re.match(r"logo_([A-Za-z0-9]+)\.png$", name)
        if m:
            f = LOGOS / f"{m.group(1)}.png"
            if m.group(1) not in ST or not f.is_file():
                return self.send_error(404)
            return self.reply(200, f.read_bytes(), "image/png", "max-age=86400")
        if name in PAGES:
            f, kind = PAGES[name]
            return self.reply(200, (BASE / f).read_bytes(), kind)
        try:
            if not re.match(r"^[A-Za-z0-9_]+\.[a-z0-9]+$", name) or ext not in TYPES:
                raise OSError
            f = open(OUT / name, "rb")
        except OSError:
            self.send_error(404)
            return
        with f:
            i = os.fstat(f.fileno())
            size = i.st_size
            # ファイルの目印。アプリが、途切れたダウンロードを続きから再開するとき、同じファイルか確かめるのに使う
            marks = (f'"{i.st_mtime_ns:x}-{size:x}"', formatdate(i.st_mtime, usegmt=True))
            a, b, code = 0, size - 1, 200
            m = re.match(r"bytes=(\d*)-(\d*)$", (self.headers.get("Range") or "").strip())
            # If-Range の目印が違えば(ファイルが替わった)、範囲の指定は無視して全体を渡す
            if m and (m.group(1) or m.group(2)) and self.headers.get("If-Range", marks[0]) in marks:
                if m.group(1):
                    a, b = int(m.group(1)), min(int(m.group(2) or b), b)
                else:
                    a = max(0, size - int(m.group(2)))
                code = 206 if a <= b else 416
            self.send_response(code)
            if code == 416:
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_header("Content-Type", TYPES[ext])
            self.send_header("Content-Length", str(b - a + 1))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("ETag", marks[0])
            self.send_header("Last-Modified", marks[1])
            if ext in (".xml", ".html"):
                self.send_header("Cache-Control", "no-cache")
            if code == 206:
                self.send_header("Content-Range", f"bytes {a}-{b}/{size}")
            self.end_headers()
            if self.command == "HEAD":
                return
            f.seek(a)
            left = b - a + 1
            try:
                while left > 0:
                    d = f.read(min(262144, left))
                    if not d:
                        break
                    self.wfile.write(d)
                    left -= len(d)
            except OSError:
                self.close_connection = True


def serve(ip):
    """アドレスがまだ無い(起動直後の VPN など)ときは待ってやり直す"""
    said = False
    while True:
        try:
            s = ThreadingHTTPServer((ip, int(C["PORT"])), Handler)
            s.daemon_threads = True
            log(f'配信 http://{ip}:{C["PORT"]}/')
            s.serve_forever()
        except OSError as e:
            if not said:
                log(f"待ち受けできません {ip}: {e}(30秒ごとにやり直します)")
                said = True
            time.sleep(30)


def main():
    global EEW, LIVE, RX
    RX = receiver.Receiver(C, ST, log, scan="--list" not in sys.argv)
    if "--list" in sys.argv:
        for p in GUIDE.plan(time.time()):
            t = time.localtime(p["start"] - 5 * 3600)
            print(time.strftime("%m/%d", t) + f"({WD[t.tm_wday]})", rules.hm(p["start"]).zfill(5),
                  f'{p["dur"] // 60}分', f'[{ST[p["station"]].name}]', p["title"],
                  "  ←" + p["reason"] if "-v" in sys.argv else "")
        return
    signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))     # 止めるときに受信のプロセスも片付ける
    LIVE = live.Live(C, RX, ST, log)
    for d in (OUT, WORK):
        d.mkdir(parents=True, exist_ok=True)
    # 前回止まったときに残った、録り終わった録画を仕上げる
    for j in sorted(WORK.glob("*.ts.json")):
        try:
            JOBS.put(json.loads(j.read_text(encoding="utf-8")))
        except ValueError:
            pass
    feed()
    for ip in C["BIND"].split():
        threading.Thread(target=serve, args=(ip,), daemon=True).start()
    threading.Thread(target=worker, daemon=True).start()
    if C.get("ALERTS", "no") == "yes":
        st = ST.get(C.get("ALERT_STATION", "NHKG"))
        if st:
            EEW = eew.Eew(C, st, WORK, JOBS, log, lambda: RX.open(st, weak=lambda: not (EEW and EEW.rec)))
            EEW.start()
            log(f"速報の見張りを開始 {st.name}")
        else:
            log("ALERT_STATION の局が stations.conf に無いので、速報の見張りは使いません")
    last, err, feeds, swept = 0, 0, None, 0
    pre = float(C.get("PRE_SECONDS", "5"))
    while True:
        now = time.time()
        if now - last >= 30:
            last = now
            try:
                GUIDE.plan(now)
                err = 0
                if GUIDE.feeds != feeds:        # フィードの増減をすぐ反映する
                    feeds = GUIDE.feeds
                    feed()
            except Exception as e:
                err += 1
                if err in (1, 20):
                    log(f"予定を作れません: {e!r}")
        if now - swept >= 600:
            swept = now
            try:
                cleanup()
            except Exception as e:
                log(f"掃除のエラー: {e!r}")
        for p in GUIDE.planned:
            s, e = p["start"], p["start"] + p["dur"]
            # 始まって半分を過ぎていたら録らない(画面で指定したものは、終わるまで録る)
            if p["id"] in DONE or p["id"] in ACTIVE or now < s - pre or now > (e - 20 if p["manual"] else (s + e) / 2):
                continue
            DONE.add(p["id"])
            ACTIVE[p["id"]] = e
            try:
                history({"pid": p["id"], "station": p["station"], "name": p["title"], "start": s})
            except OSError as x:
                log(f"履歴を書けません: {x}")
            threading.Thread(target=record, args=(p,), daemon=True).start()
        time.sleep(1)


if __name__ == "__main__":
    main()
