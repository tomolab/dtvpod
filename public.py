#!/usr/bin/env python3
"""パスワード付きの入口。インターネットに出すときに、dtvpod 本体の代わりにここを公開する(使い方は PODCAST.md)。
本体とは別に動き、録画のフォルダを読むだけ。予約・削除・ライブなどの操作は、この中に作らない。
  public.py --init   public.conf を作る(パスワードと秘密の URL は自動で決まる)
  public.py --show   購読 URL を表示する(パスワード入り)
  public.py          動かす
待ち受けは2つ:
  127.0.0.1:PORT     公開用。秘密の URL(PATH)と Basic 認証の両方が合ったときだけ、フィードと動画を渡す
  LINK_IP:PORT       購読 URL を見せるページ(LINK_IP を書いたときだけ。パスワードが載るので、自分だけがつながるアドレスにする)"""
import base64, email.utils, hmac, html, json, os, re, secrets, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

BASE = Path(__file__).resolve().parent
TYPES = {".mp4": "video/mp4", ".vtt": "text/vtt; charset=utf-8", ".xml": "application/rss+xml; charset=utf-8"}
CSS = """<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex">
<meta name="referrer" content="no-referrer"><title>dtvpod</title><style>:root{color-scheme:light dark}body{font:16px/1.6 sans-serif;max-width:760px;margin:auto;padding:12px}
details{border-bottom:1px solid #8885;padding:10px 0}summary{cursor:pointer}video{width:100%;margin-top:8px;background:#000}
li{margin:12px 0;overflow-wrap:anywhere}small{opacity:.7}</style>"""


def conf(name):
    c = {}
    for ln in (BASE / name).read_text(encoding="utf-8").splitlines():
        m = re.match(r'\s*([A-Z0-9_]+)\s*=\s*"?([^"]*)"?\s*$', ln)
        if m:
            v = m.group(2)
            c[m.group(1)] = os.path.expanduser(v) if v.startswith("~") else v
    return c


