#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""算优优价格守卫（高峰作业期触发机制的可执行件）
用法：
  yyx_price_guard.py                 # 轻检（overview + 增量 logs），免费接口，不出模型费
  yyx_price_guard.py --full          # 深检（加 ruleOptions 价目侧逐笔对账）
  yyx_price_guard.py --report        # 额外输出一行可直接粘进台账的 markdown
  yyx_price_guard.py --reset         # 重置守护状态（新一轮作业开工时用）
  yyx_price_guard.py --acct az|sy|both  默认 both

判定（阈值来自 tools/yyx_peak_backtest.py 对 423 个爆发串的回测，档位 C0.3_N20_W0.15）：
  OK    无命中
  WARN  命中任一：本窗口新增成本 ≥ ¥0.30 / 新增调用 ≥ 20 次 / 10 分钟窗口成本 ≥ ¥0.15 / 单次 ≥ ¥0.05
  PAUSE 命中硬线：本窗口新增成本 ≥ ¥1.00（须先核价并写台账） 或 当日成本 ≥ 余额 20%
出口码：0=OK 1=WARN 2=PAUSE（批量脚本可直接 `yyx_price_guard.py || exit 99` 作硬闸）
"""
import os, sys, json, time, urllib.request, urllib.error
from datetime import datetime, timedelta, timezone

BASE = "https://www.suanyouyou.com"
H = {"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"}
STATE = "/sandbox/workspace/_work/ax/price_guard_state.json"
UTC8 = timezone(timedelta(hours=8))

# 阈值（回测档 C0.3_N20_W0.15，另有硬线）
TH = dict(cost=0.30, n=20, win=600, win_cost=0.15, single=0.05, hard_cost=1.00, bal_pct=0.20)
ACCTS = [("az4872", "SUANYOUYOU_ACCOUNT", "SUANYOUYOU_PASSWORD"),
         ("syy192", "SUANYOUYOU_SYY192_ACCOUNT", "SUANYOUYOU_SYY192_PASSWORD")]


def post(p, b):
    r = urllib.request.Request(BASE + p, data=json.dumps(b).encode(), headers=H, method="POST")
    with urllib.request.urlopen(r, timeout=40) as x:
        return json.loads(x.read().decode())


def get(p, t):
    h = dict(H); h["Authorization"] = "Bearer " + t
    r = urllib.request.Request(BASE + p, headers=h)
    with urllib.request.urlopen(r, timeout=90) as x:
        return json.loads(x.read().decode())


def login(acc, pwd):
    d = post("/api/model-hub-user/sysUser/loginByPassword",
             {"account": acc, "password": pwd, "captchaId": "", "captchaCode": "x"})
    dd = d.get("data") or d.get("Data") or {}
    return dd.get("accessToken") or dd.get("token")


def unwrap(d):
    return d.get("data") or d.get("Data") or d


def load_state():
    try:
        return json.load(open(STATE))
    except Exception:
        return {}


def save_state(s):
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    json.dump(s, open(STATE, "w"), ensure_ascii=False, indent=1)


def scan(acct, tok, since_ts):
    """返回：overview、since 之后的记录、窗口峰值"""
    ov = unwrap(get("/api/model-hub-user/usage/overview", tok))
    today = datetime.now(UTC8).strftime("%Y-%m-%d")
    start = (datetime.now(UTC8) - timedelta(days=2)).strftime("%Y-%m-%d")
    recs, page = [], 1
    while page <= 20:
        d = unwrap(get(f"/api/model-hub-user/usage/logs?page={page}&pageSize=100&startDate={start}&endDate={today}", tok))
        rs = d.get("records") or []
        if not rs:
            break
        recs += rs
        if len(recs) >= (d.get("total") or 0):
            break
        page += 1
        time.sleep(0.2)
    rows = []
    for r in recs:
        if not r.get("success"):
            continue
        try:
            t = datetime.strptime(r["createdAt"], "%Y-%m-%d %H:%M:%S").timestamp()
        except Exception:
            continue
        rows.append({"t": t, "ts": r["createdAt"], "c": float(r.get("cost") or 0),
                     "m": r.get("modelName", ""), "tok": int(r.get("totalTokens") or 0)})
    rows.sort(key=lambda x: x["t"])
    new = [r for r in rows if r["t"] > since_ts] if since_ts else \
          [r for r in rows if r["ts"][:10] == today]
    win_max = 0.0
    for i in range(len(new)):
        s = 0.0
        for j in range(i, -1, -1):
            if new[i]["t"] - new[j]["t"] > TH["win"]:
                break
            s += new[j]["c"]
        win_max = max(win_max, s)
    single = max((r["c"] for r in new), default=0.0)
    single_m = max(new, key=lambda r: r["c"])["m"] if new else ""
    return ov, new, dict(win_max=round(win_max, 6), single=round(single, 6), single_m=single_m)


def price_check(acct, st):
    """价目侧指纹：154 条规则的 (模型,槽位,输入/输出/缓存/写入价,ver,updateTime) 做 md5，
    与上次指纹比对 → 报「新增/删除/改价」逐条。这是「报价侧有没有动」的权威判据。
    返回 (条数, 模型数, 变化描述列表)。"""
    d = unwrap(get("/api/model-hub-user/pricingGroup/ruleOptions?pricingGroupId=1", st.get("_tok")))
    rules = d if isinstance(d, list) else (d.get("ruleOptions") or [])
    mp = {}
    for r in rules:
        sp = r.get("salePrice") or {}
        rule = r.get("matchRule") or {}
        k = f"{r.get('modelName')}|{rule.get('ruleCode')}|{rule.get('minUsage')}|{rule.get('maxUsage')}"
        mp[k] = dict(i=sp.get("inputFee"), o=sp.get("outputFee"), c=sp.get("cacheFee"),
                     w=sp.get("cacheCreationFee"), ver=sp.get("ver"), ut=sp.get("updateTime"),
                     mr=r.get("modeCode"), mul=r.get("multiplier"))
    models = {k.split("|")[0] for k in mp}
    chat = [r for r in rules if r.get("modeCode") == "CHAT_TOKEN"]
    chat_models = {r.get("modelName") for r in chat}
    import hashlib
    fp = hashlib.md5(json.dumps(mp, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    old = st.get("_fp")
    chg = []
    if old:
        if fp == old.get("fp"):
            chg.append("指纹一致：报价侧无变动")
        else:
            om = old.get("map") or {}
            for k in sorted(set(om) | set(mp)):
                if k not in om:
                    n = mp[k]; chg.append(f"新增 {k.split('|')[0]} {k.split('|')[1]} 输入{n['i']}/输出{n['o']}/缓存{n['c']}")
                elif k not in mp:
                    chg.append(f"下架 {k}")
                elif [om[k].get(x) for x in "iocw"] != [mp[k].get(x) for x in "iocw"]:
                    o, n = om[k], mp[k]
                    chg.append(f"改价 {k.split('|')[0]} {k.split('|')[1]}：输入 {o['i']}→{n['i']} 输出 {o['o']}→{n['o']} "
                               f"缓存 {o['c']}→{n['c']} 写入 {o['w']}→{n['w']}")
    st["_fp"] = {"fp": fp, "map": mp, "at": datetime.now(UTC8).strftime("%Y-%m-%d %H:%M:%S")}
    return (len(rules), len(models), len(chat), len(chat_models)), chg


def main():
    args = sys.argv[1:]
    full = "--full" in args
    report = "--report" in args
    if "--reset" in args:
        save_state({}); print("STATE RESET"); return 0
    pick = "both"
    for i, a in enumerate(args):
        if a == "--acct" and i + 1 < len(args):
            pick = args[i + 1]
    st = load_state()
    verdict = 0
    lines, rlines = [], []
    for acct, ae, pe in ACCTS:
        if pick != "both" and pick != acct[:2]:
            continue
        acc, pwd = os.environ.get(ae), os.environ.get(pe)
        if not acc or not pwd:
            lines.append(f"[{acct}] 跳过：环境变量 {ae}/{pe} 缺失"); continue
        try:
            tok = login(acc, pwd)
        except Exception as e:
            lines.append(f"[{acct}] 登录失败：{str(e)[:80]}"); continue
        if not tok:
            lines.append(f"[{acct}] 登录失败：无 accessToken"); continue
        s = st.get(acct, {})
        since = s.get("last_check_ts", 0)
        ov, new, ex = scan(acct, tok, since)
        cost = round(sum(r["c"] for r in new), 6)
        n = len(new)
        bal = float(ov.get("balance") or 0)
        today_cost = float(ov.get("todayCost") or 0)
        hits = []
        if cost >= TH["cost"]: hits.append(f"新增成本 ¥{cost} ≥ ¥{TH['cost']}")
        if n >= TH["n"]: hits.append(f"新增调用 {n} 次 ≥ {TH['n']}")
        if ex["win_max"] >= TH["win_cost"]: hits.append(f"10分钟窗口 ¥{ex['win_max']} ≥ ¥{TH['win_cost']}")
        if ex["single"] >= TH["single"]: hits.append(f"单次 ¥{ex['single']}（{ex['single_m']}）≥ ¥{TH['single']}")
        hard = []
        if cost >= TH["hard_cost"]: hard.append(f"新增成本 ¥{cost} ≥ ¥{TH['hard_cost']}（硬线）")
        if bal > 0 and today_cost >= bal * TH["bal_pct"]:
            hard.append(f"当日 ¥{today_cost} ≥ 余额的 {int(TH['bal_pct']*100)}%（¥{round(bal*TH['bal_pct'],2)}）")
        v = 2 if hard else (1 if hits else 0)
        verdict = max(verdict, v)
        tag = {0: "OK", 1: "WARN", 2: "PAUSE"}[v]
        lines.append(f"[{acct}] {tag} | 自上次核价：{n} 次 / ¥{cost} | 10min峰 ¥{ex['win_max']} | 单次最大 ¥{ex['single']}({ex['single_m']}) "
                     f"| 余额 ¥{round(bal,2)} 今日 ¥{round(today_cost,4)}（{ov.get('todayRequests')} 次）")
        if hits: lines.append("    命中：" + "；".join(hits))
        if hard: lines.append("    硬线：" + "；".join(hard))
        prev = s.get("checks", 0) + 1
        keep_fp = s.get("_fp")
        st[acct] = {"last_check_ts": new[-1]["t"] if new else since,
                    "last_check_cost": cost, "last_check_n": n,
                    "checks": prev, "last_verdict": tag,
                    "last_run": datetime.now(UTC8).strftime("%Y-%m-%d %H:%M:%S"),
                    "base_cost_total": s.get("base_cost_total", 0) + cost}
        if keep_fp: st[acct]["_fp"] = keep_fp
        rlines.append(f"| {datetime.now(UTC8).strftime('%Y-%m-%d %H:%M')} | {acct} | {tag} | {n} | ¥{cost:g} | ¥{ex['win_max']:g} | ¥{round(bal,2)} | {'；'.join(hits+hard) or '—'} |")
        if full:
            try:
                s2 = st.get(acct, {}); s2["_tok"] = tok
                bb, chg = price_check(acct, s2)
                s2.pop("_tok", None); st[acct] = s2
                lines.append(f"    价目侧：规则 {bb[0]} 条 / 模型名 {bb[1]} 个 / CHAT_TOKEN {bb[2]} 条·{bb[3]} 模型"
                             + ("" if bb == (154, 121, 124, 108) else "  ⚠ 与基线 154/121/124/108 不符"))
                if chg and not chg[0].startswith("指纹一致"):
                    verdict = max(verdict, 1)
                    lines.append(f"      ⚠ 报价侧检出 {len(chg)} 处变动 → 判定升级为 WARN，须按新价重算编队成本")
                for c in chg[:15]:
                    lines.append("      · " + c)
                if len(chg) > 15:
                    lines.append(f"      · …另 {len(chg)-15} 条变化（跑 yyx_price_vs_bill.py 出全量）")
            except Exception as e:
                lines.append(f"    价目侧读取失败：{str(e)[:90]}")
    save_state(st)
    print("\n".join(lines))
    if report:
        print("\n| 时间 | 账号 | 判定 | 新增次数 | 新增成本 | 10min峰 | 余额 | 命中 |")
        print("| --- | --- | --- | --- | --- | --- | --- | --- |")
        print("\n".join(rlines))
    print(f"\nVERDICT={ {0:'OK',1:'WARN',2:'PAUSE'}[verdict] }  (下一动作：" +
          ("照常作业" if verdict == 0 else ("先核价：拉价目逐笔对账，出换人/保持/熔断决议" if verdict == 1 else "阻断：未完成核价与台账记录前不得继续批量调用")) + ")")
    return verdict


if __name__ == "__main__":
    sys.exit(main())
