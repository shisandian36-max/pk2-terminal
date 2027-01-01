#!/usr/bin/env python3
"""PK2 same-origin radar mirror.

Fetches the Cloudflare radar (keys + frames) for today and yesterday, writes compact
JSON under data/radar/ in the pk2-terminal clone, and commits/pushes only when the
data changed, at most once every 10 minutes, only between 11:00 and 24:00 Beijing time.
Display/data only: does not touch ticket rules, tickets or RankScore.
"""
import datetime as dt, json, os, re, subprocess, sys, time, urllib.request

REPO = os.environ.get("PK2_REPO", "/workspace/pk2/china_fallback/mirror_repo")
RADAR = "https://pk2-radar.shisandian36.workers.dev"
OUT = os.path.join(REPO, "data", "radar")
CACHE = os.environ.get("PK2_CACHE", "/workspace/pk2/china_fallback/cache")
STATE = os.environ.get("PK2_STATE", "/workspace/pk2/china_fallback/mirror_state.json")
LOG = os.environ.get("PK2_LOG", "/workspace/pk2/china_fallback/mirror.log")
MIN_PUSH_GAP = 600
KEEP_DAYS = 4
WRITER = os.environ.get("PK2_WRITER", "box")
HEARTBEAT_MAX_AGE = 540  # push a heartbeat at least every 9 minutes even if data is unchanged
BJ = dt.timezone(dt.timedelta(hours=8))

ROW = re.compile(r'(<tr[^>]*class="[^"]*bet-tb-tr[^"]*"[^>]*>)([\s\S]*?)(?=</tr>|$)', re.I)
ATTR = re.compile(r'([\w-]+)="([^"]*)"')
KEEP = ["class", "data-matchnum", "data-subactive", "data-isend", "data-homesxname", "data-awaysxname",
        "data-simpleleague", "data-matchdate", "data-matchtime", "data-rangqiu"]

def log(msg):
    line = dt.datetime.now(BJ).strftime("%Y-%m-%d %H:%M:%S") + " " + msg
    with open(LOG, "a") as f:
        f.write(line + "\n")
    print(line, flush=True)

def get(url, tries=3):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "pk2-mirror", "Cache-Control": "no-cache"})
            with urllib.request.urlopen(req, timeout=40) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:
            last = e
            time.sleep(2 + 3 * i)
    raise RuntimeError(f"fetch failed {url}: {last}")

def slim_rows(html, types):
    out = []
    for m in ROW.finditer(html or ""):
        a = dict(ATTR.findall(m.group(1)))
        sub = {}
        for x in (a.get("data-subactive") or "").split(","):
            if ":" in x:
                k, v = x.split(":", 1)
                sub[k] = v
        ended = a.get("data-isend") == "1" or "bet-tb-end" in (a.get("class") or "")
        odds = [[t, int(v), sp] for t, v, sp in re.findall(
            r'data-type="(' + types + r')"\s+data-value="(\d)"\s+data-sp="([\d.]*)"', m.group(2))]
        out.append([a.get("data-matchnum"), a.get("data-homesxname") or "", a.get("data-awaysxname") or "",
                    a.get("data-simpleleague") or "", a.get("data-matchdate") or "", a.get("data-matchtime") or "",
                    a.get("data-rangqiu") or "", 1 if ended else 0, sub.get("nspfdg") or "0", odds,
                    ",".join([
                        "nspfdg:" + (sub.get("nspfdg") if sub.get("nspfdg") in ("0", "1") else ""),
                        "spfdg:" + (sub.get("spfdg") if sub.get("spfdg") in ("0", "1") else ""),
                        "jqdg:1", "bfdg:1", "bqdg:1"])])
    return out

def slim_markets(fr):
    mk = []
    for k in fr.get("pin_markets") or []:
        t = k.get("type")
        per = k.get("period") if "period" in k else None
        if t in ("moneyline", "total"):
            if k.get("isAlternate"):
                continue
            if "period" in k and per != 0:
                continue
        elif t == "spread":
            if "period" in k and not (per == 0 or per is None):
                continue
        else:
            continue
        pr = {p.get("designation"): p for p in (k.get("prices") or [])}
        try:
            if t == "moneyline":
                row = [k.get("matchupId"), 0, pr["home"]["price"], pr["draw"]["price"], pr["away"]["price"]]
            elif t == "spread":
                row = [k.get("matchupId"), 1, pr["home"].get("points"), pr["home"]["price"], pr["away"]["price"]]
            else:
                pts = pr["over"].get("points")
                if pts is None:
                    pts = k.get("points")
                row = [k.get("matchupId"), 2, pts, pr["over"]["price"], pr["under"]["price"]]
        except KeyError:
            continue
        if "period" in k:
            row.append(per)
        mk.append(row)
    return mk

