"""ブラウザの画面(ui.html)からの操作の受け口。d は dtvpod 本体。
認証は無い(家の中の LAN や VPN だけで使う)。よそのサイトのページから操作されないよう、
変更には X-Dtvpod の見出しを求め、知らない名前でのアクセスを断る。"""
import json, os, re, time
from pathlib import Path

import rules

OK_HOST = re.compile(r"(localhost|[\d.]+|\[[0-9a-fA-F:]+\]|[A-Za-z0-9-]+|[A-Za-z0-9-]+\.local|[A-Za-z0-9.-]+\.ts\.net)(:\d+)?$")
DOW = "月火水木金土日"


class Bad(Exception):
    pass


def host_ok(h):
    return bool(OK_HOST.match(h or ""))


def brief(p, state="", reason=""):
    return {"id": p["id"], "start": p["start"], "dur": p["dur"],
            "title": rules.clean(p.get("name")), "state": state, "reason": reason,
            "genre": p.get("genre", 15),
            "cc": "\U0001F211" in (p.get("name") or "")}     # 番組名の囲み文字「字」= 字幕放送


def suggest(d, p, sid):
    """「毎週」で keywords.txt に足す行の案"""
    t = rules.clean(p.get("name"))
    s = re.sub(r"^([\[【<〈(].*?[\]】>〉)]\s*)+", "", t)
    s = re.split(r"\s*[▽▼★☆◆「『#【〈<(\[]|\s*第\d|\s+\S*[▽▼]", s)[0].strip()
    s = " ".join(x for x in (s if len(s) > 1 else t).split() if x[0] not in "@-!#/" and "=" not in x)
    st = p["start"]
    a, b = (rules.hm(st + x * 60, st).zfill(5) for x in (-30, 31))
    day = DOW[time.localtime(st - 5 * 3600).tm_wday]
    return f"{s} @{sid} day={day} time={a}-{b}"


def find(d, pid):
    for sid, L in d.GUIDE.data.items():
        for p in L:
            if p["id"] == pid:
                return sid, p
    raise Bad("番組が見つかりません(終わったか、番組表が変わりました)")


_VTT = {}      # 字幕の検索用: ファイル名 → (更新時刻, [(秒, 字幕の文, 比べる形)])


def _norm(t):
    import unicodedata
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", t)).lower()


def _cues(f):
    m = f.stat().st_mtime
    c = _VTT.get(f.name)
    if c and c[0] == m:
        return c[1]
    L, t, buf = [], None, []
    for line in f.read_text(encoding="utf-8", errors="replace").splitlines() + [""]:
        x = re.match(r"(?:(\d+):)?(\d+):(\d+(?:\.\d+)?) -->", line)
        if x:
            t = int(x.group(1) or 0) * 3600 + int(x.group(2)) * 60 + float(x.group(3))
            buf = []
        elif line.strip() and t is not None:
            buf.append(line.strip())
        elif not line.strip() and t is not None and buf:
            txt = " ".join(buf)
            L.append((t, txt, _norm(txt)))
            t, buf = None, []
    _VTT[f.name] = (m, L)
    return L


def search(d, q, limit=300):
    """録画の字幕から探す。語を空白で区切ると、すべてを含む字幕(前後1つずつも含めて)に当たる"""
    words = [_norm(w) for w in q.split() if _norm(w)]
    if not words:
        raise Bad("探す語がありません")
    hits, n = [], 0
    for x, _ in d.items():               # 新しい順
        f = (d.OUT / x["file"]).with_suffix(".vtt")
        if not f.is_file():
            continue
        L = _cues(f)
        for i, (t, txt, k) in enumerate(L):
            near = "".join(c[2] for c in L[max(0, i - 1):i + 2])
            if all(w in k for w in words[:1]) and all(w in near for w in words):
                hits.append({"file": x["file"], "t": round(t, 1), "text": txt,
                             "before": L[i - 1][1] if i else "", "after": L[i + 1][1] if i + 1 < len(L) else ""})
                n += 1
                if n >= limit:
                    return hits, True
    return hits, False


def alert_station(d):
    """速報を見張る局。見張りを使わないか、ALERT_TAB="no" なら None(画面は速報の部分を出さない)"""
    if not d.EEW or d.C.get("ALERT_TAB", "yes") != "yes":
        return None
    return {"id": d.EEW.st.id, "name": d.EEW.st.name}


