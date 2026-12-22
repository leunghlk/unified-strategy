#!/usr/bin/python3
# 🔁 真倉鏡像 executor（12-08 用戶拍板 C：paper 新開倉同步真倉）— 消費 real_mirror_queue.json。
#   paper_book.py 發 ticket；本檔 ET 開市時段（09:45 起，避開頭 15 分闊價）每 5 分鐘輪詢執行。
#   sizing：shadow（AI封/RED）＝半量 max(1,round(N/2))；非封期正式開＝1:1 全量（11-30 拍板②）。
#   紀律（12-02 規格）：T+0 兩腿同秒 mid limit → T+65s 未成交腿改價一次 marketable
#     （net 硬 bound ≥最低線）→ T+125s 未齊＝撤未成交＋平已成交回零。永不過夜半成品。
#   岩價閘：fresh worst ≥ max(10%×寬,$1.50)；冇價＝retry（12-01 教訓：攞唔到價≠冇市場），
#     3 輪 retry 後 skip＋TG。按金閘：單名 ≤5%×paper NAV；鏡像總按金 ≤$26,000（round3 cap）。
import json, os, subprocess, sys, time
from datetime import date, datetime

DIR = os.path.dirname(os.path.abspath(__file__))
Q = os.path.join(DIR, "real_mirror_queue.json")
BOOK = os.path.join(DIR, "paper_book.json")
LOCK = os.path.join(DIR, ".rm_lock")
CAP_TOTAL_MARGIN = 26000.0
NAME_CAP_PCT = 5.0
MAX_PER_RUN = 3
MAX_RETRY = 3
NET_FLOOR_MIN = 1.50


def _bridge_secret():
    _s = os.environ.get("FUTU_BRIDGE_SECRET")
    if _s:
        return _s
    try:
        with open(os.path.expanduser("~/.futu_bridge_secret")) as f:
            return f.read().strip()
    except Exception:
        return ""


def _trade_pwd():
    for line in open(os.path.expanduser("~/.hermes/.env")):
        if line.startswith("FUTU_TRADE_PWD="):
            return line.strip().split("=", 1)[1]


def chain_ba(sym, expiry):
    """bridge Futu 鏈 → {strike:(bid,ask)}（PUT）；全空＝冇價。"""
    try:
        import urllib.request as ur
        u = ("http://127.0.0.1:8765/options/chain?code=US.%s&expiry=%s&secret=%s"
             % (sym, expiry, _bridge_secret()))
        d = json.loads(ur.urlopen(u, timeout=20).read().decode("utf-8", "replace"))
        if not d.get("ok"):
            return {}
        ba = {}
        for e in (d.get("expiries") or []):
            if e.get("expiry") != expiry:
                continue
            for r in (e.get("rows") or []):
                if str(r.get("type", "")).upper() != "PUT":
                    continue
                k, b, a = r.get("strike"), r.get("bid"), r.get("ask")
                if k is not None and b is not None and a is not None and a > 0:
                    ba[float(k)] = (float(b), float(a))
        return ba
    except Exception:
        return {}


def _pick(ba, k):
    if float(k) in ba:
        return float(k)
    tol = max(float(k) * 0.05, 2.5)
    cands = [x for x in ba if abs(x - float(k)) <= tol]
    return min(cands, key=lambda x: abs(x - float(k))) if cands else None


def paper_nav():
    try:
        return float((json.load(open(BOOK)).get("summary") or {}).get("nav_paper") or 49145.0)
    except Exception:
        return 49145.0


def et_session():
    # ⭐12-22 23 小時交易時段（用戶令）：ET 04:00–01:00(+1)——ticket 即刻有價即刻執行，
    #   唔再等 09:45；overnight 流動性由岩價/quote 閘自管
    try:
        from zoneinfo import ZoneInfo
        et = datetime.now(ZoneInfo("America/New_York"))
    except Exception:
        return False
    t = et.hour + et.minute / 60.0
    return t >= 4.0 or t <= 1.0