def frame(key):
    p = os.path.join(CACHE, key.replace(":", "_") + ".json")
    if os.path.exists(p):
        try:
            o = json.load(open(p))
            if o.get("ts_bj"):
                o["key"] = key
                return o
        except Exception:
            pass
    o = get(RADAR + "/get?key=" + key)
    o["key"] = key
    tmp = p + ".tmp"
    with open(tmp, "w") as f:
        json.dump(o, f, ensure_ascii=False)
    os.replace(tmp, p)
    return o

def build_day(day):
    kj = get(RADAR + "/keys?day=" + day)
    keys = sorted(kj if isinstance(kj, list) else (kj.get("keys") or []))
    missing = [k for k in keys if not os.path.exists(os.path.join(CACHE, k.replace(":", "_") + ".json"))]
    if missing:
        def prefetch(k):
            try:
                frame(k)
            except Exception:
                pass
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=12) as pool:
            list(pool.map(prefetch, missing))
    matchups, frames, failed = {}, [], []
    for key in keys:
        try:
            fr = frame(key)
        except Exception as e:
            failed.append(key)
            continue
        ids = []
        for m in fr.get("pin_matchups") or []:
            mid = m.get("id")
            ids.append(mid)
            lg = m.get("league")
            if isinstance(lg, dict):
                lg = lg.get("name") or ""
            home, away = m.get("home"), m.get("away")
            if (not home or not away) and m.get("participants"):
                P = {p.get("alignment"): p.get("name") for p in m["participants"]}
                home = home or P.get("home"); away = away or P.get("away")
            matchups[str(mid)] = [m.get("startTime"), lg or "", home, away]
        frames.append({"key": key, "ts_bj": fr.get("ts_bj"), "ids": ids, "mk": slim_markets(fr),
                       "tc": slim_rows(fr.get("tc_main_html"), "nspf|spf"),
                       "jq": slim_rows(fr.get("tc_jq_html"), "jqs|jq|zjq")})
    latest = frames[-1] if frames else None
    return {"v": 2, "format": "pk2-radar-mirror", "day": day, "keys": [f["key"] for f in frames],
            "latest_key": latest["key"] if latest else None, "latest_ts_bj": latest["ts_bj"] if latest else None,
            "n_frames": len(frames), "failed_keys": failed, "matchups": matchups, "frames": frames}

def git(*args, check=True):
    r = subprocess.run(["git", "-C", REPO] + list(args), capture_output=True, text=True)
    if check and r.returncode != 0:
        raise RuntimeError("git " + " ".join(args) + " failed: " + (r.stderr or r.stdout).strip()[:400])
    return r

# ===== PK87 scores mirror: ESPN scoreboards for today and yesterday, matched to 体彩 matches =====
SCORE_OUT = os.path.join(REPO, "data", "scores")
ESPN = "https://site.web.api.espn.com/apis/site/v2/sports/soccer/"
ESPN_LEAGUES = ["aus.1", "eng.1", "eng.2", "por.1", "esp.1", "ita.1", "ger.1", "fra.1", "uefa.champions"]
WEEK_CN = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]

def _status_cn(txt):
    s = str(txt or "").strip()
    low = s.lower()
    if low == "scheduled": return "未开赛"
    if low in ("ft", "full time", "final"): return "全场"
    if low in ("ht", "halftime"): return "中场"
    if low == "postponed": return "延期"
    if low in ("canceled", "cancelled"): return "取消"
    if low == "suspended": return "中断"
    if low == "abandoned": return "腰斩"
    if low == "delayed": return "推迟"
    return s

def _norm_team(s):
    s = str(s or "").lower()
    s = re.sub(r"\b(fc|afc|cf|sc|ac)\b", "", s)
    return re.sub(r"[^a-z0-9]", "", s)