def live_why(d, sid, err):
    """ライブ視聴を始められない理由を、画面に出す文にする"""
    hm = lambda t: rules.hm(t)
    if "受信中" in err:         # 録画などで別のチャンネルを受けている
        for r in list(d.REC.values()):
            if r["station"] != sid:
                n = d.ST[r["station"]].name if r["station"] in d.ST else ""
                return (f'{n}の「{r["title"]}」を録画中のため、いまは見られません。'
                        f'録画は {hm(r["end"])} までの予定です。このまま待つと、受けられるようになったら始まります')
        return "ほかのチャンネルを受信中のため、いまは見られません。このまま待つと、受けられるようになったら始まります"
    if "Airspy を使いません" in err:
        t = d.RX.tuner.guard.until()
        return (err.split(" のため Airspy")[0] + " のため、いまは受信できません"
                + (f"({hm(t)} ごろまで)" if t else ""))
    return "受信できません。つなぎ直しています(" + err[:80] + ")"


def get(d, path, q):
    if path == "/api/guide":
        day = q.get("day") or rules.day(time.time())
        if not re.match(r"\d{8}$", day):
            raise Bad("日付の誤り")
        a = time.mktime(time.strptime(day + "05", "%Y%m%d%H"))
        b = a + 86400
        hours = float(d.C.get("GUIDE_HOURS", "8"))
        if hours and not q.get("day"):      # 日付の指定が無ければ、いまの1時間前(正時)から hours 時間先まで
            a = time.time() // 3600 * 3600 - 3600
            b = time.time() + hours * 3600
        plan = {p["id"]: p for p in d.GUIDE.planned}
        man, out = d.manual(), []
        for sid, st in d.ST.items():
            L = []
            for p in d.GUIDE.data.get(sid, []):
                s, e = p["start"], p["start"] + p["dur"]
                if e <= a or s >= b or not p.get("name"):
                    continue
                pid = p["id"]
                state = ("rec" if pid in d.ACTIVE else "plan" if pid in plan and pid not in d.STOPPED
                         else "skip" if man.get(str(pid), {}).get("action") == "skip" else "")
                L.append(brief(p, state, plan[pid]["reason"] if pid in plan else ""))
            out.append({"id": sid, "name": st.name, "programs": sorted(L, key=lambda x: x["start"])})
        return {"day": day, "from": int(a), "to": int(b), "now": int(time.time()), "stations": out,
                "alert": alert_station(d)}
    if path == "/api/program":
        sid, p = find(d, int(q.get("id", "0")))
        return dict(brief(p), station=sid, stationName=d.ST[sid].name, desc=rules.norm(p.get("desc")),
                    weekly=suggest(d, p, sid))
    if path == "/api/alerts":           # 速報の記録(新しい順)。録画があれば、その録画のファイル名を添える
        L = d.EEW.notes if d.EEW else []
        files = {x["file"].rsplit(".", 1)[0].split("_")[-1]: x["file"] for x, _ in d.items() if "_eew" in x["file"]}
        return {"alerts": [dict(e, file=files.get(e.get("pid"), "")) for e in reversed(L)],
                "recording": bool(d.EEW and d.EEW.rec), "alert": alert_station(d)}
    if path == "/api/status":
        rec = [dict(v, id=k) for k, v in list(d.REC.items())]
        if d.EEW and d.EEW.rec:
            kinds = d.EEW.rec["kinds"]
            title = next((t for k, t in (("ews", "緊急警報放送"), ("jalert", "国民保護情報"), ("eew", "緊急地震速報"),
                                         ("rinji", "NHK 臨時放送")) if k in kinds), "ニュース速報")
            rec.append({"id": 0, "station": d.EEW.st.id, "title": title,
                        "start": int(d.EEW.rec["alert"]), "end": int(d.EEW.rec["end"])})
        return {"now": int(time.time()), "recording": rec, "converting": d.JOBS.unfinished_tasks,
                "plan": [dict(brief(p, "plan", p["reason"]), station=p["station"])
                         for p in d.GUIDE.planned if p["id"] not in d.ACTIVE and p["id"] not in d.DONE],
                "stations": {k: v.name for k, v in d.ST.items()},
                "keep": d.C.get("KEEP_DAYS", "0"), "free": d.shutil.disk_usage(str(d.OUT)).free}
    if path == "/api/items":
        out = []
        pre = float(d.C.get("PRE_SECONDS", "5"))
        for x, _ in d.items():
            f = d.OUT / x["file"]
            # 動画の頭の放送時刻。記録の無い古い録画は、予定どおり録り始めたと見なす(1〜2秒ずれることがある)
            # 「途中から」の回は録り始めが分からないので、動画の頭からの時刻にする
            origin = x.get("origin") or (None if "途中から" in x["title"] else x["start"] - pre + max(pre - 1, 3))
            vtt = f.with_suffix(".vtt")
            out.append({"file": x["file"], "title": x["title"], "station": d.station_name(x), "sid": x["station"], "start": int(x["start"]),
                        "dur": int(x["duration"]), "subs": x.get("subs", 0), "size": f.stat().st_size,
                        "vtt": vtt.name if vtt.is_file() else "", "feeds": x.get("feeds", []), "desc": x.get("desc", ""), "origin": origin})
        return {"items": out, "feeds": [["すべて", "feed.xml"]] + [[n, d.feed_file(n)] for n in d.feed_names()],
                "base": d.C["BASE_URL"], "alert": alert_station(d)}
    if path == "/api/search":           # 字幕の検索
        hits, more = search(d, q.get("q", ""))
        return {"hits": hits, "more": more}
    if path == "/api/live":
        r = d.LIVE.status(q["station"], int(q.get("after") or 0))
        if r.get("on") and not r["ready"] and r.get("error"):
            r["why"] = live_why(d, q["station"], r["error"])
        if r.get("on"):     # 前後の番組。画面が、映っている時刻に合わせて番組名を替える
            now = time.time()
            r["programs"] = [brief(p) for p in d.GUIDE.data.get(q["station"], [])
                             if p.get("name") and p["start"] + p["dur"] > now - 1800
                             and p["start"] < now + 3 * 3600]
        return r
    if path == "/api/keywords":
        return {"text": d.KEYWORDS.read_text(encoding="utf-8")}
    raise Bad("知らない操作です")


