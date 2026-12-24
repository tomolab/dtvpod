"""番組の選び方(keywords.txt)。書き方は keywords.txt の先頭にある。"""
import collections, re, time, unicodedata
from pathlib import Path

Rule = collections.namedtuple("Rule", "line word regex stations nots once times norerun feed keep days")
MARKS = re.compile("[\U0001F200-\U0001F2FF]")
RERUN = re.compile("\U0001F21E|[\\[(【]再[\\])】]")


def norm(s):
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", s or "")).strip()


def clean(name):
    """番組名から 字・二 などの囲み文字を除き、全角の英数を半角にする"""
    return norm(MARKS.sub("", name or ""))


def day(t):
    """放送の日付(朝5時で区切る)"""
    return time.strftime("%Y%m%d", time.localtime(t - 5 * 3600))


def hm(t, base=None):
    """朝5時までは前の日の24〜28時台として書く(25:30 など)"""
    d, b = time.localtime(t), time.localtime((t if base is None else base) - 5 * 3600)
    n = round((time.mktime(d[:3] + (0,) * 5 + (-1,)) - time.mktime(b[:3] + (0,) * 5 + (-1,))) / 86400)
    return f"{d.tm_hour + 24 * n}:{d.tm_min:02d}"


def load(path, warn=lambda s: None, stations=None):
    rules, nots = [], []
    for ln in Path(path).read_text(encoding="utf-8").splitlines():
        ln = ln.strip()
        if not ln or ln.startswith("#"):
            continue
        if ln.startswith("!"):
            if norm(ln[1:]):
                nots.append(norm(ln[1:]).lower())
            continue
        regex, rest = None, ln
        m = re.match(r"/(.+)/(?=\s|$)", ln)
        if m:                                   # /正規表現/ は番組名だけを見る
            try:
                regex = re.compile(m.group(1))
            except re.error as e:
                warn(f"keywords.txt の正規表現の誤り: {ln} ({e})")
                continue
            rest = ln[m.end():]
        st, no, once, norerun, times, word, bad = None, [], False, False, [], [], False
        feed = m.group(1) if m else ""
        named = keep = days = None
        for tok in rest.split():
            low = tok.lower()
            if tok.startswith("@") and len(tok) > 1:
                st = set()
                for x in tok[1:].split(","):
                    # @NHK のように ID の頭だけ書くと、その字で始まる局すべて
                    g = {k for k in stations or () if k.startswith(x)} if x else set()
                    st |= {x} if stations is None or x in stations else g
                    if x and stations is not None and x not in stations and not g:
                        warn(f"keywords.txt に知らない局: {ln}")
            elif tok.startswith("-") and len(tok) > 1:
                no.append(norm(tok[1:]).lower())
            elif low == "once":
                once = True
            elif low in ("rerun", "norerun"):    # 再放送は、書かなくても録る
                norerun = low == "norerun"
            elif low == "nofeed":
                named = ""
            elif low == "feed":
                pass
            elif low.startswith("feed="):
                named = tok[5:]
            elif low.startswith("keep="):
                if re.match(r"\d+(\.\d+)?$", low[5:]):
                    keep = float(low[5:])
                else:
                    bad = True
            elif low.startswith("day="):
                days = {"月火水木金土日".find(c) for c in tok[4:].replace(",", "")}
                bad = bad or not days or -1 in days
            elif low.startswith("time="):
                for r in tok[5:].split(","):
                    t = re.match(r"(\d{1,2}):(\d\d)-(\d{1,2}):(\d\d)$", r)
                    if not t:
                        bad = True
                        continue
                    a, b, c, d = map(int, t.groups())
                    times.append(((a * 60 + b) % 1440, (c * 60 + d) % 1440))
            else:
                word.append(tok)
        word = norm(" ".join(word))
        if bad or (regex and word) or not (regex or word):
            # 条件を読み落として録りすぎないよう、誤りのある行は使わない
            warn(f"keywords.txt の書き方の誤り(この行は使いません): {ln}")
            continue
        rules.append(Rule(ln, word.lower(), regex, st, no, once, times, norerun,
                          named if named is not None else feed or word, keep, days))
    return rules, nots


def texts(p):
    return [("番組名", clean(p.get("name"))), ("説明", norm(p.get("desc")))]


def hit(rule, sid, p, tx):
    """当たれば、どこに当たったかを返す"""
    if rule.stations is not None and sid not in rule.stations:
        return None
    if rule.norerun and RERUN.search(p.get("name") or ""):
        return None
    if rule.days and time.localtime(p["start"] - 5 * 3600).tm_wday not in rule.days:
        return None
    if rule.times:
        t = time.localtime(p["start"])
        t = t.tm_hour * 60 + t.tm_min
        if not any((a <= t < b) if a <= b else (t >= a or t < b) for a, b in rule.times):
            return None
    if rule.regex:
        where = "番組名" if rule.regex.search(tx[0][1]) else None
    else:
        where = next((k for k, v in tx if rule.word in v.lower()), None)
    if where and any(n in v.lower() for n in rule.nots for _, v in tx):
        return None
    return where


def keep_days(K):
    """残す日数。0 は消さない。複数の行に当たったら長いほう。どの行にも無ければ None(dtvpod.conf に従う)"""
    K = [k for k in K if k is not None]
    return None if not K else 0 if 0 in K else max(K)


def select(guide, rules, nots, now, history=(), manual=None):
    """録る番組を、始まる順に返す。guide は {局ID: 番組のリスト}、
    history は録り始めた番組の {"pid","station","name","start"}(once の判定に使う)"""
    seen = {(h["station"], h["name"], day(h["start"])): h["pid"] for h in history}
    L = []
    for sid, ps in guide.items():
        L += [(p["start"], sid, p) for p in ps
              if p.get("name") and p["dur"] > 1
              and p["start"] + p["dur"] > now]
    out = []
    for _, sid, p in sorted(L, key=lambda x: (x[0], x[1])):
        act = (manual or {}).get(str(p["id"]), {}).get("action")
        if act == "skip":
            continue
        if "_tx" not in p:
            p["_tx"] = texts(p)         # 同じ番組表のあいだ使い回す
        tx = p["_tx"]
        if act != "add" and any(n in v.lower() for n in nots for _, v in tx):
            continue
        H = [(r, w) for r in rules for w in [hit(r, sid, p, tx)] if w]
        key = (sid, tx[0][1], day(p["start"]))
        H = [(r, w) for r, w in H if not (r.once and seen.get(key, p["id"]) != p["id"])]
        if not H and act != "add":
            continue
        seen.setdefault(key, p["id"])
        out.append(dict(p, station=sid, title=tx[0][1],
                        feeds=list(dict.fromkeys(r.feed for r, _ in H if r.feed)),
                        keep=keep_days([r.keep for r, _ in H]),
                        manual=act == "add",
                        reason=f"「{H[0][0].line}」が{H[0][1]}に一致" if H else "番組表で個別に指定"))
    return out