_ALIAS = None
def _aliases():
    global _ALIAS
    if _ALIAS is None:
        _ALIAS = {}
        try:
            html = open(os.path.join(REPO, "index.html"), encoding="utf-8").read()
            m = re.search(r"const PK73_ALIAS = (\{.*?\});\n", html)
            if m:
                _ALIAS = json.loads(m.group(1))
        except Exception:
            _ALIAS = {}
    return _ALIAS

def _team_eq(a, b):
    x, y = _norm_team(a), _norm_team(b)
    if x and y and (x == y or y in x or x in y):
        return True
    for cn, ens in _aliases().items():
        if cn in str(a) or cn in str(b):
            for en in ens or []:
                c = _norm_team(en)
                if c and (c == x or c == y or (x and c in x) or (y and c in y)):
                    return True
    return False

def _cn_match(cn, espn_name):
    for en in (_aliases().get(cn) or []):
        if _team_eq(en, espn_name):
            return True
    return False

def _espn_events(day):
    d0 = dt.datetime.strptime(day, "%Y%m%d")
    dates = [day, (d0 + dt.timedelta(days=1)).strftime("%Y%m%d")]
    events, ok, fail = [], 0, 0
    def one(pair):
        lg, d = pair
        return get(ESPN + lg + "/scoreboard?dates=" + d, tries=2)
    from concurrent.futures import ThreadPoolExecutor
    pairs = [(lg, d) for lg in ESPN_LEAGUES for d in dates]
    with ThreadPoolExecutor(max_workers=12) as pool:
        futures = [pool.submit(one, pair) for pair in pairs]
        for fut in futures:
            try:
                jdata = fut.result()
                ok += 1
                events.extend(jdata.get("events") or [])
            except Exception:
                fail += 1
    return events, ok, fail

def _day_matches(day):
    path = os.path.join(OUT, day + ".json")
    if not os.path.exists(path):
        return []
    d = json.load(open(path))
    wk = WEEK_CN[dt.datetime.strptime(day, "%Y%m%d").weekday()]
    rows = {}
    for f in d.get("frames") or []:
        for r in f.get("tc") or []:
            no = (r[0] or "").strip()
            if no.startswith(wk) and no not in rows:
                rows[no] = r
    return [{"no": no, "home_cn": r[1], "away_cn": r[2]} for no, r in sorted(rows.items())]

def build_scores(day):
    events, ok, fail = _espn_events(day)
    matches = _day_matches(day)
    res = {}
    for m in matches:
        hit = None
        for e in events:
            c = (e.get("competitions") or [{}])[0]
            comps = c.get("competitors") or []
            h = next((x for x in comps if x.get("homeAway") == "home"), None)
            a = next((x for x in comps if x.get("homeAway") == "away"), None)
            if not h or not a:
                continue
            hn = (h.get("team") or {}).get("displayName", "")
            an = (a.get("team") or {}).get("displayName", "")
            if _cn_match(m["home_cn"], hn) and _cn_match(m["away_cn"], an):
                hit = (c, h, a)
                break
        base = {"home_cn": m["home_cn"], "away_cn": m["away_cn"]}
        if not hit:
            res[m["no"]] = dict(base, phase="pre", detail="未开赛", minute="", hg=None, ag=None, matched=False)
            continue
        c, h, a = hit
        st = c.get("status") or {}
        t = st.get("type") or {}
        phase, detail = "pre", _status_cn(t.get("shortDetail")) or "未开赛"
        if t.get("state") == "in":
            phase = "live"
        elif t.get("completed"):
            phase, detail = "final", "全场"
        def num(v):
            try: return int(v)
            except Exception: return None
        res[m["no"]] = dict(base, phase=phase, detail=detail, minute=st.get("displayClock") or "",
                            hg=num(h.get("score")), ag=num(a.get("score")),
                            espn=((h.get("team") or {}).get("displayName", "")) + " vs " + ((a.get("team") or {}).get("displayName", "")),
                            matched=True)
    return {"v": 1, "format": "pk2-scores-mirror", "day": day, "espn_requests_ok": ok, "espn_requests_failed": fail,
            "n_matches": len(matches), "n_matched": sum(1 for v in res.values() if v.get("matched")), "matches": res}

