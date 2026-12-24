#!/usr/bin/env python3
"""地デジのチャンネルスキャン(Airspy Mini でワンセグを受ける)。

13〜62ch を順に数秒ずつ受け、同期できたチャンネルについて、局の情報を読んで一覧にする。
  NIT(PID 0x10)  局の名前(TS 名)、リモコンキー番号
  SDT(PID 0x11)  サービスの名前と種類
  PMT(0x1FC8〜) ワンセグのサービスID
結果は stations.conf の行の案として表示する(ファイルは書き換えない)。

  python3 chscan.py                 13〜62ch を全部(1チャンネル約8秒、同期できないと数秒)
  python3 chscan.py 16 21-27        指定したチャンネルだけ
  python3 chscan.py --ts a.ts …     録ってある TS を読むだけ(Airspy は使わない)

Airspy は1台なので、dtvpod が受信中のときは止まる(dtvpod を止めてから行う)。
"""
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import dtvpod
import receiver
import epg

BASE = Path(__file__).resolve().parent


def sections(b, pid):
    s = epg.Sections(pid)
    return s.feed(b)


def descriptors(d):
    k = 0
    while k + 2 <= len(d):
        yield d[k], d[k + 2:k + 2 + d[k + 1]]
        k += 2 + d[k + 1]


def parse(b):
    """TS → {"nid", "tsid", "ts_name", "key", "services": {sid: {"name", "type", "oneseg"}}}"""
    r = {"nid": None, "tsid": None, "ts_name": "", "key": None, "services": {}}
    for sec in sections(b, 0x10):                   # NIT(自分のネットワーク)
        if sec[0] != 0x40:
            continue
        r["nid"] = sec[3] << 8 | sec[4]
        nl = (sec[8] & 15) << 8 | sec[9]
        for tag, x in descriptors(sec[10:10 + nl]):
            if tag == 0x40 and not r["ts_name"]:    # ネットワーク名
                r["ts_name"] = epg.text(x)
        k = 10 + nl
        tl = (sec[k] & 15) << 8 | sec[k + 1]
        k += 2
        end = k + tl
        while k + 6 <= end:
            tsid = sec[k] << 8 | sec[k + 1]
            dl = (sec[k + 4] & 15) << 8 | sec[k + 5]
            r["tsid"] = r["tsid"] or tsid
            for tag, x in descriptors(sec[k + 6:k + 6 + dl]):
                if tag == 0xCD and x:               # TS 情報: リモコンキー番号と TS 名
                    r["key"] = x[0]
                    n = x[1] >> 2
                    if n:
                        r["ts_name"] = epg.text(x[2:2 + n]) or r["ts_name"]
            k += 6 + dl
    for sec in sections(b, 0x11):                   # SDT(自分の TS)
        if sec[0] != 0x42:
            continue
        r["tsid"] = sec[3] << 8 | sec[4]
        r["nid"] = r["nid"] or (sec[8] << 8 | sec[9])
        end = 3 + ((sec[1] & 15) << 8 | sec[2]) - 4
        k = 11
        while k + 5 <= end:
            sid = sec[k] << 8 | sec[k + 1]
            dl = (sec[k + 3] & 15) << 8 | sec[k + 4]
            for tag, x in descriptors(sec[k + 5:k + 5 + dl]):
                if tag == 0x48 and len(x) >= 2:     # サービス記述子
                    pl = x[1]
                    nl = x[2 + pl]
                    r["services"].setdefault(sid, {}).update(
                        type=x[0], name=epg.text(x[3 + pl:3 + pl + nl]))
            k += 5 + dl
    for pid in range(0x1FC8, 0x1FD0):               # ワンセグの PMT
        for sec in sections(b, pid):
            if sec[0] == 2:
                sid = sec[3] << 8 | sec[4]
                r["services"].setdefault(sid, {})["oneseg"] = True
    return r


class Failed(Exception):
    """同期できない以外の理由で受けられない(Airspy を開けないなど)"""