def q_load():
    try:
        q = json.load(open(Q))
        return q if isinstance(q, list) else []
    except Exception:
        return []


def q_save(q):
    tmp = Q + ".tmp"
    with open(tmp, "w") as f:
        json.dump(q, f, indent=1, ensure_ascii=False)
    os.replace(tmp, Q)


def tg(msg):
    try:
        sys.path.insert(0, DIR)
        from tg_engine import tg as _tg
        _tg(msg)
    except Exception as e:
        print("tg skip: %s" % e.__class__.__name__)


# ── futu 執行層 ──────────────────────────────────────────────
_ACC = 281756478519203037


def _ft():
    import futu as _f
    return _f


def trade_ctx():
    f = _ft()
    c = f.OpenSecTradeContext(filter_trdmarket=f.TrdMarket.NONE, host="127.0.0.1", port=11111)
    try:
        c.unlock_trade(_trade_pwd())
    except Exception:
        pass
    return c


def opt_code(sym, expiry, k):
    ymd = datetime.strptime(expiry, "%Y-%m-%d").strftime("%y%m%d")
    return "US.%s%sP%d" % (sym.upper(), ymd, int(round(float(k) * 1000)))


def order_status(c, oid):
    f = _ft()
    ret, df = c.order_list_query(acc_id=_ACC, trd_env=f.TrdEnv.REAL)
    if ret == f.RET_OK and df is not None and len(df):
        rows = df[df["order_id"].astype(str) == str(oid)]
        if len(rows):
            r = rows.iloc[0]
            return str(r.get("order_status")), float(r.get("dealt_qty") or 0), float(r.get("dealt_avg_price") or 0)
    return "NOTFOUND", 0.0, 0.0


def place(c, f, side, code, px, qty):
    ret, data = c.place_order(price=float(px), qty=int(qty), code=code, trd_side=side,
                              trd_env=f.TrdEnv.REAL, acc_id=_ACC, order_type=f.OrderType.NORMAL)
    if ret != f.RET_OK:
        return None, str(data)[:120]
    return str(data.iloc[0]["order_id"]), None


def modify_px(c, f, oid, px, qty):
    # ⭐12-14 蟲修（CRWD 實錄）：qty=0 會「數量不合法」——改價必帶返原 qty
    try:
        ret, data = c.modify_order(f.ModifyOrderOp.NORMAL, oid, int(qty), float(px),
                                   trd_env=f.TrdEnv.REAL, acc_id=_ACC)
        return ret == f.RET_OK, str(data)[:100]
    except Exception as e:
        return False, str(e)[:100]


def leg_qty_flat(c, f, code):
    """⭐12-14 三重安全閘：落任何單前 fresh query 該腿真倉 qty（正=長、負=短）。
    return (abs_qty_alive, sign) — 0 即係已 flat。"""
    try:
        ret, df = c.position_list_query(acc_id=_ACC, trd_env=f.TrdEnv.REAL)
        if ret == f.RET_OK and df is not None and len(df):
            rows = df[df['code'].astype(str) == code]
            if len(rows):
                q = float(rows.iloc[0].get('qty') or 0)
                return abs(q), (1 if q > 0 else -1)
    except Exception:
        pass
    return 0.0, 0


def cancel_oid(c, f, oid):
    try:
        ret, data = c.modify_order(f.ModifyOrderOp.CANCEL, oid, 0, 0,
                                   trd_env=f.TrdEnv.REAL, acc_id=_ACC)
        return ret == f.RET_OK, str(data)[:100]
    except Exception as e:
        return False, str(e)[:100]


def live_bid_ask(code):
    f = _ft()
    qc = f.OpenQuoteContext(host="127.0.0.1", port=11111)
    try:
        ret, df = qc.get_market_snapshot([code])
        if ret == f.RET_OK and len(df):
            r = df.iloc[0]
            return float(r["bid_price"]), float(r["ask_price"])
    except Exception:
        pass
    finally:
        qc.close()
    return None, None


