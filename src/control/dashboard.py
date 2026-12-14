#!/usr/bin/env python3
"""KF-CONTROL: /admin/overview の集約から、本人用ダッシュボードの
1ファイル HTML スナップショットを生成する（管理画面）。

- ハブの DB を Store で開き（無ければ作成／移行し得る）、Store.overview() の結果を焼き込む
- 外部依存なし（標準ライブラリのみ）。生成物は単体で開ける
- デザインは管制画面風（明灰＋黒＋シグナルイエロー、角切り、
  ハザードストライプ、等幅英字ラベル、管制画面グリッド）

使い方:
  python3 dashboard.py [--db PATH] [--out PATH]
"""
import argparse
import html
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from kf_core import Store, classify_contact  # noqa: E402

DISPLAY = {}  # 既定は role 名をそのまま表示する
CONTACT_JA = {"awake": "起きてる", "sleep": "寝てる", "unknown": "不明"}
STATE_JA = {
    "issued": "発出", "acked": "受領", "in_progress": "着手中",
    "done": "完了", "failed": "失敗", "canceled": "取消",
    "input_required": "判断待ち",
}


def esc(x):
    return html.escape(str(x if x is not None else ""))


def fmt_ts(ts):
    if not ts:
        return "—"
    return time.strftime("%m/%d %H:%M", time.localtime(ts))