def receive(C, ch, seconds):
    """1チャンネルを受けて TS を返す。同期できなければ b""。ほかの失敗は「局なし」と区別して Failed"""
    t = receiver._Tuner(C, print, None)             # コマンドと環境は dtvpod の受信と同じものを使う
    with tempfile.TemporaryDirectory() as d:
        out = Path(d) / "scan.ts"
        try:
            cmd = t.cmd(ch, 0)
        except OSError as e:
            raise Failed(e)
        cmd[cmd.index("-o") + 1] = str(out)
        try:
            p = subprocess.run(cmd + ["--seconds", str(seconds)], env=t.env(), stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, timeout=seconds + 60)
        except subprocess.TimeoutExpired:
            raise Failed("受信プログラムが終わらない")
        if p.returncode == 0 and out.is_file():
            return out.read_bytes()
        if "同期できませんでした" in p.stderr:
            return b""
        raise Failed((p.stderr.strip().splitlines() or [f"終了コード {p.returncode}"])[-1])


def busy(guard):
    """Airspy を使ってはいけない理由。よければ None"""
    ps = subprocess.run(["pgrep", "-af", "python.*oneseg_record"], capture_output=True, text=True).stdout
    if ps.strip():
        return "Airspy を受信中のプロセスがあります(dtvpod が受信中なら、止めてから行う): " + ps.splitlines()[0][:100]
    return guard.busy()


def chans(args):
    out = []
    for a in args:
        if "-" in a:
            x, y = a.split("-", 1)
            out += range(int(x), int(y) + 1)
        else:
            out.append(int(a))
    return out or list(range(13, 63))


def show(found):
    if not found:
        print("見つかったチャンネルはありません")
        return
    print("\n== 見つかった局")
    for ch, r in found:
        for sid, s in sorted(r["services"].items()):
            if s.get("oneseg"):
                print(f"  {ch}ch  {r['ts_name'] or '?'}  リモコン{r['key'] or '?'}  "
                      f"ワンセグのサービスID {sid}  {s.get('name', '')}")
    print("\n== stations.conf の行の案(局ID は仮。英数字で好きな名前にしてよい)")
    known = {}
    try:                                    # いまの stations.conf にある局は、その局ID を使う
        known = {st.sid: st.id for st in receiver.load_stations(BASE / "stations.conf").values()}
    except OSError:
        pass
    for ch, r in found:
        one = [sid for sid, s in sorted(r["services"].items()) if s.get("oneseg")]
        for i, sid in enumerate(one):
            ident = known.get(sid) or f"CH{ch}" + (f"x{i + 1}" if len(one) > 1 else "")
            name = "".join((r["services"][sid].get("name") or r["ts_name"] or ident).split())
            print(f"{ident:8} {name:12} {ch}  {sid}")


def main():
    a = sys.argv[1:]
    if a[:1] == ["--ts"]:
        found = []
        for f in a[1:]:
            r = parse(Path(f).read_bytes())
            m = re.search(r"ch(\d+)", Path(f).name)
            found.append((m.group(1) if m else Path(f).stem, r))
        show(found)
        return
    C = dtvpod.load_conf()
    sec = 8.0                               # 1チャンネルの秒数
    guard = receiver.Guard(C, print)
    guard.reset()
    found, t0 = [], time.time()
    for n, ch in enumerate(chans(a)):
        why = busy(guard) or (guard.health() if n and n % 3 == 0 else None)
        if why:
            print(f"中止: {why}")
            break
        print(f"{ch}ch ...", end=" ", flush=True)
        try:
            b = receive(C, ch, sec)
        except Failed as e:
            print(time.strftime("%H:%M:%S"), f"中止: 受けられません({e})")
            break
        if not b:
            print("なし")
            continue
        r = parse(b)
        one = [s.get("name") or "?" for s in r["services"].values() if s.get("oneseg")]
        print(f"{r['ts_name'] or '?'}  ワンセグ {len(one)}局 {' '.join(one)}  ({len(b) // 1000}KB)")
        found.append((ch, r))
    print(f"({time.time() - t0:.0f}秒)")
    show(found)


if __name__ == "__main__":
    main()
