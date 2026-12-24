"""緊急地震速報(警報)が出たら、ためておいた少し前の映像からさかのぼって録る。
速報は P2P地震情報の API(https://www.p2pquake.net/develop/json_api_v2/)で知る。
録画専用。遅れや欠けがありうるので、身を守るための通知には使わないこと。
放送の音でも見つける(sound.py): 緊急地震速報のチャイム(API より数秒早い。API が止まっていても録れる)と、
ニュース速報のチャイム(見本の音があるとき。少し前から数分だけ録る)。
緊急警報放送は、番組の案内(PMT)の緊急情報の印で見つける。見つけたものは alerts.json に記録する。"""
import collections, json, re, threading, time, unicodedata, urllib.request
from pathlib import Path


def when(s):
    """API の時刻(日本時間の文字列)を秒にする"""
    return time.mktime(time.strptime(s[:19], "%Y/%m/%d %H:%M:%S"))


class Eew:
    def __init__(self, conf, st, work, jobs, log, stream, max_age=600):
        on = lambda k: conf.get(k, "no") == "yes"
        self.st = st                    # 見張る局(NHK総合)
        self.api = on("EEW_API")        # P2P地震情報の API を見るか
        self.url = conf.get("EEW_URL", "https://api.p2pquake.net/v2/history")
        self.poll = max(float(conf.get("EEW_POLL", "10")), 3)
        self.before = float(conf.get("EEW_BEFORE", "120"))
        self.length = float(conf.get("EEW_MINUTES", "30")) * 60
        self.stream = stream            # 呼ぶと、見張る局の受信を始める関数
        self.work, self.jobs, self.log = Path(work), jobs, log
        self.max_age = max_age          # これより古い速報は無視する(秒)
        self.lock = threading.Lock()
        self.rec = None                 # 録画中の情報
        self.seen = set()
        self.buf = collections.deque()  # (届いた時刻, データ)
        self.news_before = float(conf.get("NEWS_BEFORE", "60"))
        self.news_length = float(conf.get("NEWS_MINUTES", "5")) * 60
        self.ear = None
        self.ews = None
        self.notes_path = Path(conf.get("ALERT_LOG") or Path(__file__).with_name("alerts.json"))
        try:
            self.notes = json.loads(self.notes_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.notes = []
        # 国民保護情報(J アラート)は字幕の言葉で見つける。普段のニュースにも出る「ミサイル」だけでは反応しない
        words = conf.get("JALERT_WORDS", "") if on("JALERT") else ""
        self.jwords = [unicodedata.normalize("NFKC", w).strip() for w in words.split(",") if w.strip()]
        self.cap = None
        if self.jwords:
            import caption
            self.cap = caption.PesReader()
        if on("EWS"):
            import sound
            self.ews = sound.Ews()
        rinji = conf.get("RINJI_WAV") if on("RINJI") else None
        if on("EEW_CHIME") or on("NEWS") or on("EWS_AUDIO") or on("SIREN") or rinji:
            try:
                import sound
                self.ear = sound.Listener(conf.get("FFMPEG", "ffmpeg"), self.heard, log,
                                          float(conf.get("EEW_CHIME_THRESHOLD", "0.4")) if on("EEW_CHIME") else None,
                                          (conf.get("NEWS_WAV") or None) if on("NEWS") else "no", float(conf.get("NEWS_THRESHOLD", "0.6")),
                                          str(Path(__file__).parent / rinji) if rinji else None,
                                          float(conf.get("RINJI_THRESHOLD", "0.5")),
                                          on("EWS_AUDIO"),
                                          int(conf.get("NEWS_PON_COUNT", "4")),
                                          on("SIREN"))
            except Exception as e:      # numpy が無いなど。ほかの見つけ方だけで続ける
                log(f"チャイムの聞き取りを使えません: {e!r}")

    def start(self):
        for f in (self.receive,) + ((self.watch,) if self.api else ()):
            threading.Thread(target=f, daemon=True).start()
        if self.ear:
            self.ear.start()

    # ---- 記録 ----
    def note(self, kind, text, r=None, score=None):
        """見つけたことを記録する(self.lock の中で呼ぶ)。r があれば、その録画と結びつける"""
        e = {"time": int(time.time()), "kind": kind, "text": text}
        if score is not None:
            e["score"] = round(score, 2)
        self.notes.append(e)
        del self.notes[:-500]
        if r is not None:
            r.setdefault("notes", []).append(e)
        self.save_notes()

    def save_notes(self):
        try:
            tmp = self.notes_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.notes, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.notes_path)
        except OSError as e:
            self.log(f"速報の記録を保存できません: {e!r}")

    # ---- 緊急警報放送 ----
    def warned(self, on, level):
        now = time.time()
        with self.lock:
            if on == "on":
                kind = "第1種" if level == 1 else "第2種"
                self.log(f"緊急警報放送({kind})を検知: {self.before:.0f}秒前から録ります")
                r = self.begin(now, "ews", now - self.before, quiet=True)
                r["end"] = max(r["end"], now + self.length)
                r["ews"] = kind
                self.note("ews", f"緊急警報放送({kind})が始まった", r)
            elif on == "end":
                kind = "第1種" if level == 1 else "第2種"
                self.log(f"緊急警報放送の終了の印({kind})を検知(試験放送かもしれない)")
                r = self.rec
                if not r:
                    r = self.begin(now, "ews", now - self.news_before, quiet=True)
                    r["end"] = max(r["end"], now + 300)
                r.setdefault("ews", f"終了・試験信号({kind})")
                self.note("ews", f"緊急警報放送の終了の印({kind}。試験放送かもしれない)", r)
            else:
                self.log("緊急警報放送が終わった")
                self.note("ews", "緊急警報放送が終わった", self.rec)

    # ---- 国民保護情報(字幕の言葉) ----
    def read_caption(self, b):
        import caption
        for pes in self.cap.feed(b):
            c = caption.statement(pes)
            if not c:
                continue
            text = re.sub(r"\s", "", unicodedata.normalize("NFKC", c[2]))
            hit = [w for w in self.jwords if w in text]
            if hit:
                self.jalert(hit, c[2].strip())

    def jalert(self, hit, text):
        now = time.time()
        with self.lock:
            r = self.rec
            first = not r or "jalert" not in r["kinds"]
            if first:
                self.log(f"国民保護情報らしい字幕を検知({'・'.join(hit)}): {self.before:.0f}秒前から録ります")
            r = self.begin(now, "jalert", now - self.before)
            r["end"] = max(r["end"], now + self.length)
            if first or now - r.get("jnote", 0) > 300:     # 記録は5分に1回まで
                r["jnote"] = now
                self.note("jalert", f"国民保護情報らしい字幕「{text[:60]}」", r)

    # ---- 放送のチャイムで見つけた ----
    def heard(self, kind, score):
        now = time.time()
        with self.lock:
            r = self.rec
            if kind == "rinji":
                if not r or "rinji" not in r["kinds"]:
                    self.log(f"NHK の臨時放送チャイムを検知(似ている度合い {score:.2f}): {self.before:.0f}秒前から録ります")
                r = self.begin(now, "rinji", now - self.before)
                r["end"] = max(r["end"], now + self.length)
                self.note("rinji", "NHK の臨時放送チャイム(鉄琴の旋律。震度6弱以上などで全波をつなぐ合図)", r, score)
            elif kind == "siren":
                if not r or "jalert" not in r["kinds"]:
                    self.log(f"国民保護サイレンらしい音を検知(滑った秒数 {score:.1f}): {self.before:.0f}秒前から録ります")
                r = self.begin(now, "jalert", now - self.before)
                r["end"] = max(r["end"], now + self.length)
                self.note("jalert", f"国民保護サイレンらしい音(高さが上がり下がりする音が{score:.0f}秒)", r)
            elif kind == "ews_audio":
                info = score
                what = {"start1": "第1種開始信号", "start2": "第2種開始信号(津波警報)",
                        "end": "終了信号(毎月の試験放送も同じ形)"}.get(info.get("kind"), "信号")
                d = info.get("date")
                extra = (f" {d[0]}月{d[1]}日" if d else "") + (" 地域" + ",".join(info["area"]) if info.get("area") else "")
                self.log(f"緊急警報放送の{what}を音で検知({info.get('count')}回{extra})")
                if info.get("kind") == "end":       # 試験・終了: 短く録る
                    r = self.begin(now, "ews", now - self.news_before)
                    r["end"] = max(r["end"], now + self.news_length)
                    r.setdefault("ews", "終了・試験信号")
                else:
                    r = self.begin(now, "ews", now - self.before)
                    r["end"] = max(r["end"], now + self.length)
                    r["ews"] = "第2種" if info.get("kind") == "start2" else "第1種"
                self.note("ews", f"緊急警報放送の{what}(音で検知{extra})", r)
            elif kind == "eew":
                if not r or "eew" not in r["kinds"]:
                    self.log(f"緊急地震速報のチャイムを放送で検知(似ている度合い {score:.2f})")
                r = self.begin(now, "eew", now - self.before)
                r["end"] = max(r["end"], now + self.length)
                self.note("eew_chime", "緊急地震速報のチャイム(放送の音)", r, score)
            else:
                what = f"赤文字テロップの音(ポーン{score:.0f}回)" if score >= 2 else f"ニュース速報のチャイム(似ている度合い {score:.2f})"
                if not r:
                    self.log(f"{what}を検知: {self.news_before:.0f}秒前から録ります")
                elif "news" not in r["kinds"]:
                    self.log(f"{what}を検知")
                r = self.begin(now, "news", now - self.news_before)
                r["end"] = max(r["end"], now + self.news_length)
                self.note("news", what + "(地震の震度速報か重大ニュース)", r)

    def begin(self, now, kind, frm, quiet=False):
        """録画を始める(録画中なら、その録画に種類を足す)。self.lock の中で呼ぶ"""
        r = self.rec
        if not r:
            r = self.rec = {"alert": now, "events": {}, "f": None, "kinds": set(), "end": 0, "from": frm}
            if kind == "eew" and not quiet:
                self.log(f"緊急地震速報: {self.before:.0f}秒前から録ります")
        r["kinds"].add(kind)
        if not r["f"]:
            r["from"] = min(r["from"], frm)
        return r

    # ---- 速報を見張る ----
    def watch(self):
        err = 0
        while True:
            try:
                req = urllib.request.Request(self.url + "?codes=556&limit=10",
                                             headers={"User-Agent": "json-client/1.0"})
                with urllib.request.urlopen(req, timeout=10) as r:
                    L = json.load(r)
                if err >= 6:
                    self.log("緊急地震速報の確認が復旧しました")
                err = 0
                for x in reversed(L):       # 古い順に
                    self.alert(x)
            except Exception as e:
                err += 1
                if err == 6:
                    self.log(f"緊急地震速報を確認できません: {e!r}(続けて試します)")
            time.sleep(self.poll)

    def alert(self, x):
        if x.get("code") != 556 or x.get("id") in self.seen:
            return
        self.seen.add(x.get("id"))
        now, t = time.time(), when(x["issue"]["time"])
        if x.get("test") or now - t > self.max_age:
            return
        ev = x["issue"].get("eventId")
        with self.lock:
            r = self.rec
            if x.get("cancelled"):
                if r and ev in r["events"]:
                    r["events"][ev]["cancelled"] = True
                    self.log("緊急地震速報の取り消し(録画は続けます)")
                return
            name = ((x.get("earthquake") or {}).get("hypocenter") or {}).get("name") or ""
            prefs = [a.get("pref") for a in x.get("areas") or [] if a.get("pref")]
            if not r:
                self.log(f"緊急地震速報 {name}: {self.before:.0f}秒前から録ります")
            elif not r["events"]:
                self.log(f"緊急地震速報 {name}: API でも確認(録画中の録画を続けます)")
            if not r or not r["events"]:
                r = self.begin(now, "eew", now - self.before, quiet=True)
                r["alert"] = min(r["alert"], t)
            elif ev not in r["events"]:
                self.log(f"緊急地震速報 {name}: 録画を延ばします")
            if ev not in r["events"]:
                where = "、".join(dict.fromkeys(prefs))
                self.note("eew", f"緊急地震速報(警報) {name}" + (f" 強い揺れ: {where}" if where else ""), r)
            e = r["events"].setdefault(ev, {"name": "", "prefs": [], "cancelled": False})
            e["name"] = name or e["name"]
            e["prefs"] += [p for p in dict.fromkeys(prefs) if p not in e["prefs"]]
            r["end"] = max(r["end"], now + self.length)

    # ---- 受信し続けて、ためる・書く ----
    def receive(self):
        bad = 0
        while True:
            try:
                with self.stream() as r:
                    while True:
                        b = r.read(188 * 64)
                        b = b[:len(b) // 188 * 188]
                        if not b:
                            raise OSError("配信が途切れました")
                        if bad >= 3:
                            self.log("速報用の受信が復旧しました")
                        bad = 0
                        self.feed(b)
            except Exception as e:
                bad += 1
                if bad == 3:
                    self.log(f"速報用の受信エラー: {e!r}(つなぎ直し続けます)")
            try:
                self.feed(b"")              # 途切れている間も、終わりの時刻は見る
            except Exception as e:
                self.log(f"速報の録画のエラー: {e!r}")
            time.sleep(3)

    def feed(self, b):
        now = time.time()
        if b:
            self.buf.append((now, b))
            if self.ear:
                self.ear.put(b)
            if self.ews:
                for on, lv in self.ews.feed(b):
                    self.warned(on, lv)
            if self.cap:
                try:
                    self.read_caption(b)
                except Exception as e:
                    self.log(f"速報用の字幕の読み取りエラー: {e!r}")
                    self.cap = type(self.cap)()
        while self.buf and self.buf[0][0] < now - self.before:
            self.buf.popleft()
        with self.lock:
            r = self.rec
            if not r:
                return
            if self.ews and self.ews.on:            # 緊急警報放送の間は録り続ける
                r["end"] = max(r["end"], now + 300)
            try:
                if not r["f"]:
                    keep = [(t, x) for t, x in self.buf if t >= r["from"]]
                    r["begun"] = keep[0][0] if keep else now
                    r["ts"] = self.work / (time.strftime(
                        "%Y%m%d_%H%M", time.localtime(r["alert"])) + f"_eew_{int(now)}.ts")
                    r["f"] = open(r["ts"], "wb")
                    b = b"".join(x for _, x in keep)
                r["f"].write(b)
            except Exception:
                self.rec = None             # ディスクの異常など。次の速報に備える
                raise
            if now < r["end"]:
                return
            self.rec = None
        r["f"].close()
        self.finish(r)

    def finish(self, r):
        ev = list(r["events"].values())
        names = list(dict.fromkeys(e["name"] for e in ev if e["name"]))
        prefs = list(dict.fromkeys(p for e in ev for p in e["prefs"]))
        if "ews" in r["kinds"]:
            name = f'緊急警報放送({r.get("ews", "")})' + (" " + "・".join(names[:3]) if names else "")
            desc = self.st.name + "の緊急警報放送の信号で検知して録画"
            feeds = ["緊急警報放送"] + (["緊急地震速報"] if "eew" in r["kinds"] else [])
        elif "jalert" in r["kinds"]:
            name = "国民保護情報(Jアラート)"
            desc = self.st.name + "の字幕の言葉(国民保護・Jアラート・避難の呼びかけ)か、国民保護サイレンの音で検知して録画"
            feeds = ["国民保護情報"] + (["緊急地震速報"] if "eew" in r["kinds"] else [])
        elif "eew" in r["kinds"]:
            name = ("緊急地震速報 " + "・".join(names[:3]) + ("ほか" if len(names) > 3 else "")) if names else "緊急地震速報(放送で検知)"
            if ev and all(e["cancelled"] for e in ev):
                name += "(取り消し)"
            if ev:
                desc = "強い揺れが予想された地域: " + ("、".join(prefs) or "不明")
            else:
                desc = "放送のチャイムで検知"
            feeds = ["緊急地震速報"] + (["NHK 臨時放送"] if "rinji" in r["kinds"] else [])
        elif "rinji" in r["kinds"]:
            name, desc, feeds = "NHK 臨時放送", "NHK の臨時放送チャイム(鉄琴の旋律)で検知して録画", ["NHK 臨時放送"]
        else:
            name, desc, feeds = "ニュース速報", self.st.name + "の赤文字テロップの音(地震の震度速報・重大ニュース)で検知して録画", ["ニュース速報"]
        meta = {"pid": f'eew{int(r["alert"])}', "name": name.strip(), "start": r["alert"],
                "end": r["end"], "begun": r["begun"], "ts": str(r["ts"]),
                "station": self.st.id, "feeds": feeds, "desc": desc, "keep": 0}     # 速報系は自動では消さない
        Path(str(r["ts"]) + ".json").write_text(
            json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        self.log(f'録画終了 {name} {r["ts"].stat().st_size // 1000000}MB')
        with self.lock:
            for e in r.get("notes", []):
                e["pid"] = meta["pid"]
            self.save_notes()
        self.jobs.put(meta)
