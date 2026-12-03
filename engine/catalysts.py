"""Catalyst screens for the ALTCOINS scan and the hourly watch (engine/watch.py).

Built after EVAA (+447%, a futures short squeeze on a low-float token) and RITUAL (+910%,
an Upbit listing for a token already on Coinbase) slipped past the scan in Dec 2026:

  squeeze   crowded shorts on a thin float: negative funding, open interest large next to
            the market cap, futures volume swamping spot, price holding up anyway
  gap       listed on one or two major exchanges but missing others (Upbit, Bithumb,
            Binance spot): the next listing is the catalyst
  breakout  a DEX pool suddenly deepening and trading much more than its recent average

Data: CoinGecko /derivatives (one call), CoinGecko exchange tickers (which coins each major
lists, refreshed one exchange at a time by the hourly watch), and the scan's pool history.
Rules live in data/altcoins.json under "catalysts".
"""
import time
from datetime import datetime, timezone

from .fetch_crypto import CG, CG_HEADERS
from .http import get_json

# CoinGecko exchange id -> label. Upbit and Bithumb listings move prices hardest (Korean retail).
MAJOR_EXCHANGES = {"binance": "Binance", "gdax": "Coinbase", "upbit": "Upbit", "bithumb": "Bithumb",
                   "okex": "OKX", "bybit_spot": "Bybit", "kraken": "Kraken"}
GAP_TARGETS = ("Upbit", "Bithumb", "Binance")


def _now():
    return datetime.now(timezone.utc)


def _hours_since(ts):
    try:
        return (_now() - datetime.fromisoformat(ts)).total_seconds() / 3600
    except (TypeError, ValueError):
        return 1e9


# ------------------------------------------------------------------ futures

def derivatives(errors, exchanges=("binance_futures", "bybit")):
    """{SYMBOL: {oi, fvol, funding, venues, binance}} for perpetual futures on the given futures exchanges
    (CoinGecko /derivatives/exchanges/{id}: every contract, one call each; the plain /derivatives feed
    stops at the 100 busiest contracts, which leaves out exactly the small coins this screen is for).
    funding is the open-interest-weighted rate per funding period, in percent (0.01 = 0.01%)."""
    out = {}
    for ex in exchanges:
        try:
            got = get_json(f"{CG}/derivatives/exchanges/{ex}", params={"include_tickers": "unexpired"}, headers=CG_HEADERS, retries=2)
        except Exception as e:
            errors.append(f"futures {ex}: {str(e)[:50]}")
            continue
        name = (got or {}).get("name") or ex
        tk = (got or {}).get("tickers") or []
        n = 0
        for r in tk:
            if (r.get("contract_type") or "").lower() != "perpetual":
                continue
            sym = (r.get("base") or r.get("index_id") or "").upper()
            if not sym:
                continue
            oi = float(r.get("open_interest_usd") or r.get("open_interest") or 0)
            vol = (r.get("converted_volume") or {}).get("usd") if isinstance(r.get("converted_volume"), dict) else None
            vol = float(vol if vol is not None else (r.get("h24_volume") or r.get("volume_24h") or 0))
            a = out.setdefault(sym, {"oi": 0.0, "fvol": 0.0, "fw": 0.0, "venues": [], "binance": False})
            a["oi"] += oi
            a["fvol"] += vol
            if r.get("funding_rate") is not None and oi:
                a["fw"] += float(r["funding_rate"]) * oi
            if name not in a["venues"]:
                a["venues"].append(name)
            if ex.startswith("binance"):
                a["binance"] = True
            n += 1
        print(f"  futures {ex}: {n} perpetual contracts")
    for a in out.values():
        a["funding"] = a.pop("fw") / a["oi"] if a["oi"] else None
    return out


