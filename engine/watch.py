"""Hourly catalyst watch (.github/workflows/watch.yml).

Between the three daily scans, once an hour:
  1. refresh one major exchange's list of listed coins (cycles through all seven), and spot new
     listings of coins on the watchlist
  2. read futures data (funding, open interest) and keep a short history for the squeeze screen
  3. check the watchlist's DEX pools for a breakout
When something fires it opens a GitHub issue titled "Alert: ..." (GitHub emails the repo owner)
and starts a full scan so the site and the bot act on it. The watchlist comes from the last
scan (data/alt/watch.json). Settings: data/altcoins.json "watch" and "catalysts".
"""
import json
import os
import urllib.request
from datetime import datetime, timezone

from . import catalysts as cat
from .altcoins import CACHE_DIR, DERIV_HIST, LISTINGS, WATCH, _load, _save, config
from .http import get_json

STATE = CACHE_DIR / "watch_state.json"


def _now():
    return datetime.now(timezone.utc)


def _hours_since(ts):
    try:
        return (_now() - datetime.fromisoformat(ts)).total_seconds() / 3600
    except (TypeError, ValueError):
        return 1e9


def github(method, path, body=None):
    """Call the GitHub API with the workflow's token. Returns None when there is no token (local runs)."""
    token, repo = os.environ.get("GITHUB_TOKEN"), os.environ.get("GITHUB_REPOSITORY")
    if not token or not repo:
        return None
    req = urllib.request.Request(f"https://api.github.com/repos/{repo}/{path}", method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                                          "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        raw = r.read()
        return json.loads(raw) if raw else {}


def pool_readings(coins, errors):
    """{pair address: {liq, vol, url}} for the watchlist's deepest pools (DEX Screener, 30 pairs per call)."""
    by_chain = {}
    for c in coins:
        p = c.get("pool") or {}
        if p.get("chain") and p.get("pair"):
            by_chain.setdefault(p["chain"], []).append(p["pair"])
    out = {}
    for chain, pairs in by_chain.items():
        for i in range(0, len(pairs), 30):
            try:
                got = get_json(f"https://api.dexscreener.com/latest/dex/pairs/{chain}/{','.join(pairs[i:i + 30])}", retries=2)
            except Exception as e:
                errors.append(f"DEX Screener {chain}: {str(e)[:40]}")
                continue
            for p in (got or {}).get("pairs") or []:
                out[(p.get("pairAddress") or "").lower()] = {"liq": (p.get("liquidity") or {}).get("usd") or 0,
                                                             "vol": (p.get("volume") or {}).get("h24") or 0, "url": p.get("url")}
    return out


def run():
    cfg = config()
    cc, wc = cfg["catalysts"], cfg["watch"]
    errors, alerts = [], []
    state = _load(STATE, {"alerted": {}, "pairs": {}, "last_scan": None, "runs": []})
    watch = _load(WATCH, {}).get("coins") or []
    by_id = {c["id"]: c for c in watch}

    # 1. Exchange listings: one exchange per run; new listings of watched coins are the catalyst.
    listings = _load(LISTINGS, {})
    done = cat.refresh_listings(listings, cc, errors, max_exchanges=1)
    _save(LISTINGS, listings)
    for ex in done:
        label = cat.MAJOR_EXCHANGES[ex]
        for cid in (listings[ex].get("new") or []):
            if cid in by_id:
                c = by_id[cid]
                alerts.append(("listed", cid, f"{c['symbol']} listed on {label}",
                               f"{c['name']} ({c['symbol']}) now trades on {label}. It was on the watchlist for: {', '.join(c['kinds'])}."))

    # 2. Futures: funding history for watched coins and for anything with shorts paying.
    deriv = cat.derivatives(errors, cc["futures_exchanges_watch"])
    dhist = _load(DERIV_HIST, {})
    syms = {c["symbol"] for c in watch} | {s for s, d in deriv.items() if d.get("funding") is not None and d["funding"] <= cc["squeeze_funding_max"]}
    dhist = cat.deriv_history_add(dhist, deriv, syms)
    _save(DERIV_HIST, dhist)
    for c in watch:
        d = deriv.get(c["symbol"])
        if not d or "squeeze" in c["kinds"]:
            continue  # already a squeeze setup at the last scan: no news
        v = {k: c.get(k) for k in ("mcap", "volume", "float_pct", "fdv_ratio", "rs7")} | {"breakout": False}
        ok, why, _ = cat.squeeze(v, d, dhist.get(c["symbol"]), cc)
        if ok:
            alerts.append(("squeeze", c["id"], f"{c['symbol']} short-squeeze setup", f"{c['name']} ({c['symbol']}): " + "; ".join(why) + "."))

    # 3. Pool breakouts on the watchlist, from this watch's own hourly readings.
    reads = pool_readings(watch, errors)
    t = _now().isoformat()
    for c in watch:
        pair = ((c.get("pool") or {}).get("pair") or "").lower()
        r = reads.get(pair)
        if not r:
            continue
        hist = (state["pairs"].get(pair) or []) + [{"t": t, "liq": round(r["liq"]), "vol": round(r["vol"])}]
        state["pairs"][pair] = hist[-80:]
        ok, lu, vu = cat.breakout(hist, cc)
        if ok and "breakout" not in c["kinds"]:
            alerts.append(("breakout", c["id"], f"{c['symbol']} DEX pool breaking out",
                           f"{c['name']} ({c['symbol']}): pool liquidity {lu:+.0f}% and volume {vu:+.0f}% against its recent average. {r.get('url') or ''}"))
    state["pairs"] = {k: v for k, v in state["pairs"].items() if v and _hours_since(v[-1]["t"]) < 96}

    # Alerts: once per coin and kind per cooldown window.
    fresh = [a for a in alerts if _hours_since(state["alerted"].get(f"{a[0]}:{a[1]}")) >= wc["alert_cooldown_hours"]]
    for a in fresh:
        state["alerted"][f"{a[0]}:{a[1]}"] = t
    state["alerted"] = {k: v for k, v in state["alerted"].items() if _hours_since(v) < 24 * 7}
    if fresh and wc.get("issue_alerts"):
        title = "Alert: " + "; ".join(a[2] for a in fresh[:3]) + (f" (+{len(fresh) - 3} more)" if len(fresh) > 3 else "")
        body = "\n".join(f"- **{a[2]}.** {a[3]}" for a in fresh) + \
            "\n\nFrom the hourly catalyst watch. A full scan has been started so the Pre-listing tab and the bot pick this up. " \
            "Setups, not certainties: most never pop, and the ones that do can reverse fast.\n\nClose this issue when you've looked."
        try:
            github("POST", "issues", {"title": title[:240], "body": body})
        except Exception as e:
            errors.append(f"alert issue: {str(e)[:60]}")
    if fresh and wc.get("trigger_scan") and _hours_since(state.get("last_scan")) >= wc["min_hours_between_scans"]:
        try:
            github("POST", "actions/workflows/refresh.yml/dispatches", {"ref": "main"})
            state["last_scan"] = t
        except Exception as e:
            errors.append(f"start scan: {str(e)[:60]}")
    state["runs"] = (state.get("runs") or [])[-47:] + [{"t": t, "listings": done, "alerts": [a[2] for a in fresh], "errors": errors[:5]}]
    _save(STATE, state)
    print(f"watch: listings {done or '-'}, {len(deriv)} futures symbols, {len(reads)} pools, {len(fresh)} new alerts"
          + (f"; errors: {errors}" if errors else ""))
    for a in fresh:
        print("  ALERT", a[2])


if __name__ == "__main__":
    run()