def save_keywords(d, text):
    text = text.replace("\r\n", "\n").rstrip("\n") + "\n"
    tmp, warn = Path(str(d.KEYWORDS) + ".tmp"), []
    tmp.write_text(text, encoding="utf-8")
    rules.load(tmp, warn.append, d.ST)
    if warn:
        tmp.unlink()
        raise Bad("保存していません。" + " / ".join(warn))
    Path(str(d.KEYWORDS) + ".bak").write_bytes(d.KEYWORDS.read_bytes())
    os.replace(tmp, d.KEYWORDS)


def post(d, path, x):
    if path == "/api/manual":
        pid, act = int(x["id"]), x["action"]
        if act not in ("add", "skip", "clear"):
            raise Bad("知らない操作です")
        sid, p = find(d, pid)
        d.manual(pid, act, p["start"] + p["dur"])
        if act == "add" and pid not in d.ACTIVE:
            d.DONE.discard(pid)         # 止めた番組・途中の番組も、あらためて録る
            d.STOPPED.discard(pid)
        msg = {"add": "録画を予約しました", "skip": "この回を取り消しました", "clear": "元に戻しました"}[act]
        d.log(f'画面から {msg}: {rules.clean(p.get("name"))}')
    elif path == "/api/stop":
        pid = int(x["id"])
        if pid not in d.ACTIVE:
            raise Bad("録画中ではありません")
        d.STOPPED.add(pid)
        try:
            d.manual(pid, "skip", find(d, pid)[1]["start"] + 86400)
        except Bad:
            pass
        d.log("画面から録画を停止")
        msg = "録画を停止しました。ここまでの分は残ります"
    elif path == "/api/live":
        sid = str(x["station"])
        if sid not in d.ST:
            raise Bad("知らない局です")
        if x.get("stop"):
            d.LIVE.stop(sid)
            return {"message": ""}
        d.LIVE.start(sid)
        return d.LIVE.status(sid)
    elif path == "/api/keyword_add":
        line = str(x["line"]).strip()
        if not line or "\n" in line or line[0] in "#!":
            raise Bad("1行で書いてください")
        old = d.KEYWORDS.read_text(encoding="utf-8")
        if line in old.splitlines():
            raise Bad("同じ行がもうあります")
        save_keywords(d, old.rstrip("\n") + "\n" + line + "\n")
        msg = "キーワードに足しました"
    elif path == "/api/keywords":
        save_keywords(d, str(x["text"]))
        msg = "保存しました"
    elif path == "/api/delete":
        it = [(a, j) for a, j in d.items() if a["file"] == x["file"]]
        if not it:
            raise Bad("その録画はもうありません")
        d.remove(*it[0])
        d.feed()
        d.log(f'画面から削除 {it[0][0]["title"]}')
        return {"message": "消しました"}
    else:
        raise Bad("知らない操作です")
    d.GUIDE.plan(time.time(), fetch=False)
    return {"message": msg}