def update_scores(days, now):
    os.makedirs(SCORE_OUT, exist_ok=True)
    changed = False
    summary = []
    for day in days:
        try:
            s = build_scores(day)
        except Exception as e:
            log("scores error " + day + ": " + str(e)[:200])
            continue
        if s["espn_requests_ok"] == 0 or not s["n_matches"]:
            summary.append(day + " skipped (espn ok " + str(s["espn_requests_ok"]) + ", matches " + str(s["n_matches"]) + ")")
            continue
        path = os.path.join(SCORE_OUT, day + ".json")
        old = None
        if os.path.exists(path):
            try: old = json.load(open(path))
            except Exception: old = None
        if old and old.get("n_matched", 0) > s["n_matched"]:
            summary.append(day + " kept previous (matched " + str(old.get("n_matched")) + " > " + str(s["n_matched"]) + ")")
            continue
        cmp_keys = ("matches", "n_matched", "n_matches")
        if old and all(old.get(k) == s.get(k) for k in cmp_keys):
            summary.append(day + " unchanged")
            continue
        s["updated_at_bj"] = now.strftime("%Y-%m-%d %H:%M:%S")
        with open(path + ".tmp", "w") as f:
            json.dump(s, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(path + ".tmp", path)
        changed = True
        summary.append(day + " updated matched " + str(s["n_matched"]) + "/" + str(s["n_matches"]))
    cutoff = (now - dt.timedelta(days=KEEP_DAYS)).strftime("%Y%m%d")
    for fn in os.listdir(SCORE_OUT):
        m = re.fullmatch(r"(\d{8})\.json", fn)
        if m and m.group(1) < cutoff:
            os.remove(os.path.join(SCORE_OUT, fn)); changed = True
    return changed, "; ".join(summary)


def _parse_bj(s):
    try:
        return dt.datetime.strptime(s, "%Y-%m-%d %H:%M:%S").replace(tzinfo=BJ)
    except Exception:
        return None

def heartbeat_age_seconds(now):
    p = os.path.join(OUT, "heartbeat.json")
    try:
        h = json.load(open(p))
        t = _parse_bj(h.get("run_at_bj", ""))
        if t:
            return (now - t).total_seconds()
    except Exception:
        pass
    return None

def write_heartbeat(now, today_info, writer):
    scores_at = None
    sp = os.path.join(SCORE_OUT, now.strftime("%Y%m%d") + ".json")
    try:
        scores_at = json.load(open(sp)).get("updated_at_bj")
    except Exception:
        pass
    hb = {"v": 1, "writer": writer, "run_at_bj": now.strftime("%Y-%m-%d %H:%M:%S"),
          "latest_tick": today_info.get("latest_key"), "latest_ts_bj": today_info.get("latest_ts_bj"),
          "n_frames": today_info.get("n_frames"), "scores_updated_at_bj": scores_at}
    with open(os.path.join(OUT, "heartbeat.json"), "w") as f:
        json.dump(hb, f, ensure_ascii=False, indent=1)

def sync_with_remote():
    """Bring local clone to origin/main, keeping newer mirror data when both sides changed it."""
    git("fetch", "-q", "origin")
    head = git("rev-parse", "HEAD").stdout.strip()
    remote = git("rev-parse", "origin/main").stdout.strip()
    if head == remote:
        return True
    # stash nothing: data files are regenerated; reset hard would lose local page edits, so refuse if non-data changes exist
    dirty = [l for l in git("status", "--porcelain").stdout.splitlines() if not (l[3:].startswith("data/radar") or l[3:].startswith("data/scores"))]
    if dirty:
        log("abort: unrelated local changes in clone: " + "; ".join(dirty)[:300])
        return False
    # save local data files, move to remote, then merge by freshness
    saved = {}
    for base in (OUT, SCORE_OUT):
        if os.path.isdir(base):
            for fn in os.listdir(base):
                fp = os.path.join(base, fn)
                if os.path.isfile(fp):
                    saved[fp] = open(fp, "rb").read()
    git("reset", "-q", "--hard", "origin/main")
    for fp, data in saved.items():
        if not fp.endswith(".json") or fp.endswith("heartbeat.json"):
            if not os.path.exists(fp):
                open(fp, "wb").write(data)
            continue
        if not os.path.exists(fp):
            open(fp, "wb").write(data)
            continue
        try:
            loc = json.loads(data.decode("utf-8"))
            rem = json.load(open(fp))
        except Exception:
            continue
        lk = loc.get("latest_key") or loc.get("updated_at_bj") or ""
        rk = rem.get("latest_key") or rem.get("updated_at_bj") or ""
        if fp.endswith("index.json"):
            ld = max([v.get("latest_key") or "" for v in (loc.get("days") or {}).values()] or [""])
            rd = max([v.get("latest_key") or "" for v in (rem.get("days") or {}).values()] or [""])
            if ld > rd:
                open(fp, "wb").write(data)
            continue
        if lk > rk:
            open(fp, "wb").write(data)
    return True



def rebase_onto_remote():
    """Fetch and rebase the committed mirror data onto origin/main, resolving data conflicts by freshness."""
    git("fetch", "-q", "origin")
    if git("rev-parse", "HEAD").stdout.strip() == git("rev-parse", "origin/main").stdout.strip():
        return
    r = git("rebase", "-q", "origin/main", check=False)
    def active():
        for n in ("rebase-merge", "rebase-apply"):
            d = git("rev-parse", "--git-path", n).stdout.strip()
            if not os.path.isabs(d):
                d = os.path.join(REPO, d)
            if os.path.isdir(d):
                return True
        return False
    def fresh(f, raw):
        try:
            d = json.loads(raw.decode("utf-8"))
        except Exception:
            return ""
        if f.endswith("heartbeat.json"):
            return d.get("run_at_bj") or ""
        if f.endswith("index.json"):
            return max([v.get("latest_key") or "" for v in (d.get("days") or {}).values()] or [""])
        return d.get("latest_key") or d.get("updated_at_bj") or ""
    env = dict(os.environ, GIT_EDITOR="true")
    for _ in range(20):
        if not active():
            if r.returncode != 0 and git("merge-base", "--is-ancestor", "origin/main", "HEAD", check=False).returncode != 0:
                raise RuntimeError("rebase failed: " + (r.stderr or r.stdout).strip()[:300])
            return
        files = [f for f in git("diff", "--name-only", "--diff-filter=U").stdout.splitlines() if f]
        if not files:
            break
        for f in files:
            if not (f.startswith("data/radar/") or f.startswith("data/scores/")):
                git("rebase", "--abort", check=False)
                raise RuntimeError("non-data conflict during rebase: " + f)
            up = subprocess.run(["git", "-C", REPO, "show", ":2:" + f], capture_output=True)
            mine = subprocess.run(["git", "-C", REPO, "show", ":3:" + f], capture_output=True)
            a = up.stdout if up.returncode == 0 else None
            b = mine.stdout if mine.returncode == 0 else None
            if a is None:
                chosen = b
            elif b is None:
                chosen = a
            else:
                chosen = b if fresh(f, b) > fresh(f, a) else a
            dest = os.path.join(REPO, f)
            if chosen is None:
                git("rm", "-q", "-f", "--ignore-unmatch", "--", f, check=False)
            else:
                with open(dest, "wb") as out:
                    out.write(chosen)
                git("add", "--", f)
        if git("diff", "--cached", "--quiet", check=False).returncode == 0:
            r = subprocess.run(["git", "-C", REPO, "rebase", "--skip"], capture_output=True, text=True, env=env)
        else:
            r = subprocess.run(["git", "-C", REPO, "rebase", "--continue"], capture_output=True, text=True, env=env)
    if active():
        git("rebase", "--abort", check=False)
        raise RuntimeError("could not rebase onto origin/main")

def run(force=False):
    now = dt.datetime.now(BJ)
    if not force and not (11 <= now.hour <= 23):
        log("skip: outside 11:00-24:00 Beijing")
        return
    os.makedirs(OUT, exist_ok=True); os.makedirs(CACHE, exist_ok=True)
    # Discard only unpublished mirror data generated by a previous run of the dedicated clone.
    git("fetch", "-q", "origin")
    git("reset", "-q")
    for base in ("data/radar", "data/scores"):
        if git("ls-files", "--", base).stdout.strip():
            git("checkout", "HEAD", "--", base)
        if os.path.isdir(os.path.join(REPO, base)):
            git("clean", "-fq", "--", base)
    rebase_onto_remote()
    st = {}
    if os.path.exists(STATE):
        try: st = json.load(open(STATE))
        except Exception: st = {}
    days = [now.strftime("%Y%m%d"), (now - dt.timedelta(days=1)).strftime("%Y%m%d")]
    index = {"v": 1, "format": "pk2-radar-mirror-index", "days": {}}
    changed = False
    for i, day in enumerate(days):
        path = os.path.join(OUT, day + ".json")
        if i == 1 and os.path.exists(path):
            # yesterday is final once mirrored after its last tick; refresh only if missing frames
            try:
                old = json.load(open(path))
                if old.get("n_frames") and not old.get("failed_keys"):
                    index["days"][day] = {"file": f"data/radar/{day}.json", "latest_key": old.get("latest_key"),
                                          "latest_ts_bj": old.get("latest_ts_bj"), "n_frames": old.get("n_frames")}
                    continue
            except Exception:
                pass
        d = build_day(day)
        if not d["n_frames"] and i == 1:
            continue
        s = json.dumps(d, ensure_ascii=False, separators=(",", ":"))
        old = open(path).read() if os.path.exists(path) else None
        if s != old:
            with open(path + ".tmp", "w") as f:
                f.write(s)
            os.replace(path + ".tmp", path)
            changed = True
        index["days"][day] = {"file": f"data/radar/{day}.json", "latest_key": d["latest_key"],
                              "latest_ts_bj": d["latest_ts_bj"], "n_frames": d["n_frames"]}
    # keep only recent day files
    cutoff = (now - dt.timedelta(days=KEEP_DAYS)).strftime("%Y%m%d")
    for fn in os.listdir(OUT):
        m = re.fullmatch(r"(\d{8})\.json", fn)
        if m and m.group(1) < cutoff:
            os.remove(os.path.join(OUT, fn)); changed = True
    idx_path = os.path.join(OUT, "index.json")
    old_idx = json.load(open(idx_path)) if os.path.exists(idx_path) else {}
    if old_idx.get("days") != index["days"]:
        index["updated_at_bj"] = now.strftime("%Y-%m-%d %H:%M:%S")
        with open(idx_path, "w") as f:
            json.dump(index, f, ensure_ascii=False, indent=1)
        changed = True
    try:
        sc_changed, sc_summary = update_scores(days, now)
        changed = changed or sc_changed
    except Exception as e:
        sc_summary = "scores failed: " + str(e)[:200]
    today = index["days"].get(days[0], {})
    hb_age = heartbeat_age_seconds(now)
    hb_due = hb_age is None or hb_age >= HEARTBEAT_MAX_AGE
    if not changed and not hb_due:
        log(f"no change (today {days[0]} latest {today.get('latest_key')}; scores: {sc_summary}; heartbeat age {int(hb_age)}s)")
        return
    # shared push gap: time of the last commit on origin/main that touched data/
    git("fetch", "-q", "origin")
    last_ct = git("log", "-1", "--format=%ct", "origin/main", "--", "data", check=False).stdout.strip()
    gap = time.time() - int(last_ct) if last_ct.isdigit() else 1e9
    required_gap = MIN_PUSH_GAP
    if not force and gap < required_gap:
        log(f"{'changed' if changed else 'heartbeat due'} but last data push {int(gap)}s ago (<{required_gap}s); waiting")
        return
    write_heartbeat(dt.datetime.now(BJ), today, WRITER)
    git("add", "-A", "data/radar")
    if os.path.isdir(SCORE_OUT):
        git("add", "-A", "data/scores")
    if git("diff", "--cached", "--quiet", check=False).returncode != 0:
        git("commit", "-q", "-m", f"PK2 radar mirror ({WRITER}): {days[0]} latest {today.get('latest_key')} ({today.get('n_frames')} frames)")
    pushed = False
    for attempt in range(4):
        rebase_onto_remote()
        if git("rev-parse", "HEAD").stdout.strip() == git("rev-parse", "origin/main").stdout.strip():
            log("nothing to push")
            return
        r = git("push", "-q", "origin", "HEAD:main", check=False)
        if r.returncode == 0:
            pushed = True
            break
        log("push rejected, fetching and rebasing again: " + (r.stderr or "").strip()[:200])
        time.sleep(2)
    h = git("rev-parse", "--short", "HEAD").stdout.strip()
    if pushed:
        st["last_push"] = time.time(); st["last_commit"] = h
        json.dump(st, open(STATE, "w"))
        log(f"pushed {h} by {WRITER}: today {days[0]} latest {today.get('latest_key')} frames {today.get('n_frames')}; scores: {sc_summary}")
    else:
        raise RuntimeError("push failed after retries")

if __name__ == "__main__":
    try:
        run(force="--force" in sys.argv)
    except Exception as e:
        log("error: " + str(e)[:500])
        sys.exit(1)