def deriv_history_add(hist, now_deriv, symbols, keep=24):
    """Append this reading for the given symbols; keep the last `keep` readings each."""
    t = _now().isoformat()
    for s in symbols:
        d = now_deriv.get(s)
        if d and d.get("funding") is not None:
            hist[s] = (hist.get(s, []) + [{"t": t, "funding": round(d["funding"], 5), "oi": round(d["oi"])}])[-keep:]
    return {k: v for k, v in hist.items() if v and _hours_since(v[-1]["t"]) < 72}


# ------------------------------------------------------------------ exchange listings

def refresh_listings(listings, cfg, errors, max_exchanges=1):
    """Refresh the stalest major exchange's list of listed coin ids (CoinGecko tickers, paged).
    One exchange per call keeps it inside the free rate limit; the hourly watch cycles through all."""
    stale = sorted(MAJOR_EXCHANGES, key=lambda x: (listings.get(x) or {}).get("updated") or "")
    done = []
    for ex in stale[:max_exchanges]:
        if _hours_since((listings.get(ex) or {}).get("updated")) < cfg["listings_refresh_hours"]:
            continue
        ids = set()
        ok, complete = False, False
        for page in range(1, cfg["listings_max_pages"] + 1):
            got = None
            for attempt in range(2):
                try:
                    got = get_json(f"{CG}/exchanges/{ex}/tickers", params={"page": page, "depth": "false", "order": "volume_desc"},
                                   headers=CG_HEADERS, retries=2)
                    break
                except Exception as e:
                    if attempt:
                        errors.append(f"listings {ex} page {page}: {str(e)[-60:]}")
                    else:
                        time.sleep(20)  # usually the rate limit: wait it out once
            if got is None:
                break
            tk = (got or {}).get("tickers") or []
            ok = True
            for x in tk:
                if x.get("coin_id") and not x.get("is_stale"):
                    ids.add(x["coin_id"])
            if len(tk) < 100:
                complete = True
                break
            time.sleep(cfg["sleep_seconds"])
        old = listings.get(ex) or {}
        if ok and ids and (complete or not old.get("ids")):
            # A partial list is kept only when there's nothing better, and never used to spot new listings:
            # coins missing from it would show up as "new" next time.
            prev = set(old.get("ids") or []) if not old.get("partial") else set()
            new = sorted(ids - prev) if prev and complete else []
            listings[ex] = {"updated": _now().isoformat() if complete else old.get("updated") or "", "ids": sorted(ids | (set() if complete else prev)),
                            "partial": not complete, "new": new, "new_at": _now().isoformat() if new else old.get("new_at")}
            done.append(ex)
    return done


def listed_on(listings, cid):
    """Labels of the majors listing a coin (spot), from the cached exchange lists."""
    return [MAJOR_EXCHANGES[ex] for ex in MAJOR_EXCHANGES if cid in set((listings.get(ex) or {}).get("ids") or [])]


def listings_known(listings):
    return [MAJOR_EXCHANGES[ex] for ex in MAJOR_EXCHANGES if (listings.get(ex) or {}).get("ids")]


# ------------------------------------------------------------------ screens

def breakout(hist, cfg):
    """Pool breakout from the pool history (oldest first): latest liquidity and volume against the
    average of readings 6-72 hours older. Returns (is_breakout, liq_up_pct, vol_up_pct)."""
    if not hist or len(hist) < 2:
        return False, None, None
    last = hist[-1]
    try:
        t_last = datetime.fromisoformat(last["t"])
    except (KeyError, ValueError):
        return False, None, None
    base = [h for h in hist[:-1] if 6 <= (t_last - datetime.fromisoformat(h["t"])).total_seconds() / 3600 <= 72]
    if not base:
        return False, None, None
    liq0 = sum(h["liq"] for h in base) / len(base)
    vol0 = sum(h["vol"] for h in base) / len(base)
    lu = (last["liq"] / liq0 - 1) * 100 if liq0 else None
    vu = (last["vol"] / vol0 - 1) * 100 if vol0 else None
    ok = lu is not None and vu is not None and lu >= cfg["breakout_liq_up_pct"] and vu >= cfg["breakout_vol_up_pct"] \
        and last["liq"] >= cfg["breakout_min_liq_usd"]
    return ok, lu, vu