def exec_spread(sym, ks, kl, expiry, qty, kind):
    """kind='open'：賣短買長收 credit；kind='close'：買返短、賣長付 debit。
    65s→改價一次→125s 處置。⭐12-14 蟲修三則：
      ①落單前 fresh query 兩腿真倉態（唔信 caller 假設——CRWD 250P 隱藏成交實錄）
      ②close 方向 partial＝完成另一腿（marketable），永不回滾（回滾會留裸腿）
      ③cancel 後必 re-verify（CANCELLED/FILLED 都算結案，FILLED 照計成交）"""
    f = _ft()
    log = []
    cs0, cl0 = opt_code(sym, expiry, ks), opt_code(sym, expiry, kl)
    c0 = trade_ctx()
    try:
        qs, sgn_s = leg_qty_flat(c0, f, cs0)
        ql, sgn_l = leg_qty_flat(c0, f, cl0)
    finally:
        c0.close()
    if kind == 'close' and (qs == 0 and ql == 0):
        return None, None, ['安全閘：兩腿真倉已 flat，冇嘢好平']
    if kind == 'open' and (qs > 0 or ql > 0):
        return None, None, ['安全閘：同腿已有真倉（短 %s 長 %s）→ 唔疊倉' % (qs, ql)]
    ba = chain_ba(sym, expiry)
    ku, lu = _pick(ba, ks), _pick(ba, kl)
    if ku is None or lu is None:
        return None, None, ["冇價（鏈 stub）→ retry 下輪"]
    sb, sa = ba[ku]
    lb, la = ba[lu]
    cs, cl = opt_code(sym, expiry, ku), opt_code(sym, expiry, lu)
    if kind == "open":
        px_s, px_l = round((sb + sa) / 2.0, 2), round((lb + la) / 2.0, 2)
        floor = max((float(ku) - float(lu)) * 0.10, NET_FLOOR_MIN)   # net credit 下限
        side_s, side_l = f.TrdSide.SELL, f.TrdSide.BUY
    else:
        px_s, px_l = round((sb + sa) / 2.0, 2), round((lb + la) / 2.0, 2)
        floor = None                                                  # close 唔使 credit floor
        side_s, side_l = f.TrdSide.BUY, f.TrdSide.SELL
    c = trade_ctx()
    try:
        oid_s, err = place(c, f, side_s, cs, px_s, qty)
        if not oid_s:
            log.append("落短腿失敗：%s" % err)
            return None, None, log
        oid_l, err = place(c, f, side_l, cl, px_l, qty)
        if not oid_l:
            cancel_oid(c, f, oid_s)
            log.append("長腿落單失敗：%s → 撤短腿 %s" % (err, oid_s))
            return None, None, log
        log.append("T+0 掛：%s %s@%.2f / %s %s@%.2f" % (cs, str(side_s).split(".")[-1], px_s, cl, str(side_l).split(".")[-1], px_l))
        time.sleep(65)
        st_s, q_s, p_s = order_status(c, oid_s)
        st_l, q_l, p_l = order_status(c, oid_l)
        if not (st_s == "FILLED_ALL" and st_l == "FILLED_ALL"):
            # ⭐改價一次 marketable（必帶 qty——12-14 蟲修）；方向：open 賣追bid/買追ask；close 買追ask/賣追bid
            if st_s != "FILLED_ALL":
                b2, a2 = live_bid_ask(cs)
                npx = b2 if kind == "open" else a2
                if npx:
                    okc, msg = modify_px(c, f, oid_s, npx, qty)
                    log.append("T+65 短腿(%s)改價 %.2f：%s" % (str(side_s).split('.')[-1], npx, "OK" if okc else msg))
            if st_l != "FILLED_ALL":
                b3, a3 = live_bid_ask(cl)
                npx = a3 if kind == "open" else b3
                if npx:
                    okc, msg = modify_px(c, f, oid_l, npx, qty)
                    log.append("T+65 長腿(%s)改價 %.2f：%s" % (str(side_l).split('.')[-1], npx, "OK" if okc else msg))
            # bound 檢查：open 最壞 net＝bid(短)−ask(長) 唔准穿 floor
            if kind == "open" and floor is not None:
                b4, a4 = live_bid_ask(cs)
                b5, a5 = live_bid_ask(cl)
                if b4 and a5 and (b4 - a5) < floor:
                    log.append("⚠️ 改價後 worst net %.2f 穿 floor %.2f → 撤兩腿" % (b4 - a5, floor))
                    cancel_oid(c, f, oid_s); cancel_oid(c, f, oid_l)
                    return False, None, log
            time.sleep(60)
            # ⭐re-verify（status snapshot 可能 stale——CRWD 250P 隱藏成交實錄）
            st_s, q_s, p_s = order_status(c, oid_s)
            st_l, q_l, p_l = order_status(c, oid_l)
        if st_s == "FILLED_ALL" and st_l == "FILLED_ALL":
            net = p_s - p_l
            log.append("✅ 齊 fill：%s@%.2f/%s@%.2f net %+.2f" % (ku, p_s, lu, p_l, net if kind == "open" else -net))
            return True, round(net, 3), log
        if kind == "close":
            # ⭐12-14 蟲修（根修）：close 方向 partial＝**完成另一腿**，永不回滾——
            #   回滾會留裸腿／無謂 round trip（15.80 買返 15.28 賣出嘅長腿＝教訓）
            log.append("close partial（短%s 長%s）→ 完成另一腿，永不留裸腿" % (st_s, st_l))
            if st_s != "FILLED_ALL":
                b8, a8 = live_bid_ask(cs)
                if a8:
                    okc, msg = modify_px(c, f, oid_s, a8, qty)
                    log.append("完成短腿 BUY→ask %.2f：%s" % (a8, "OK" if okc else msg))
            if st_l != "FILLED_ALL":
                b9, a9 = live_bid_ask(cl)
                if b9:
                    okc, msg = modify_px(c, f, oid_l, b9, qty)
                    log.append("完成長腿 SELL→bid %.2f：%s" % (b9, "OK" if okc else msg))
            time.sleep(25)
            st_s, q_s, p_s = order_status(c, oid_s)
            st_l, q_l, p_l = order_status(c, oid_l)
            if st_s == "FILLED_ALL" and st_l == "FILLED_ALL":
                net = p_s - p_l
                log.append("✅ 完成齊：%s@%.2f/%s@%.2f net %+.2f" % (ku, p_s, lu, p_l, -net))
                return True, round(-net, 3), log
            # 仍未齊 → fail-loud，唔自動再嚟（人手接手）
            log.append("⛔ 完成腿仍未齊（短%s 長%s）→ 停手交人手，真倉態必須人手核！" % (st_s, st_l))
            return False, None, log
        # open 方向 partial → 回零（open 先啱用 rollback）
        log.append("open partial（短%s 長%s）→ 撤未成交＋平已成交回零" % (st_s, st_l))
        if st_s == "FILLED_ALL" and st_l != "FILLED_ALL":
            cancel_oid(c, f, oid_l)
            b6, a6 = live_bid_ask(cs)
            px = a6
            ret, data = c.place_order(price=px, qty=qty, code=cs, trd_side=f.TrdSide.BUY,
                                      trd_env=f.TrdEnv.REAL, acc_id=_ACC, order_type=f.OrderType.NORMAL)
            log.append("平短腿 BUY %s@%.2f：%s" % (cs, px, "OK" if ret == f.RET_OK else str(data)[:100]))
        elif st_l == "FILLED_ALL" and st_s != "FILLED_ALL":
            cancel_oid(c, f, oid_s)
            b7, a7 = live_bid_ask(cl)
            px = b7
            ret, data = c.place_order(price=px, qty=qty, code=cl, trd_side=f.TrdSide.SELL,
                                      trd_env=f.TrdEnv.REAL, acc_id=_ACC, order_type=f.OrderType.NORMAL)
            log.append("平長腿 SELL %s@%.2f：%s" % (cl, px, "OK" if ret == f.RET_OK else str(data)[:100]))
        else:
            cancel_oid(c, f, oid_s); cancel_oid(c, f, oid_l)
            log.append("兩腿都未成交 → 齊撤")
        # ⭐撤完必 re-verify 倉態（唔信 cancel 成功＝無倉）
        time.sleep(10)
        c2 = trade_ctx()
        try:
            qs2, _ = leg_qty_flat(c2, f, cs)
            ql2, _ = leg_qty_flat(c2, f, cl)
        finally:
            c2.close()
        if qs2 or ql2:
            log.append("⛔ 回零後倉態仍有腿（短 %s 長 %s）→ 停手交人手核！" % (qs2, ql2))
            return False, None, log
        return False, None, log
    finally:
        c.close()