def ago(ts, now):
    if not ts:
        return "—"
    d = max(0, int(now // 1) - int(ts // 1))
    if d < 60:
        return f"{d}秒前"
    if d < 3600:
        return f"{d // 60}分前"
    if d < 86400:
        return f"{d // 3600}時間前"
    return f"{d // 86400}日前"


def latest_session(agent):
    sessions = agent.get("sessions") or []
    return max(sessions, key=lambda s: s["last_heartbeat"]) if sessions else None


def render(ov):
    now = ov["generated_at"]
    att = ov["attention"]
    n_att = (len(att["failed_instructions"])
             + len(att.get("input_required_instructions", []))
             + len(att["stale_queued_messages"]))

    att_items = []
    for i in att.get("input_required_instructions", []):
        att_items.append(
            f'<div class="att-item"><span class="tag tag-red">JUDGE</span>'
            f' 指示 #{i["id"]} {esc(i["issuer_role"])} → '
            f'{esc(i["assignee_role"])}: {esc(i["body"][:80])}'
            f'（入力待ち）</div>')
    for i in att["failed_instructions"]:
        att_items.append(
            f'<div class="att-item"><span class="tag tag-red">FAILED</span>'
            f' 指示 #{i["id"]} {esc(i["issuer_role"])} → '
            f'{esc(i["assignee_role"])}: {esc(i["body"][:80])}</div>')
    for m in att["stale_queued_messages"]:
        att_items.append(
            f'<div class="att-item"><span class="tag tag-red">STALE</span>'
            f' 連絡 #{m["id"]} {esc(m["from_role"])} → '
            f'{esc(m["to_role"])}（{ago(m["created_at"], now)}から未達）</div>')
    att_html = "".join(att_items) if att_items else \
        '<div class="att-clear">ALL CLEAR — 判断待ち・失敗・滞留はありません</div>'

    agent_cards = []
    for a in ov["agents"]:
        role = a["role"]
        latest = latest_session(a)
        contact = classify_contact(now, a.get("last_contact_at"))
        machine = esc(latest["machine"]) if latest else "—"
        last = a.get("last_contact_at")
        hb = (f"{ago(last, now)}（{fmt_ts(last)}）" if last else "記録なし")
        agent_cards.append(f"""
        <div class="card agent p-{contact}">
          <div class="card-head"><span class="role">{esc(DISPLAY.get(role, role))}</span>
          <span class="tag contact-tag tag-{contact}">{CONTACT_JA[contact]}</span></div>
          <div class="kv">MACHINE <b>{machine}</b></div>
          <div class="kv">最終接触 <b>{hb}</b></div>
          <div class="kv">SESSIONS <b>{len(a.get('sessions') or [])}</b></div>
        </div>""")

    ins_rows = []
    for i in ov["instructions"]:
        st = i["state"]
        ins_rows.append(f"""
        <tr><td class="mono">#{i['id']}</td>
        <td>{esc(i['issuer_role'])} → {esc(i['assignee_role'])}</td>
        <td><span class="tag tag-state-{esc(st)}">{esc(STATE_JA.get(st, st))}</span></td>
        <td class="body">{esc(i['body'][:120])}</td>
        <td class="mono">{fmt_ts(i['updated_at'])}</td></tr>""")

    msg_items = []
    for m in ov["messages"]:
        to = m["to_role"] or (f"#{m['room_id']}" if m["room_id"] else "ALL")
        msg_items.append(f"""
        <div class="msg">
          <div class="msg-head"><span class="mono">#{m['id']}</span>
          <b>{esc(m['from_role'])}</b> → <b>{esc(to)}</b>
          <span class="thread">{esc(m['thread'] or '')}</span>
          <span class="msg-status">{esc(m['status'])}</span>
          <span class="mono">{fmt_ts(m['created_at'])}</span></div>
          <div class="msg-body">{esc(m['body'])}</div>
        </div>""")

    def fmt_metric(k, v):
        if "latency" in k:  # 秒は読みやすい形に丸める
            if v >= 3600:
                return f"{v / 3600:.1f}h"
            if v >= 120:
                return f"{v / 60:.1f}m"
            return f"{v:.1f}s"
        if isinstance(v, float):
            return f"{v:.2f}"
        return str(v)

    dm = ov["metrics"]
    metric_cells = "".join(
        f'<div class="metric"><div class="metric-num">'
        f'{esc(fmt_metric(k, v))}</div>'
        f'<div class="metric-label">{esc(k)}</div></div>'
        for k, v in dm.items() if isinstance(v, (int, float)))

    mem_rows = "".join(
        f'<tr><td class="mono">{esc(m["key"])}</td>'
        f'<td class="body">{esc(m["value"])}</td>'
        f'<td>{esc(m["author_role"] or "")}</td></tr>'
        for m in ov["memory"])

    return f"""<!DOCTYPE html>
<html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>KNOTFIELD // KF-CONTROL</title>
<style>
* {{ box-sizing: border-box; margin: 0; padding: 0; }}
body {{ background: #dcdcda; color: #141414; font-family: "Hiragino Kaku Gothic ProN", "Noto Sans JP", sans-serif; }}
.mono, .metric-label, .tag, .card-head, h2 {{ font-family: "SF Mono", Consolas, "Courier New", monospace; }}
header {{ background: #141414; color: #f2f2f0; padding: 18px 20px 14px; position: relative; overflow: hidden; }}
header::after {{ content: ""; position: absolute; right: 0; top: 0; width: 220px; height: 100%;
  background: repeating-linear-gradient(45deg, #ffd400 0 14px, #141414 14px 28px); opacity: .9; }}
h1 {{ font-size: 22px; letter-spacing: .12em; }}
h1 .kf {{ color: #ffd400; }}
.sub {{ font-size: 11px; letter-spacing: .2em; color: #bdbdb9; margin-top: 4px; }}
main {{ padding: 16px; display: flex; flex-direction: column; gap: 16px; max-width: 1100px; margin: 0 auto; }}
section {{ background: #ececea; border: 2px solid #141414; clip-path: polygon(0 0, calc(100% - 14px) 0, 100% 14px, 100% 100%, 14px 100%, 0 calc(100% - 14px)); padding: 14px; }}
h2 {{ font-size: 13px; letter-spacing: .25em; border-bottom: 2px solid #141414; padding-bottom: 6px; margin-bottom: 10px; }}
h2 .n {{ background: #141414; color: #ffd400; padding: 1px 7px; margin-right: 8px; }}
.attention {{ border-color: #141414; background: {"#ffd400" if n_att else "#ececea"}; }}
.att-clear {{ font-weight: bold; letter-spacing: .05em; }}
.att-item {{ padding: 4px 0; font-size: 14px; }}
.grid {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(240px, 1fr)); gap: 10px; }}
.card {{ background: #f4f4f2; border: 2px solid #141414; padding: 10px; }}
.card-head {{ display: flex; justify-content: space-between; align-items: center; margin-bottom: 8px; }}
.role {{ font-weight: bold; font-size: 13px; letter-spacing: .05em; }}
.kv {{ font-size: 11px; color: #55554f; letter-spacing: .08em; padding: 2px 0; }}
.kv b {{ color: #141414; float: right; }}
.tag {{ font-size: 10px; padding: 2px 6px; letter-spacing: .1em; background: #141414; color: #f2f2f0; }}
.tag-awake {{ background: #141414; color: #ffd400; }}
.tag-sleep {{ background: #8a8a84; }}
.tag-unknown {{ background: #c9c9c4; color: #55554f; }}
.tag-red {{ background: #d43a2f; color: #fff; }}
.tag-state-done {{ background: #2e7d32; color: #fff; }}
.tag-state-failed {{ background: #d43a2f; color: #fff; }}
.tag-state-in_progress {{ background: #ffd400; color: #141414; }}
.tag-state-input_required {{ background: #d43a2f; color: #fff; }}
table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
td, th {{ padding: 6px 8px; border-bottom: 1px solid #c9c9c4; vertical-align: top; text-align: left; }}
td.body {{ max-width: 460px; }}
.msg {{ border-bottom: 1px solid #c9c9c4; padding: 8px 0; }}
.msg-head {{ font-size: 12px; color: #55554f; display: flex; gap: 8px; flex-wrap: wrap; }}
.msg-head b {{ color: #141414; }}
.thread {{ color: #8a8a84; }}
.msg-status {{ margin-left: auto; text-transform: uppercase; letter-spacing: .1em; font-size: 10px; }}
.msg-body {{ font-size: 14px; padding-top: 3px; white-space: pre-wrap; word-break: break-word; }}
.metrics {{ display: flex; gap: 10px; flex-wrap: wrap; }}
.metric {{ background: #141414; color: #f2f2f0; padding: 10px 14px; min-width: 110px; }}
.metric-num {{ font-size: 22px; color: #ffd400; font-weight: bold; }}
.metric-label {{ font-size: 10px; letter-spacing: .15em; color: #bdbdb9; }}
footer {{ text-align: center; font-size: 11px; color: #55554f; padding: 6px 0 18px; letter-spacing: .15em; }}
</style></head><body>
<header><h1><span class="kf">KNOTFIELD</span> // KF-CONTROL</h1>
<div class="sub">AGENT LINK SYSTEM — OWNER DASHBOARD / SNAPSHOT {fmt_ts(now)}</div></header>
<main>
<div id="stale" style="display:none;background:#d43a2f;color:#fff;padding:8px 12px;font-weight:bold;">STALE — 集計が10分より古いため、状態は不明です</div>
<section class="attention"><h2><span class="n">01</span>ATTENTION / 判断待ち・異常</h2>{att_html}</section>
<section><h2><span class="n">02</span>AGENTS / 参加者と最終接触（30分以内=起きてる）</h2><div class="grid">{''.join(agent_cards)}</div></section>
<section><h2><span class="n">03</span>INSTRUCTIONS / 指示の状態</h2>
<table><tr><th>ID</th><th>FROM → TO</th><th>STATE</th><th>BODY</th><th>UPDATED</th></tr>{''.join(ins_rows)}</table></section>
<section><h2><span class="n">04</span>DELIVERY / 配送の数字</h2><div class="metrics">{metric_cells}</div></section>
<section><h2><span class="n">05</span>MESSAGES / 直近の連絡</h2>{''.join(msg_items)}</section>
<section><h2><span class="n">06</span>SHARED MEMORY / 共通記憶</h2>
<table><tr><th>KEY</th><th>VALUE</th><th>BY</th></tr>{mem_rows}</table></section>
</main>
<footer>KNOTFIELD // KF-CONTROL — READ ONLY SNAPSHOT</footer>
<script>
if (Math.floor(Date.now()/1000) - Math.floor({now!r}) > 600) {{
  document.getElementById("stale").style.display = "block";
  document.querySelectorAll(".contact-tag").forEach(e => {{
    e.textContent = "不明"; e.className = "tag contact-tag tag-unknown";
  }});
}}
</script></body></html>"""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(
        Path(__file__).resolve().parents[2] / "data" / "kf-core.sqlite3"))
    ap.add_argument("--out", default=str(
        Path(__file__).resolve().parents[2] / "data" / "dashboard.html"))
    a = ap.parse_args()
    store = Store(a.db)
    try:
        ov = store.overview(message_limit=50)
    finally:
        store.close()
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render(ov), encoding="utf-8")
    print(f"wrote {out} ({out.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