def squeeze(v, d, dhist, cfg):
    """(ok, signals, missing) for a short-squeeze setup. d: this coin's futures aggregate; dhist: its
    recent funding readings. Needs crowded shorts (negative funding, held for a few readings) and
    open interest large next to the market cap, plus most of the supporting signs."""
    if not d or not d.get("oi"):
        return False, [], ["no perpetual futures"]
    sig, missing = [], []
    f = d.get("funding")
    recent = [h["funding"] for h in (dhist or [])[-cfg["squeeze_funding_readings"]:]]
    neg = [x for x in recent if x <= cfg["squeeze_funding_max"]]
    if f is not None and f <= cfg["squeeze_funding_max"] and len(neg) >= min(len(recent), cfg["squeeze_funding_readings"] - 1):
        sig.append(f"funding {f:+.3f}% (shorts paying" + (f", {len(neg)} readings running)" if len(recent) > 1 else ")"))
    else:
        missing.append("negative funding")
    oi_mc = d["oi"] / v["mcap"] if v.get("mcap") else None
    if oi_mc is not None and oi_mc >= cfg["squeeze_oi_mcap"]:
        sig.append(f"open interest {oi_mc:.1f}× market cap")
    else:
        missing.append("open interest vs market cap")
    extra = []
    fs = d["fvol"] / v["volume"] if v.get("volume") else None
    if fs is not None and fs >= cfg["squeeze_fut_spot"]:
        extra.append(f"futures volume {fs:.0f}× spot")
    low_float = (v.get("float_pct") is not None and v["float_pct"] <= cfg["squeeze_float_max_pct"]) or \
                (v.get("fdv_ratio") is not None and v["fdv_ratio"] >= 100 / cfg["squeeze_float_max_pct"])
    if low_float:
        extra.append(f"thin float ({v['float_pct']:.0f}% circulating)" if v.get("float_pct") is not None else f"thin float (FDV {v['fdv_ratio']:.1f}× market cap)")
    if (v.get("rs7") or 0) > 0:
        extra.append(f"beating BTC by {v['rs7']:.0f} pts this week")
    if v.get("breakout"):
        extra.append("DEX pool breaking out")
    if len(extra) < cfg["squeeze_min_extra"]:
        missing.append(f"supporting signs ({len(extra)} of {cfg['squeeze_min_extra']})")
    return not missing, sig + extra, missing


def gap(v, listings, d, cfg):
    """(ok, info) for an exchange-gap setup: on at least one major (or Binance futures) but missing
    one of Upbit, Bithumb or Binance spot, big and liquid enough for them to want it."""
    known = listings_known(listings)
    on = listed_on(listings, v["id"])
    fut_binance = bool(d and d.get("binance"))
    info = {"on": on, "missing": [x for x in GAP_TARGETS if x in known and x not in on], "binance_futures": fut_binance, "signals": []}
    if len(known) < cfg["gap_min_exchanges_known"]:
        return False, info
    if not (on or fut_binance) or not info["missing"]:
        return False, info
    if (v.get("mcap") or 0) < cfg["gap_min_mcap_usd"] or (v.get("volume") or 0) < cfg["gap_min_volume_usd"]:
        return False, info
    s = info["signals"]
    if fut_binance and "Binance" not in on:
        s.append("Binance futures but no Binance spot")
    if "Coinbase" in on and "Upbit" not in on and "Bithumb" not in on:
        s.append("on Coinbase, not yet in Korea")
    if on and len(on) <= 2:
        s.append(f"only on {', '.join(on)}")
    if v.get("from_ath") is not None and v["from_ath"] <= cfg["gap_from_ath_max"]:
        s.append(f"{v['from_ath']:.0f}% from its high (low base)")
    if v.get("trending") or v.get("news"):
        s.append("in the news / trending")
    if v.get("breakout"):
        s.append("DEX pool breaking out")
    return len(s) >= cfg["gap_min_signals"], info