def mirror_margin_used(q, book=None):
    """已 done 未平嘅 open ticket 按金總和（per-book cap：satellite 19,658／winner 26,000）"""
    closes_done = {(t.get("sym"), t.get("expiry")) for t in q if t.get("kind") == "close" and t.get("status") == "done"}
    used = 0.0
    for t in q:
        if t.get("kind") == "open" and t.get("status") == "done":
            if t.get("book", "winner") != (book or "winner"):
                continue
            if (t.get("sym"), t.get("expiry")) in closes_done:
                continue
            w = float(t.get("width") or (float(t.get("short_k")) - float(t.get("long_k"))))
            cr = float(t.get("credit_real") or 0)
            used += max(w - cr, 0.0) * 100 * int(t.get("contracts_real") or 1)
    return used


def main():
    if not et_session():
        return 0
    try:
        os.mkdir(LOCK)
    except Exception:
        return 0
    try:
        return _run()
    finally:
        try:
            os.rmdir(LOCK)
        except Exception:
            pass


def _run():
    q = q_load()
    pend = [t for t in q if t.get("status") == "pending"]
    if not pend:
        return 0
    acts = []
    nav = paper_nav()
    done_n = 0
    for t in pend:
        if done_n >= MAX_PER_RUN:
            break
        sym, exp = t["sym"], t["expiry"]
        ks, kl = float(t["short_k"]), float(t["long_k"])
        width = ks - kl
        n = int(t.get("contracts_real") or 1)
        if t["kind"] == "open":
            # dedupe：同 sym+expiry 已有 pending/done open
            if any(x is not t and x.get("kind") == "open" and x.get("sym") == sym
                   and x.get("expiry") == exp and x.get("status") in ("pending", "done") for x in q):
                t["status"] = "skip"; t["reason"] = "duplicate sym+expiry"
                continue
            ba = chain_ba(sym, exp)
            ku, lu = _pick(ba, ks), _pick(ba, kl)
            if ku is None or lu is None:
                t["retries"] = int(t.get("retries") or 0) + 1
                if t["retries"] >= MAX_RETRY:
                    t["status"] = "skip"; t["reason"] = "%d 輪攞不到鏈價" % t["retries"]
                    acts.append("❌ 鏡像 skip %s（鏈價 %d 輪冇價）" % (sym, t["retries"]))
                continue
            worst = round(ba[ku][0] - ba[lu][1], 3)
            cmin = max(width * 0.10, NET_FLOOR_MIN)
            if worst < cmin:
                t["retries"] = int(t.get("retries") or 0) + 1
                if t["retries"] >= MAX_RETRY:
                    t["status"] = "skip"; t["reason"] = "worst %.2f < %.2f（%d 輪）" % (worst, cmin, t["retries"])
                    acts.append("❌ 鏡像 skip %s（worst %.2f < 最低線 %.2f，唔追價）" % (sym, worst, cmin))
                else:
                    t["last_worst"] = worst
                continue
            margin = max(width - worst, 0.0) * 100 * n
            if margin > nav * NAME_CAP_PCT / 100.0:
                t["status"] = "skip"; t["reason"] = "margin %.0f > 5%% NAV %.0f" % (margin, nav * NAME_CAP_PCT / 100.0)
                acts.append("❌ 鏡像 skip %s（單名按金 %.0f 爆 5%% 錨）" % (sym, margin))
                continue
            # ⭐12-22 book-aware cap：satellite→19,658（衛星自己 cap）；winner→26,000
            _cap = 19658.0 if t.get("book") == "satellite" else CAP_TOTAL_MARGIN
            used = mirror_margin_used(q, t.get("book"))
            if used + margin > _cap:
                t["status"] = "skip"; t["reason"] = "總按金 %.0f+%.0f 爆 cap %.0f" % (used, margin, _cap)
                acts.append("❌ 鏡像 skip %s（總按金爆 %s cap）" % (sym, "衛星 19.7k" if _cap < 20000 else "26k"))
                continue
            ok, net, log = exec_spread(sym, ks, kl, exp, n, "open")
            t["exec_log"] = log
            if ok:
                t["status"] = "done"; t["credit_real"] = net
                t["width"] = width; t["fill_ts"] = datetime.now().isoformat()
                acts.append("🔁✅ 鏡像開倉 %s %s/%s ×%d（%s）net %+.2f" %
                            (sym, t["short_k"], t["long_k"], n, "shadow半量" if t.get("shadow") else "1:1", net))
                done_n += 1
            else:
                t["retries"] = int(t.get("retries") or 0) + 1
                t["last_worst"] = worst
                if t["retries"] >= MAX_RETRY and log and "冇價" in log[0]:
                    t["status"] = "skip"; t["reason"] = "執行失敗：" + (log[0] if log else "?")
                    acts.append("❌ 鏡像 skip %s：%s" % (sym, t["reason"]))
                elif ok is False:
                    t["status"] = "rolled" if any("撤" in l or "平" in l for l in log) else "pending"
                    if t["status"] == "rolled":
                        acts.append("🔁↩️ 鏡像 rollback %s（半成品回零，下輪再評）" % sym)
                # else：留 pending 下輪 retry
        else:  # close
            ok, net, log = exec_spread(sym, ks, kl, exp, n, "close")
            t["exec_log"] = log
            if ok:
                t["status"] = "done"; t["debit_real"] = -net if net is not None else None
                t["fill_ts"] = datetime.now().isoformat()
                acts.append("🔁✅ 鏡像平倉 %s %s/%s ×%d debit %.2f（%s）" %
                            (sym, t["short_k"], t["long_k"], n, t["debit_real"] or 0, t.get("reason") or ""))
                done_n += 1
            elif ok is False:
                t["retries"] = int(t.get("retries") or 0) + 1
                if t["retries"] >= MAX_RETRY:
                    t["status"] = "skip"; t["reason"] = "平倉執行失敗 %d 輪" % t["retries"]
                    acts.append("❌ 鏡像平倉 skip %s — ⚠️ 真倉仍有腿，要人手跟！" % sym)
                # else 下輪 retry
            else:
                pass   # 冇價 → 下輪
    if acts:
        q_save(q)
        tg("🔁 真倉鏡像 %s\n· %s" % (date.today().isoformat(), "\n· ".join(acts)))
        print("mirror acts:\n · " + "\n · ".join(acts))
        try:
            subprocess.run(["git", "add", "real_mirror_queue.json"], cwd=DIR, check=False)
            r = subprocess.run(["git", "commit", "-q", "-m", "mirror exec %s" % date.today().isoformat()],
                               cwd=DIR, capture_output=True, text=True)
            if r.returncode == 0:
                subprocess.run(["git", "push", "-q", "origin", "main"], cwd=DIR, check=True)
        except Exception as e:
            print("push skip: %s" % e.__class__.__name__)
    else:
        q_save(q)   # retries 更新都寫返
    return 0


if __name__ == "__main__":
    sys.exit(main())
