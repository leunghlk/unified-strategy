#!/usr/bin/python3
# ⭐12-23 鏡像對數 alarma（用戶令「唔好俾我再發現到 paper 有真冇」）：
#   每晚 22:15 HKT（兩本簿 21:40 run＋executor 幾個 cycle 之後）核對：
#   paper 兩簿全部 open 倉 → 對 real_mirror_queue ticket →
#   ✅ done／⏳ pending（<60min 正常）／❌ skip（列原因）／🚨 ticket 冇發＝缺缺口 → TG 炸響
#   「paper 有真冇」由機器拉自己，唔再用戶發現。
import json, os, sys
from datetime import datetime, timedelta

DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, DIR)
Q = os.path.join(DIR, "real_mirror_queue.json")


def q_load():
    try:
        q = json.load(open(Q))
        return q if isinstance(q, list) else []
    except Exception:
        return []


def tg(msg):
    try:
        from tg_engine import tg as _tg
        _tg(msg)
    except Exception as e:
        print("tg skip: %s" % e.__class__.__name__)


def main():
    q = q_load()
    by_id = {t.get("id"): t for t in q}
    lines, gaps = [], 0
    now = datetime.now()
    for f, label in (("paper_book.json", "W"), ("paper_satellite_d10.json", "🛰️")):
        try:
            d = json.load(open(os.path.join(DIR, f)))
        except Exception:
            continue
        # ⭐每簿各自嘅 wiring 接線日：winner 12-08／衛星 12-22（12-19 週六回收補開倉實錄）
        cutoff = "2026-12-22" if "satellite" in f else "2026-12-08"
        for e in (d.get("entries") or []):
            if e.get("status") != "open":
                continue
            opened = str(e.get("date") or "")
            if opened < cutoff:
                continue
            exp = str(e.get("expiry") or "")
            oid = "O-%s-%s-%s" % (e.get("sym"), exp, opened)
            t = by_id.get(oid)
            if t is None:
                gaps += 1
                lines.append("🚨 %s %s %s/%s（%s 開）— ticket 冇發＝鏡像缺口！"
                             % (label, e.get("sym"), e.get("short_k"), e.get("long_k"), opened))
            elif t.get("status") == "done":
                lines.append("✅ %s %s ×%s net %s（%s）" % (label, e.get("sym"), t.get("contracts_real"), t.get("credit_real"), t.get("fill_ts", "")[:16]))
            elif t.get("status") == "pending":
                ts = t.get("ts") or ""
                try:
                    age_h = (now - datetime.fromisoformat(ts)).total_seconds() / 3600.0
                except Exception:
                    age_h = 0
                if age_h > 1.0:
                    gaps += 1
                    lines.append("🚨 %s %s pending %+.0fhr（retries %s）— executor 仲未搞掂！"
                                 % (label, e.get("sym"), age_h, t.get("retries")))
                else:
                    lines.append("⏳ %s %s 排隊中（%s）" % (label, e.get("sym"), t.get("last_worst") or ""))
            elif t.get("status") == "skip":
                lines.append("❌ %s %s 真倉 skip：%s" % (label, e.get("sym"), t.get("reason") or "?"))
            else:  # rolled 等
                lines.append("↩️ %s %s %s：%s" % (label, e.get("sym"), t.get("status"), t.get("reason") or ""))
    if not lines:
        print("reconcile: 兩簿冇 post-wiring open 倉")
        return 0
    n_gap = sum(1 for l in lines if l.startswith("🚨"))
    if n_gap:
        tg("🚨 鏡像對數 %s — %d 個缺口！\n· %s" % (datetime.now().strftime("%m-%d %H:%M"), n_gap, "\n· ".join(lines)))
        print("GAPS %d" % n_gap)
    else:
        print("reconcile OK:\n · " + "\n · ".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