def init():
    try:
        fd = os.open(str(BASE / "public.conf"), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise SystemExit("public.conf はもうあります。作り直すときは、先に消してください")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(f'''# パスワード付きの入口(public.py)の設定。人に見せない。変えたら public.py を起動し直す
# 外から見たときの名前とポート(https)。例 mypc.example.ts.net:8443
HOST=""
# ユーザー名・パスワード・秘密の URL。使えるのは英数字と . _ -。PASS と PATH は16文字以上
USER="dtvpod"
PASS="{secrets.token_hex(14)}"
PATH="{secrets.token_hex(12)}"
# このマシンの中で待ち受けるポート
PORT="18092"
# 購読 URL のページを出すアドレス。VPN など、自分だけがつながるアドレスにする。空なら出さない
LINK_IP=""
''')
    print("public.conf を作りました。HOST を書いてから動かしてください")


if "--init" in sys.argv:
    init()
    sys.exit()
for f in ("dtvpod.conf", "public.conf"):
    if not (BASE / f).is_file():
        raise SystemExit(f"{f} がありません" + ("(python3 public.py --init で作ります)" if f == "public.conf" else ""))


D, P = conf("dtvpod.conf"), conf("public.conf")
OUT = Path(D.get("OUT_DIR") or BASE / "out")
for k in ("USER", "PASS", "PATH", "HOST"):          # 空のまま公開しない
    if not re.fullmatch(r"[A-Za-z0-9._-]+" + (r"(:\d+)?" if k == "HOST" else ""), P.get(k, "")):
        raise SystemExit(f"public.conf の {k} が空か、使えない文字があります(使えるのは英数字と . _ -)")
    if k in ("PASS", "PATH") and len(P[k]) < 16:
        raise SystemExit(f"public.conf の {k} は16文字以上にしてください")
AUTH = "Basic " + base64.b64encode(f"{P['USER']}:{P['PASS']}".encode()).decode()
PREFIX = "/" + P["PATH"] + "/"
PORT = int(P.get("PORT") or "18092")
URL = f"{P['USER']}:{P['PASS']}@{P['HOST']}/{P['PATH']}"       # Podcast アプリに渡す、認証つきの住所


def log(s):
    print(time.strftime("%m/%d %H:%M:%S"), s, flush=True)


def items():
    L = []
    for j in OUT.glob("*.json"):
        try:
            x = json.loads(j.read_text(encoding="utf-8"))
            if (OUT / x["file"]).is_file():
                L.append(x)
        except (OSError, ValueError, KeyError):
            pass
    return sorted(L, key=lambda x: x["start"], reverse=True)


def feeds():
    """[(ファイル名, フィードの名前)]。全部入りが先頭"""
    L = []
    for f in sorted(OUT.glob("feed*.xml")):
        m = re.search(r"<title>(.*?)</title>", f.read_text(encoding="utf-8"))
        L.append((f.name, html.unescape(m.group(1)) if m else f.name))
    return sorted(L, key=lambda x: x[0] != "feed.xml")


def page():
    o = [CSS, "<h1>録画</h1>"]
    for x in items():
        f, v = x["file"], Path(x["file"]).stem + ".vtt"
        t = f'<track default kind="subtitles" srclang="ja" label="字幕" src="{v}">' if (OUT / v).is_file() else ""
        o.append(f'<details><summary>{html.escape(x["title"])} <small>{int(x["duration"]) // 60}分</small></summary>'
                 f'<video controls playsinline preload="none" src="{f}">{t}</video><p><small>{html.escape(x.get("desc") or "")}</small></p></details>')
    return "\n".join(o)


def links():
    o = [CSS, "<h1>外から見る・購読する</h1><p>パスワード入りの URL です。人に渡さないでください。</p>",
         f'<p><a href="https://{URL}/">録画の一覧を開く</a></p><h2>Podcast で購読</h2><ul>']
    for f, n in feeds():
        o.append(f'<li>{html.escape(n)}<br><a href="podcast://{URL}/{f}">Podcast で購読</a><br><small>https://{URL}/{f}</small></li>')
    return "\n".join(o) + "</ul>"


class Base(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 60

    def log_message(self, *a):
        pass

    def reply(self, code, data=b"", kind="text/plain; charset=utf-8", extra=()):
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "private, no-cache")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Robots-Tag", "noindex")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in extra:
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def do_HEAD(self):
        self.do_GET()


class Links(Base):
    def do_GET(self):
        # ほかのサイトの名前を経由した読み取りを断る
        name = P["HOST"].split(":")[0]              # 外から見たときの名前(短い名前でもよい)
        ok = {f"{n}:{PORT}" for n in (P.get("LINK_IP"), name, name.split(".")[0])}
        if (self.headers.get("Host") or "").lower() not in ok or self.path != "/":
            return self.reply(404)
        self.reply(200, links().encode("utf-8"), "text/html; charset=utf-8")


class Public(Base):
    def do_GET(self):
        path = unquote(urlparse(self.path).path)
        if not hmac.compare_digest(path[:len(PREFIX)].encode("utf-8", "replace"), PREFIX.encode()):
            return self.reply(404)                  # 秘密の URL が違えば、認証の画面も出さない
        if not hmac.compare_digest((self.headers.get("Authorization") or "").encode("utf-8", "replace"), AUTH.encode()):
            if self.headers.get("Authorization"):
                log("公開の入口: パスワードの誤り")
                time.sleep(2)
            return self.reply(401, extra=[("WWW-Authenticate", 'Basic realm="dtvpod"')])
        name = path[len(PREFIX):]
        if not name:
            return self.reply(200, page().encode("utf-8"), "text/html; charset=utf-8")
        if name == "cover.png":
            return self.reply(200, (BASE / "cover.png").read_bytes(), "image/png")
        ext = os.path.splitext(name)[1]
        if not re.fullmatch(r"[A-Za-z0-9_]+\.[a-z0-9]+", name) or ext not in TYPES:
            return self.reply(404)
        try:
            if ext == ".xml":                       # フィードの中の住所を、公開用のものに替える
                t = (OUT / name).read_text(encoding="utf-8").replace(D["BASE_URL"].rstrip("/") + "/", f"https://{URL}/")
                return self.reply(200, t.encode("utf-8"), TYPES[ext])
            f = open(OUT / name, "rb")
        except OSError:
            return self.reply(404)
        with f:
            self.send_file(f, TYPES[ext])

    def send_file(self, f, kind):
        i = os.fstat(f.fileno())
        size = i.st_size
        # ファイルの目印。アプリが、途切れたダウンロードを続きから再開するとき、同じファイルか確かめるのに使う
        marks = (f'"{i.st_mtime_ns:x}-{size:x}"', email.utils.formatdate(i.st_mtime, usegmt=True))
        a, b, code = 0, size - 1, 200
        m = re.match(r"bytes=(\d*)-(\d*)$", (self.headers.get("Range") or "").strip())
        # If-Range の目印が違えば(ファイルが替わった)、範囲の指定は無視して全体を渡す
        if m and (m.group(1) or m.group(2)) and self.headers.get("If-Range", marks[0]) in marks:
            if m.group(1):
                a, b = int(m.group(1)), min(int(m.group(2) or b), b)
            else:
                a = max(0, size - int(m.group(2)))
            if a > b:
                return self.reply(416, extra=[("Content-Range", f"bytes */{size}")])
            code = 206
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(b - a + 1))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("ETag", marks[0])
        self.send_header("Last-Modified", marks[1])
        self.send_header("Cache-Control", "private")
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
            pass
        if left:
            self.close_connection = True


def serve(ip, handler):
    said = False
    while True:                                     # 起動直後で VPN のアドレスがまだ無いときは待つ
        try:
            s = ThreadingHTTPServer((ip, PORT), handler)
            s.daemon_threads = True
            log(f"待ち受け {ip}:{PORT}")
            s.serve_forever()
        except OSError as e:
            if not said:
                log(f"待ち受けできません {ip}: {e}(30秒ごとにやり直します)")
                said = True
            time.sleep(30)


if __name__ == "__main__":
    if "--show" in sys.argv:
        print(f"録画の一覧  https://{URL}/")
        for f, n in feeds():
            print(f"{n}  https://{URL}/{f}")
        sys.exit()
    if P.get("LINK_IP"):
        threading.Thread(target=serve, args=(P["LINK_IP"], Links), daemon=True).start()
    serve("127.0.0.1", Public)
