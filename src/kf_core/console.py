"""KF-CONTROL ウェブ管理コンソール。

ハブ本体（server.py）が /admin で配信する単一画面。スペース版
KF-CONTROL が「覗き見」だったのに対し、こちらは本人がブラウザで
管理まで行うための製品面:

- 概要（overview の可視化）／参加者（登録・失効・スニペット表示）／
  指示と連絡／設定（初回セットアップウィザードを含む）／
  メンテナンス（整合性チェック・バックアップ・セッション掃除・
  ダッシュボード再生成・セルフテスト）／監査ログ
- 認証は参加者 role と分けた管理専用資格だけ。
  画面の殻（この HTML）は秘密を含まないので無認証で配り、データと
  操作は全部 /admin/api/* 側で認証する。
- 設定の実体: ハブ名・オーナー名は 共通記憶（名前や決定事項を
  置く場所として設計済み）に system/ キーで持つ。それ以外の値
  （配送ポリシー・在席しきい値・スキーマ版など）はコード定数や
  起動引数が正本なので、画面では「参照のみ」と明示して並べる。
  実在しない設定項目は作らない。
- トークン平文が出るのは発行時の応答だけ（store.register_agent の
  契約どおり）。一覧や状態の応答にはハッシュすら含めない。
- 管理操作は store.log_admin_action で監査に残す（actor=admin）。

server.py から呼ばれる関数群がこのモジュールの実体で、HTTP の
細部（ヘッダーやステータス）は server.py 側に置く。循環 import を
避けるため、このモジュールは server.py を import しない
（サーバー情報は get_state の引数で受け取る）。
"""

import json
import re
import sqlite3
import tempfile
import time
from pathlib import Path

from .store import COORDINATOR_ROLE

OWNER_ROLE = COORDINATOR_ROLE
ADMIN_ACTOR = "admin"
HUB_NAME_KEY = "system/hub-name"
OWNER_NAME_KEY = "system/owner-name"

_ROLE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


# ---------- 状態の集約 ----------
def _memory_value(store, key):
    try:
        return store.recall(key)["value"]
    except KeyError:
        return ""


def get_settings(store):
    hub_name = _memory_value(store, HUB_NAME_KEY)
    owner_name = _memory_value(store, OWNER_NAME_KEY)
    return {
        "hub_name": hub_name,
        "owner_name": owner_name,
        # ウィザードの入口条件は セットアップの最初の入力＝ハブ名。
        # 名前が入っていれば初期設定済みとみなす
        "setup_complete": bool(hub_name),
    }


def get_state(hub, server_info):
    """コンソールの全画面ぶんの材料を1回で返す。

    秘密（トークン平文・ハッシュ）はどの部品にも含まれない
    （list_agents / overview の既存契約どおり）。
    """
    wake = hub.metrics()["wake"]  # Hub.metrics は自分でロックを取る
    with hub.lock:
        store = hub.store
        ov = store.overview(message_limit=50, instruction_limit=100)
        health = store.health()
        audit = store.list_audit(200)
        settings = get_settings(store)
        db_path = store.db_path
    info = dict(server_info)
    info["schema_version"] = health["schema_version"]
    info["db_path"] = db_path
    return {
        "overview": ov,
        "health": health,
        "wake": wake,
        "audit": audit,
        "settings": settings,
        "coordinator_role": COORDINATOR_ROLE,
        "server_info": info,
    }


def run_integrity(hub):
    with hub.lock:
        return hub.store.integrity_check()


# ---------- 設定 ----------
def save_settings(hub, body):
    """ハブ名・オーナー名を共通記憶へ保存する（実体は  memory）。

    送られてきた項目だけを更新する。値は表示名であって秘密では
    ないが、監査 detail には項目名だけを残す。
    """
    fields = []
    with hub.lock:
        store = hub.store
        if body.get("hub_name") is not None:
            store.remember(HUB_NAME_KEY, str(body["hub_name"]).strip(),
                           ADMIN_ACTOR)
            fields.append("hub_name")
        if body.get("owner_name") is not None:
            store.remember(OWNER_NAME_KEY, str(body["owner_name"]).strip(),
                           ADMIN_ACTOR)
            fields.append("owner_name")
        if fields:
            store.log_admin_action(ADMIN_ACTOR, "admin_save_settings",
                                   {"fields": fields})
        settings = get_settings(store)
    return {"ok": True, "settings": settings}


# ---------- 参加者 ----------
def issue_agent(hub, body, mcp_url):
    """エージェントを登録（再登録＝ローテーション）し、トークンを
    この応答で一度だけ返す。スニペットは setup.py と同じ形。

    トークン平文はこの戻り値にだけ存在する。呼び出し側（画面）は
    表示したら破棄する前提で、状態の再取得には決して含まれない。
    """
    role = str(body.get("role") or "").strip()
    if not _ROLE_RE.match(role):
        raise ValueError(
            "role must be lowercase letters/digits/-/_ : " + role)
    skills = body.get("skills") or None
    kind = str(body.get("kind") or "mcp")
    with hub.lock:
        store = hub.store
        existed = any(a["role"] == role for a in store.list_agents())
        token = store.register_agent(role, skills=skills)
        store.log_admin_action(ADMIN_ACTOR, "admin_issue_token",
                               {"role": role, "rotated": existed})
    snippet_mcp = {
        "mcpServers": {
            "knotfield": {
                "type": "http",
                "url": mcp_url,
                "headers": {"Authorization": f"Bearer {token}"},
            }
        }
    }
    base = mcp_url[:-len("/mcp")] if mcp_url.endswith("/mcp") else mcp_url
    snippet_rest = (
        f"# REST 口: POST {base}/v1/<tool>"
        "（引数は JSON、結果はそのまま返る）\n"
        f"# Authorization: Bearer {token}\n"
        f"# 例: curl -X POST {base}/v1/post_message"
        " -H 'Authorization: Bearer <token>'"
        " -d '{\"to_role\": \"" + COORDINATOR_ROLE + "\", \"body\": \"...\"}'"
    )
    return {
        "role": role,
        "kind": kind,
        "rotated": existed,
        "token": token,
        "snippet_mcp": json.dumps(snippet_mcp, ensure_ascii=False, indent=2),
        "snippet_rest": snippet_rest,
    }


def revoke_agent(hub, body):
    """トークンを失効する。オーナー自身はコンソールから失効させない
    （自分で自分の鍵を捨てると管理画面に入れなくなるため。CLI からは
    可能、という線引き）。"""
    role = str(body.get("role") or "").strip()
    if role == OWNER_ROLE:
        raise ValueError(
            "the owner role cannot be revoked from the console"
            " (use the admin CLI instead)")
    with hub.lock:
        store = hub.store
        store.revoke_agent(role)  # 未知の role は KeyError
        store.log_admin_action(ADMIN_ACTOR, "admin_revoke_token",
                               {"role": role})
    return {"ok": True, "role": role}


# ---------- メンテナンス ----------
def make_backup(hub):
    """DB の一貫スナップショットを bytes で返す。

    WAL 稼働中でも sqlite3 の backup API で一貫した複製が取れる。
    取得したこと自体を監査に残す（中身は残さない）。
    """
    tmp = tempfile.NamedTemporaryFile(
        prefix="kf-backup-", suffix=".sqlite3", delete=False)
    tmp_path = Path(tmp.name)
    tmp.close()
    try:
        dst = sqlite3.connect(str(tmp_path))
        try:
            with hub.lock:
                hub.store.conn.backup(dst)
        finally:
            dst.close()
        data = tmp_path.read_bytes()
    finally:
        tmp_path.unlink(missing_ok=True)
    with hub.lock:
        hub.store.log_admin_action(ADMIN_ACTOR, "admin_backup_download",
                                   {"bytes": len(data)})
    return data


def prune_sessions(hub, body):
    """古いセッションの掃除。older_than_hours より古い heartbeat の
    行を消す（既定24時間）。削除は store 側が監査する。"""
    try:
        hours = float(body.get("older_than_hours", 24))
    except (TypeError, ValueError):
        raise ValueError("older_than_hours must be a number")
    if hours <= 0.5:
        raise ValueError(
            "older_than_hours must exceed 0.5 (BOT contact window)")
    cutoff = time.time() - hours * 3600
    with hub.lock:
        deleted = hub.store.prune_sessions(cutoff, actor=ADMIN_ACTOR)
    return {"ok": True, "deleted": deleted, "older_than_hours": hours}


def regenerate_dashboard(hub):
    """静的スナップショット（data/dashboard.html）を再生成する。

    生成ロジックは src/control/dashboard.py の render() が正本。
    出力先は DB と同じフォルダの dashboard.html（本番レイアウト）。
    """
    try:
        from control.dashboard import render as _render
    except ImportError as e:
        raise ValueError(f"dashboard generator unavailable: {e}") from e
    ov = hub.overview()
    out = Path(hub.store.db_path).parent / "dashboard.html"
    out.write_text(_render(ov), encoding="utf-8")
    size = out.stat().st_size
    with hub.lock:
        hub.store.log_admin_action(ADMIN_ACTOR, "admin_regenerate_dashboard",
                                   {"bytes": size})
    return {"ok": True, "path": str(out), "bytes": size}


# ---------- 参加者アイコン ----------
# 公開版にはキャラクター素材を含めない。既定では全 role が頭文字
# タイルで表示される。運用者が自前の素材を用意する場合だけ、
# role -> assets/ 内ファイル名の許可表をここへ追加する。
_ICON_DIR = Path(__file__).parent / "assets"
ICON_FILES = {}
_ICON_TYPES = {".png": "image/png", ".webp": "image/webp"}
_icon_cache = {}


def icon_asset(role):
    """アイコン (bytes, content_type)。無ければ None。

    "<role>"、"<role>/awake"、"<role>/sleep" を引く。
    role と状態は許可表で引くだけで、パス文字列をそのまま使わない。
    """
    key = role or ""
    parts = key.split("/")
    if len(parts) == 1:
        name = ICON_FILES.get(parts[0])
    elif len(parts) == 2 and parts[0] in ICON_FILES \
            and parts[1] in ("awake", "sleep"):
        name = f"{parts[0]}-{parts[1]}.png"
    else:
        name = None
    if not name:
        return None
    if key not in _icon_cache:
        path = _ICON_DIR / name
        if not path.exists():
            return None
        _icon_cache[key] = (
            path.read_bytes(), _ICON_TYPES.get(path.suffix, "image/png"))
    return _icon_cache[key]


# ---------- 画面本体 ----------
CONSOLE_HTML = r"""<!DOCTYPE html>
<html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>KNOTFIELD // KF-CONTROL CONSOLE</title>
<style>
* { box-sizing: border-box; margin: 0; padding: 0; border-radius: 0 !important; }
:root { --ink: #141414; --paper: #ffffff; --bg: #f4f4f2; --lime: #c6e70d;
        --gray: #6d6d66; --line: #141414; --soft: #e4e4e0; --red: #d43a2f; }
body { background: var(--bg); color: var(--ink);
       font-family: "Hiragino Kaku Gothic ProN", "Noto Sans JP", sans-serif; }
.mono, .lbl, .tag, button, .navbtn, h2, .metric-label
  { font-family: ui-monospace, "SF Mono", Consolas, "Courier New", monospace; }
.lbl { font-size: 10px; letter-spacing: .18em; color: var(--gray);
       text-transform: uppercase; }
a { color: var(--ink); }
/* ---- layout ---- */
#app { display: flex; min-height: 100vh; }
aside { width: 218px; flex: 0 0 218px; background: var(--ink); color: #f2f2f0;
        padding: 18px 0 14px; position: sticky; top: 0; height: 100vh;
        display: flex; flex-direction: column; }
aside .brand { padding: 0 16px 14px; border-bottom: 1px solid #333; }
aside .brand .kf { font-size: 19px; font-weight: bold; letter-spacing: .1em; }
aside .brand .kf b { background: var(--lime); color: var(--ink);
                     padding: 0 5px; }
#hub-name { font-size: 12px; color: var(--lime); margin-top: 5px;
            letter-spacing: .08em; word-break: break-all; }
nav { padding: 12px 0; flex: 1; }
.navbtn { display: block; width: 100%; text-align: left; background: none;
          border: none; border-left: 6px solid transparent; color: #f2f2f0;
          font-size: 12px; letter-spacing: .14em; padding: 11px 16px;
          cursor: pointer; }
.navbtn:hover { background: #232320; }
.navbtn.active { border-left-color: var(--lime); background: #232320;
                 color: var(--lime); }
.navbtn .cnt { float: right; background: var(--lime); color: var(--ink);
               padding: 0 6px; font-size: 11px; }
aside .foot { padding: 12px 16px 0; border-top: 1px solid #333;
              font-size: 11px; color: #9a9a94; }
aside .foot button { margin-top: 8px; }
main { flex: 1; padding: 20px 22px 40px; min-width: 0; max-width: 1080px; }
header.top { display: flex; align-items: baseline; gap: 14px;
             border-bottom: 3px solid var(--ink); padding-bottom: 10px;
             margin-bottom: 16px; flex-wrap: wrap; }
header.top h1 { font-size: 24px; letter-spacing: .06em; }
header.top .sub { font-size: 11px; color: var(--gray); letter-spacing: .15em; }
header.top .spacer { flex: 1; }
section.screen { display: none; flex-direction: column; gap: 16px; }
section.screen.active { display: flex; }
.panel { background: var(--paper); border: 2px solid var(--line); padding: 14px 16px; }
.panel h2 { font-size: 13px; letter-spacing: .22em; border-bottom: 2px solid var(--ink);
            padding-bottom: 6px; margin-bottom: 12px; }
.panel h2 .n { background: var(--ink); color: var(--lime); padding: 1px 7px;
               margin-right: 8px; }
.hazard { background: repeating-linear-gradient(45deg, var(--lime) 0 14px, var(--ink) 14px 28px);
          height: 10px; }
.attention { background: var(--lime); }
.attention .clear { font-weight: bold; letter-spacing: .04em; }
.att-item { padding: 4px 0; font-size: 14px; }
.grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(230px, 1fr)); gap: 10px; }
.card { border: 2px solid var(--ink); padding: 10px 12px; background: var(--paper); }
.card .head { display: flex; justify-content: space-between; align-items: center; margin-bottom: 6px; }
.card .role { font-weight: bold; font-size: 14px; letter-spacing: .04em; }
.kv { font-size: 11px; color: var(--gray); letter-spacing: .06em; padding: 2px 0; }
.kv b { color: var(--ink); float: right; font-weight: bold; }
.tag { font-size: 10px; padding: 2px 7px; letter-spacing: .1em;
       background: var(--ink); color: #f2f2f0; white-space: nowrap; }
.tag-lime { background: var(--lime); color: var(--ink); }
.tag-gray { background: #b9b9b3; color: var(--ink); }
.tag-red { background: var(--red); color: #fff; }
.tag-soft { background: var(--soft); color: var(--gray); }
table { width: 100%; border-collapse: collapse; font-size: 13px; }
td, th { padding: 6px 8px; border-bottom: 1px solid var(--soft);
         vertical-align: top; text-align: left; }
th { font-size: 10px; letter-spacing: .15em; color: var(--gray);
     font-family: ui-monospace, Consolas, monospace; }
td.body, .msg-body { word-break: break-word; white-space: pre-wrap; }
.msg { border-bottom: 1px solid var(--soft); padding: 8px 0; }
.msg-head { font-size: 12px; color: var(--gray); display: flex; gap: 8px; flex-wrap: wrap; }
.msg-head b { color: var(--ink); }
.msg-status { margin-left: auto; text-transform: uppercase; letter-spacing: .1em; font-size: 10px; }
.metrics { display: flex; gap: 10px; flex-wrap: wrap; }
.metric { background: var(--ink); color: #f2f2f0; padding: 10px 14px; min-width: 104px; }
.metric-num { font-size: 21px; color: var(--lime); font-weight: bold; }
.metric-label { font-size: 9px; letter-spacing: .14em; color: #bdbdb9; margin-top: 2px; }
button { background: var(--ink); color: #f2f2f0; border: 2px solid var(--ink);
         font-size: 12px; letter-spacing: .1em; padding: 7px 14px; cursor: pointer; }
button:hover { background: #2b2b28; }
button.primary { background: var(--lime); color: var(--ink); }
button.primary:hover { background: #d3f02a; }
button.danger { background: var(--paper); color: var(--red); border-color: var(--red); }
button.ghost { background: var(--paper); color: var(--ink); }
button.small { padding: 3px 9px; font-size: 11px; }
button:disabled { opacity: .45; cursor: default; }
input[type=text], input[type=password], select, textarea
  { border: 2px solid var(--ink); background: var(--paper); color: var(--ink);
    font-size: 14px; padding: 7px 9px; font-family: inherit; }
input:focus, select:focus, textarea:focus { outline: 3px solid var(--lime); }
.form-row { display: flex; gap: 10px; flex-wrap: wrap; align-items: end; margin-bottom: 10px; }
.form-row .field { display: flex; flex-direction: column; gap: 4px; }
.note { font-size: 12px; color: var(--gray); line-height: 1.6; }
.warn { background: var(--ink); color: var(--lime); padding: 10px 12px;
        font-size: 13px; line-height: 1.6; }
pre.snippet { background: var(--ink); color: #f2f2f0; padding: 12px;
              font-size: 12px; overflow-x: auto; white-space: pre-wrap;
              word-break: break-all; margin: 6px 0; }
.step { border: 2px solid var(--ink); padding: 12px 14px; margin-bottom: 10px; }
.step .st-head { display: flex; gap: 10px; align-items: center; margin-bottom: 8px; }
.step .st-n { background: var(--ink); color: var(--lime); font-weight: bold;
              padding: 2px 9px; font-family: ui-monospace, monospace; }
.step.done { border-color: var(--gray); }
.step.done .st-n { background: var(--lime); color: var(--ink); }
.result-line { font-size: 13px; padding: 3px 0; }
.result-line .ok { color: #3f7a00; font-weight: bold; }
.result-line .ng { color: var(--red); font-weight: bold; }
.toast { position: fixed; right: 18px; bottom: 18px; background: var(--ink);
         color: var(--lime); padding: 12px 16px; font-size: 13px;
         letter-spacing: .05em; display: none; z-index: 60; max-width: 90vw; }
/* ---- overview: network board (KF-CONTROL 風) ---- */
/* BOT 顔にモノクロは掛けない（夜色が状態の手がかり）。灰色は不明だけ */
.bot-wrap { position: relative; display: inline-flex; flex: 0 0 auto; vertical-align: middle; }
.bot-img { display: block; object-fit: contain; }
.bot-unknown { filter: grayscale(1); opacity: .45; }
.state-dot { position: absolute; right: -2px; bottom: -2px; width: 10px; height: 10px;
             border-radius: 50% !important; border: 2px solid var(--ink);
             background: var(--lime); display: flex; align-items: center;
             justify-content: center; font-size: 9px; font-weight: bold; line-height: 1; }
.state-dot.sleep { background: #fff; }
.state-dot.unknown { background: #fff; color: var(--gray); width: 13px; height: 13px; }
.stale-note { background: var(--red); color: #fff; padding: 7px 10px; font-size: 12px; font-weight: bold; }
.ov-nav { position: sticky; top: 0; z-index: 30; display: flex; gap: 8px;
          align-items: center; flex-wrap: wrap; background: var(--ink);
          color: #f2f2f0; padding: 8px 10px; }
.ov-nav .ov-layer { font-size: 11px; letter-spacing: .14em; color: var(--lime);
          font-family: ui-monospace, Consolas, monospace; }
.ov-nav button { background: var(--paper); color: var(--ink); border-color: var(--paper); }
.ov-nav button.on { background: var(--lime); }
.ov-nav .spacer { flex: 1; }
.ov-nav .live { font-size: 10px; letter-spacing: .14em; color: #bdbdb9;
          font-family: ui-monospace, Consolas, monospace; }
.ov-nav .live b { color: var(--lime); }
.headline { display: flex; gap: 10px; flex-wrap: wrap; margin-bottom: 12px; }
.headline .metric { flex: 1; min-width: 120px; }
.headline .metric-num { font-size: 30px; }
.headline .metric.alert { background: var(--red); }
.headline .metric.alert .metric-num { color: #fff; }
.diagram-wrap { overflow-x: auto; }
svg.diagram { display: block; margin: 0 auto; max-width: 100%; height: auto; }
svg.diagram text { font-family: ui-monospace, "SF Mono", Consolas, monospace; }
svg .flow-anim { stroke-dasharray: 7 6; animation: dashflow 1.1s linear infinite; }
@keyframes dashflow { to { stroke-dashoffset: -13; } }
svg .sonar { animation: sonar 2.6s ease-out infinite; transform-origin: center;
             transform-box: fill-box; }
@keyframes sonar { 0% { transform: scale(.55); opacity: .8; }
                   100% { transform: scale(1.5); opacity: 0; } }
svg .node-click, svg .edge-click { cursor: pointer; }
svg .node-click { outline: none; }
svg .node-click .focus-ring { opacity: 0; }
svg .node-click:hover .focus-ring, svg .node-click:focus .focus-ring { opacity: 1; }
.stuck-strip { border: 2px solid var(--ink); margin-top: 12px; }
.stuck-row { display: flex; gap: 10px; align-items: center; padding: 8px 12px;
             border-bottom: 1px solid var(--soft); cursor: pointer; background: var(--paper); }
.stuck-row:hover { background: #fbfbd8; }
.stuck-row:last-child { border-bottom: none; }
.stuck-row .elapsed { margin-left: auto; font-size: 19px; font-weight: bold;
             font-family: ui-monospace, Consolas, monospace; white-space: nowrap; }
.stuck-row .reason { font-size: 12px; color: var(--gray); }
.stuck-clear { padding: 10px 12px; font-weight: bold; letter-spacing: .05em;
             background: var(--lime); }
.chiprow { display: flex; gap: 8px; flex-wrap: wrap; }
.pair-chip { display: inline-flex; gap: 7px; align-items: center; background: var(--paper);
             color: var(--ink); border: 2px solid var(--ink); padding: 5px 9px;
             font-size: 12px; }
.pair-chip:hover { background: var(--lime); }
.pair-chip .cnt { font-family: ui-monospace, Consolas, monospace; font-size: 11px;
             color: var(--gray); }
.pair-chip img, .pair-chip .initial-tile { width: 20px; height: 20px; }
.initial-tile { display: inline-flex; align-items: center; justify-content: center;
             background: var(--ink); color: var(--lime); font-weight: bold;
             font-family: ui-monospace, Consolas, monospace; flex: 0 0 auto; }
.legend { display: flex; gap: 14px; flex-wrap: wrap; font-size: 11px;
          color: var(--gray); margin-top: 10px; letter-spacing: .05em; }
.legend b { color: var(--ink); }
/* ---- channel (Discord 風ドリルダウン) ---- */
.chan-head { display: flex; gap: 10px; align-items: center; flex-wrap: wrap; }
.chan-head img, .chan-head .initial-tile { width: 40px; height: 40px; }
.chan-head .who { font-size: 17px; font-weight: bold; letter-spacing: .03em; }
.working-dot { display: inline-block; width: 9px; height: 9px; background: var(--lime);
             outline: 2px solid var(--ink); animation: blink 1s steps(2) infinite; }
@keyframes blink { 50% { opacity: .15; } }
.chan-filters { display: flex; gap: 8px; margin: 4px 0 2px; }
.chan-filters button.on { background: var(--lime); color: var(--ink); }
.chan { display: flex; flex-direction: column; }
.chan-row { display: flex; gap: 10px; padding: 9px 2px; border-bottom: 1px solid var(--soft); }
.chan-row img, .chan-row .initial-tile { width: 34px; height: 34px; flex: 0 0 auto; }
.chan-row .c-main { min-width: 0; flex: 1; }
.chan-row .c-head { display: flex; gap: 8px; align-items: baseline; flex-wrap: wrap; }
.chan-row .c-name { font-weight: bold; font-size: 14px; }
.chan-row .c-time { font-size: 11px; color: var(--gray);
             font-family: ui-monospace, Consolas, monospace; }
.chan-row .c-body { white-space: pre-wrap; word-break: break-word; font-size: 14px;
             line-height: 1.55; margin-top: 2px; }
.chan-row.new-flash { animation: newflash 1.6s ease-out; }
@keyframes newflash { 0% { background: var(--lime); } 100% { background: transparent; } }
.chan-ins { border: 2px solid var(--ink); border-left: 10px solid var(--ink);
             padding: 9px 12px; margin-top: 3px; background: #fbfbf9; }
.chan-ins.st-in_progress { border-left-color: var(--lime); }
.chan-ins.st-input_required, .chan-ins.st-failed { border-left-color: var(--red); }
.chan-ins.st-done, .chan-ins.st-canceled { border-left-color: #b9b9b3; }
.chan-ins .c-body { margin-top: 4px; }
.chan-ins .c-meta { font-size: 11px; color: var(--gray); margin-top: 5px;
             font-family: ui-monospace, Consolas, monospace; letter-spacing: .05em; }
.tile-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(240px, 1fr)); gap: 10px; }
.tile { border: 2px solid var(--ink); background: var(--paper); padding: 10px 12px;
        cursor: pointer; display: flex; gap: 10px; align-items: center; text-align: left;
        font-size: 13px; width: 100%; }
.tile:hover { background: #fbfbd8; }
.tile img, .tile .initial-tile { width: 34px; height: 34px; }
.tile .t-sub { font-size: 11px; color: var(--gray); }
/* ---- login ---- */
#login { position: fixed; inset: 0; background: var(--bg); z-index: 50;
         display: none; align-items: center; justify-content: center; }
#login .box { background: var(--paper); border: 3px solid var(--ink);
              padding: 26px 28px; width: min(430px, 92vw); }
#login h1 { font-size: 22px; letter-spacing: .08em; margin-bottom: 4px; }
#login h1 b { background: var(--lime); padding: 0 5px; }
#login input { width: 100%; margin: 12px 0; }
#login .err { color: var(--red); font-size: 13px; min-height: 18px; }
@media (max-width: 760px) {
  #app { flex-direction: column; }
  aside { width: 100%; flex: none; height: auto; position: static; }
  nav { display: flex; flex-wrap: wrap; }
  .navbtn { width: auto; border-left: none; border-bottom: 4px solid transparent; }
  .navbtn.active { border-bottom-color: var(--lime); }
  main { padding: 14px; }
  svg.diagram { min-width: 600px; } /* スマホでも顔64px以上、横スクロール */
}
</style></head><body>

<div id="login">
  <div class="box">
    <div class="hazard" style="margin:-26px -28px 16px;"></div>
    <h1>KNOTFIELD <b>//</b> KF-CONTROL</h1>
    <div class="lbl">OWNER CONSOLE — LOGIN</div>
    <p class="note" style="margin-top:10px;">管理専用資格でログインします。参加者トークンでは開けません。トークンはこのタブのセッションにだけ保持され、サーバーへは各リクエストの認証にだけ使われます。</p>
    <input type="password" id="login-token" placeholder="admin credential" autocomplete="off">
    <div class="err" id="login-err"></div>
    <button class="primary" id="login-btn" style="width:100%;">LOGIN</button>
  </div>
</div>

<div id="app" style="display:none;">
  <aside>
    <div class="brand">
      <div class="kf">KNOT<b>FIELD</b></div>
      <div class="lbl" style="color:#9a9a94;">AGENT LINK SYSTEM</div>
      <div id="hub-name">—</div>
    </div>
    <nav id="nav">
      <button class="navbtn" data-screen="overview">OVERVIEW / 概要</button>
      <button class="navbtn" data-screen="agents">AGENTS / 参加者<span class="cnt" id="nav-attention" style="display:none;"></span></button>
      <button class="navbtn" data-screen="traffic">TRAFFIC / 指示と連絡</button>
      <button class="navbtn" data-screen="settings">SETTINGS / 設定</button>
      <button class="navbtn" data-screen="maintenance">MAINTENANCE / メンテ</button>
      <button class="navbtn" data-screen="audit">AUDIT / 監査ログ</button>
    </nav>
    <div class="foot">
      <div id="foot-health">—</div>
      <button class="ghost small" id="reload-btn">RELOAD / 更新</button>
      <button class="ghost small" id="logout-btn">LOGOUT</button>
    </div>
  </aside>
  <main>
    <header class="top">
      <h1 id="screen-title">OVERVIEW</h1>
      <span class="sub" id="screen-sub"></span>
      <span class="spacer"></span>
      <span class="lbl" id="generated-at"></span>
    </header>

    <section class="screen" id="screen-overview"></section>
    <section class="screen" id="screen-agents"></section>
    <section class="screen" id="screen-traffic"></section>
    <section class="screen" id="screen-settings"></section>
    <section class="screen" id="screen-maintenance"></section>
    <section class="screen" id="screen-audit"></section>
  </main>
</div>

<div class="toast" id="toast"></div>

<script>
"use strict";
const $ = (s, el) => (el || document).querySelector(s);
const $$ = (s, el) => Array.from((el || document).querySelectorAll(s));
let TOKEN = sessionStorage.getItem("kfAdminToken") || "";
let STATE = null;
let CURRENT = "overview";
let issuedSecrets = null;  // 発行直後のトークン・スニペット（この画面限り）

function esc(x) {
  return String(x === null || x === undefined ? "" : x)
    .replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
}
/* 動的な role を inline JS へ埋めない。data 属性＋委譲で開く。 */
document.addEventListener("click", e => {
  const el = e.target.closest("[data-action]");
  if (!el) return;
  const d = el.dataset;
  if (d.action === "pair") openPair(d.a, d.b);
  else if (d.action === "person") openPerson(d.role);
  else if (d.action === "revoke") revokeAgent(d.role);
  else if (d.action === "rotate") rotateAgent(d.role);
});
document.addEventListener("keydown", e => {
  const el = e.target.closest && e.target.closest('[data-action="person"]');
  if (el && (e.key === "Enter" || e.key === " ")) {
    e.preventDefault(); openPerson(el.dataset.role);
  }
});
function fmtTs(ts) {
  if (!ts) return "—";
  const d = new Date(ts * 1000);
  return (d.getMonth()+1) + "/" + d.getDate() + " " +
         String(d.getHours()).padStart(2,"0") + ":" + String(d.getMinutes()).padStart(2,"0");
}
function ago(ts, base) {
  if (!ts) return "—";
  const s = Math.max(0, Math.floor((base || Date.now()/1000) - ts));
  if (s < 60) return s + "秒前";
  if (s < 3600) return Math.floor(s/60) + "分前";
  if (s < 86400) return Math.floor(s/3600) + "時間前";
  return Math.floor(s/86400) + "日前";
}
function toast(msg) {
  const t = $("#toast"); t.textContent = msg; t.style.display = "block";
  setTimeout(() => { t.style.display = "none"; }, 3400);
}
async function api(path, opts) {
  opts = opts || {};
  opts.headers = Object.assign({"Authorization": "Bearer " + TOKEN,
                                "Content-Type": "application/json"}, opts.headers || {});
  const res = await fetch(path, opts);
  if (res.status === 401 || res.status === 403) { showLogin("トークンが無効です。再ログインしてください。"); throw new Error("auth"); }
  return res;
}
async function apiJson(path, opts) {
  const res = await api(path, opts);
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || ("HTTP " + res.status));
  return data;
}
function post(path, body) {
  return apiJson(path, {method: "POST", body: JSON.stringify(body || {})});
}

/* ---------- login ---------- */
function showLogin(err) {
  $("#app").style.display = "none";
  $("#login").style.display = "flex";
  $("#login-err").textContent = err || "";
}
async function tryLogin() {
  TOKEN = $("#login-token").value.trim();
  if (!TOKEN) { $("#login-err").textContent = "トークンを入力してください"; return; }
  try {
    await loadState();
    sessionStorage.setItem("kfAdminToken", TOKEN);
    $("#login").style.display = "none";
    $("#app").style.display = "flex";
    go("overview");
  } catch (e) {
    $("#login-err").textContent = "ログインできませんでした（管理専用資格が必要です）";
  }
}
$("#login-btn").addEventListener("click", tryLogin);
$("#login-token").addEventListener("keydown", e => { if (e.key === "Enter") tryLogin(); });
$("#logout-btn").addEventListener("click", () => {
  sessionStorage.removeItem("kfAdminToken"); TOKEN = ""; issuedSecrets = null;
  location.reload();
});
$("#reload-btn").addEventListener("click", () => loadState().then(() => toast("更新しました")));

/* ---------- navigation ---------- */
const TITLES = { overview: ["OVERVIEW", "概要 — 判断待ちと全体の様子"],
  agents: ["AGENTS", "参加者 — 登録・失効・接続スニペット"],
  traffic: ["TRAFFIC", "指示と連絡 — 状態と本文"],
  settings: ["SETTINGS", "設定 — 初回セットアップと参照値"],
  maintenance: ["MAINTENANCE", "メンテナンス — 検査・バックアップ・掃除"],
  audit: ["AUDIT", "監査ログ — 誰が何をしたか（追記のみ）"] };
function go(screen) {
  CURRENT = screen;
  $$(".navbtn").forEach(b => b.classList.toggle("active", b.dataset.screen === screen));
  $$("section.screen").forEach(s => s.classList.toggle("active", s.id === "screen-" + screen));
  $("#screen-title").textContent = TITLES[screen][0];
  $("#screen-sub").textContent = TITLES[screen][1];
  if (screen !== "agents") issuedSecrets = null;
  render();
}
$$(".navbtn").forEach(b => b.addEventListener("click", () => go(b.dataset.screen)));

/* ---------- data ---------- */
async function loadState() {
  STATE = await apiJson("/admin/api/state");
  seedKnown();
  render();
}
function latestSession(agent) {
  const ss = agent.sessions || [];
  if (!ss.length) return null;
  return ss.reduce((a, b) => (a.last_heartbeat > b.last_heartbeat ? a : b));
}
const STATE_JA = { issued: "発出", acked: "受領", in_progress: "着手中",
                   done: "完了", failed: "失敗", canceled: "取消",
                   input_required: "判断待ち" };
function stateTag(st) {
  if (st === "done") return '<span class="tag tag-soft">完了</span>';
  if (st === "failed" || st === "input_required") return '<span class="tag tag-red">' + STATE_JA[st] + '</span>';
  if (st === "in_progress") return '<span class="tag tag-lime">着手中</span>';
  return '<span class="tag">' + (STATE_JA[st] || st) + '</span>';
}

function render() {
  if (!STATE) return;
  const s = STATE, ov = s.overview;
  $("#hub-name").textContent = s.settings.hub_name || "KNOTFIELD";
  $("#generated-at").textContent = "SNAPSHOT " + fmtTs(ov.generated_at) + (isStale(ov) ? " / STALE" : "");
  const att = ov.attention;
  const nAtt = att.failed_instructions.length +
               (att.input_required_instructions || []).length +
               att.stale_queued_messages.length;
  const badge = $("#nav-attention");
  badge.style.display = nAtt ? "" : "none";
  badge.textContent = nAtt || "";
  $("#foot-health").textContent =
    (s.health.db_ok ? "DB OK" : "DB DEGRADED") +
    " / AGENTS " + s.health.agents + " / SESSIONS " + s.health.sessions;
  renderOverview(); renderAgents(); renderTraffic();
  renderSettings(); renderMaintenance(); renderAudit();
}

/* ---------- overview: network board + drill-down ---------- */
const DISPLAY = {};
const ICON_VERSION = "1";
const ICON_ROLES = {};
const STALL_SEC = 30 * 60;
const OPEN_STATES = ["issued", "acked", "in_progress", "input_required"];
const KIND_JA = { judge: "判断待ち", failed: "失敗", stalled: "停滞", stale: "滞留" };
let OV_VIEW = { kind: "root" };   // root | pair | person | stuck | channels
let OV_FILTER = "all";            // all | ins | msg（チャンネル内の絞り込み）
let OV_STICK = true;              // チャンネルで一番下に追随するか
let OV_SEEDED = false;
const OV_KNOWN = { msg: new Set(), ins: new Set() };
const NUM_ANIM = {};

function shortName(role) {
  const d = DISPLAY[role];
  if (!d) return role;
  const parts = d.split(" / ");
  return parts.length > 1 ? parts[1] : d;
}
function fmtDur(sec) {
  sec = Math.max(0, Math.floor(sec));
  if (sec < 60) return sec + "秒";
  if (sec < 3600) return Math.floor(sec / 60) + "分";
  if (sec < 86400) return (sec / 3600).toFixed(1) + "時間";
  return Math.floor(sec / 86400) + "日";
}
/* ----- BOT 判定（kf_core/contact.py と同じ契約。接続証明ではなく
   「最後に本人がハブへ触れてから30分以内か」） ----- */
const AWAKE_WITHIN = 1800, STALE_AFTER = 600;
const CONTACT_JA = { awake: "起きてる", sleep: "寝てる", unknown: "不明" };
function isStale(ov) {
  return !ov || ov.generated_at === null || ov.generated_at === undefined ||
    Math.floor(Date.now() / 1000) - Math.floor(ov.generated_at) > STALE_AFTER;
}
function contactState(agent, ov) {
  ov = ov || (STATE && STATE.overview);
  if (!agent || !ov || ov.generated_at === null || ov.generated_at === undefined ||
      isStale(ov) || agent.last_contact_at === null ||
      agent.last_contact_at === undefined) return "unknown";
  const age = Math.floor(ov.generated_at) - Math.floor(agent.last_contact_at);
  if (age < -60) return "unknown";
  return Math.max(0, age) <= AWAKE_WITHIN ? "awake" : "sleep";
}
function contactText(agent, ov) {
  ov = ov || (STATE && STATE.overview);
  if (!agent || agent.last_contact_at === null ||
      agent.last_contact_at === undefined) return "最終接触 記録なし";
  if (!ov || ov.generated_at === null || ov.generated_at === undefined)
    return "最終接触 " + fmtTs(agent.last_contact_at);
  const age = Math.floor(ov.generated_at) - Math.floor(agent.last_contact_at);
  if (age < -60) return "最終接触 時刻異常（" + fmtTs(agent.last_contact_at) + "）";
  return "最終接触 " + fmtDur(Math.max(0, age)) + "前";
}
function contactTag(agent, ov) {
  const st = contactState(agent, ov);
  return '<span class="tag ' + (st === "awake" ? "tag-lime" : st === "sleep" ? "tag-gray" : "tag-soft") +
    '">' + CONTACT_JA[st] + '</span>';
}
function agentOf(role, ov) {
  ov = ov || (STATE && STATE.overview);
  return ov ? ov.agents.find(a => a.role === role) : null;
}
function botIconError(img) {
  img.style.display = "none";
  const fb = img.nextElementSibling; if (fb) fb.style.display = "inline-flex";
  const dot = img.parentElement.querySelector(".state-dot");
  if (dot) { dot.className = "state-dot unknown"; dot.textContent = "?"; }
}
function iconImg(role, size) {
  const agent = agentOf(role), st = contactState(agent);
  const label = shortName(role || "?") + "、" + CONTACT_JA[st] + "、" + contactText(agent);
  const dot = '<span class="state-dot ' + st + '" aria-hidden="true">' +
    (st === "unknown" ? "?" : "") + '</span>';
  const initial = '<span class="initial-tile" style="display:none;width:' + size +
    'px;height:' + size + 'px;font-size:' + Math.max(10, Math.round(size * 0.5)) +
    'px;">' + esc((shortName(role || "?") || "?").slice(0, 1)) + '</span>';
  if (!ICON_ROLES[role]) {
    return '<span class="bot-wrap" role="img" aria-label="' + esc(label) +
      '" title="' + esc(label) + '">' +
      initial.replace("display:none;", "display:inline-flex;") + dot + '</span>';
  }
  const face = st === "sleep" ? "sleep" : "awake";
  return '<span class="bot-wrap" role="img" aria-label="' + esc(label) +
    '" title="' + esc(label) + '"><img class="bot-img' +
    (st === "unknown" ? " bot-unknown" : "") + '" src="/admin/icon/' + esc(role) +
    '/' + face + '?v=' + ICON_VERSION + '" alt="" width="' + size + '" height="' + size +
    '" style="width:' + size + 'px;height:' + size + 'px;" onerror="botIconError(this)">' +
    initial + dot + '</span>';
}
function seedKnown() {
  if (OV_SEEDED || !STATE) return;
  STATE.overview.messages.forEach(m => OV_KNOWN.msg.add(m.id));
  STATE.overview.instructions.forEach(i => OV_KNOWN.ins.add(i.id));
  OV_SEEDED = true;
}
function animateNum(id, target) {
  const el = document.getElementById(id);
  if (!el) return;
  if (NUM_ANIM[id]) cancelAnimationFrame(NUM_ANIM[id].raf);
  const from = NUM_ANIM[id] ? NUM_ANIM[id].val : 0;
  const start = performance.now();
  const step = now => {
    const k = Math.min(1, (now - start) / 600);
    const e = 1 - Math.pow(1 - k, 3);
    const v = Math.round(from + (target - from) * e);
    el.textContent = v;
    NUM_ANIM[id] = { raf: 0, val: v };
    if (k < 1) NUM_ANIM[id].raf = requestAnimationFrame(step);
  };
  NUM_ANIM[id] = { raf: requestAnimationFrame(step), val: from };
}

/* ----- 詰まり判定（KF-CONTROL スペース版 computeStuck の移植） ----- */
function computeStuck(ov, now) {
  const byId = new Map();
  ov.instructions.forEach(i => byId.set(i.id, i));
  (ov.attention.input_required_instructions || []).forEach(i => byId.set(i.id, i));
  (ov.attention.failed_instructions || []).forEach(i => byId.set(i.id, i));
  const isSleeping = role => contactState(agentOf(role, ov), ov) === "sleep";
  const out = [];
  byId.forEach(i => {
    let kind = null, reason = "";
    if (i.state === "input_required") {
      kind = "judge"; reason = "判断待ち — 本人の判断がないと進めない";
    } else if (i.state === "failed") {
      kind = "failed"; reason = "失敗 — 受け手の対応待ち";
    } else if (OPEN_STATES.includes(i.state) && i.updated_at &&
               now - i.updated_at >= STALL_SEC) {
      kind = "stalled";
      reason = i.state === "issued" ? "発出のまま、受領されていない"
        : i.state === "acked" ? "受領のまま、着手されていない"
        : "着手中のまま、動きがない";
    }
    if (kind) {
      out.push({ kind: kind, id: i.id, from: i.issuer_role, to: i.assignee_role,
        state: i.state, reason: reason, body: i.body || "",
        since: i.updated_at || i.created_at || now,
        sleeping: isSleeping(i.assignee_role), ins: i });
    }
  });
  (ov.attention.stale_queued_messages || []).forEach(m => {
    out.push({ kind: "stale", id: m.id, from: m.from_role, to: m.to_role,
      state: null, reason: "連絡が2時間以上 queued のまま未達", body: "",
      since: m.created_at, sleeping: isSleeping(m.to_role), msg: m });
  });
  out.sort((a, b) => a.since - b.since);  // 止まって長い順
  return out;
}

/* ----- ペア集計 ----- */
function pairKey(a, b) { return [a, b].sort().join("\u0001"); }
function collectPairs(ov) {
  const pairs = new Map();
  const get = (a, b) => {
    const k = pairKey(a, b);
    if (!pairs.has(k)) pairs.set(k, { a: [a, b].sort()[0], b: [a, b].sort()[1],
      ins: 0, msg: 0 });
    return pairs.get(k);
  };
  ov.instructions.forEach(i => { get(i.issuer_role, i.assignee_role).ins++; });
  ov.messages.forEach(m => { if (m.to_role) get(m.from_role, m.to_role).msg++; });
  return Array.from(pairs.values()).sort((x, y) => (y.ins + y.msg) - (x.ins + x.msg));
}

/* ----- レイヤー遷移 ----- */
function openPair(a, b) {
  OV_VIEW = { kind: "pair", a: a, b: b }; OV_FILTER = "all"; OV_STICK = true;
  renderOverview(); window.scrollTo(0, 0);
}
function openPerson(role) {
  OV_VIEW = { kind: "person", role: role }; OV_FILTER = "all"; OV_STICK = true;
  renderOverview(); window.scrollTo(0, 0);
}
function openStuck() { OV_VIEW = { kind: "stuck" }; renderOverview(); window.scrollTo(0, 0); }
function openChannels() { OV_VIEW = { kind: "channels" }; renderOverview(); window.scrollTo(0, 0); }
function backToRoot() { OV_VIEW = { kind: "root" }; renderOverview(); window.scrollTo(0, 0); }
function setChanFilter(f) { OV_FILTER = f; OV_STICK = true; renderOverview(); }

function ovNavHtml(stuckCount) {
  const v = OV_VIEW;
  const layer = v.kind === "root" ? "LAYER 1 / 全体図"
    : v.kind === "pair" ? "LAYER 2 / " + shortName(v.a) + " ⇄ " + shortName(v.b) + " のやり取り"
    : v.kind === "person" ? "LAYER 2 / " + shortName(v.role) + " のやり取り"
    : v.kind === "stuck" ? "LAYER 2 / 詰まりの詳細"
    : "LAYER 2 / チャンネル一覧";
  const btn = (fn, label, on) =>
    '<button class="' + (on ? "on" : "ghost") + '" onclick="' + fn + '">' + label + '</button>';
  return '<div class="ov-nav">' +
    (v.kind !== "root" ? '<button class="primary" onclick="backToRoot()">← 全体図に戻る</button>' : "") +
    '<span class="ov-layer">' + esc(layer) + '</span><span class="spacer"></span>' +
    btn("backToRoot()", "全体図", v.kind === "root") +
    btn("openChannels()", "チャンネル", v.kind === "channels" || v.kind === "pair" || v.kind === "person") +
    btn("openStuck()", "詰まり " + stuckCount, v.kind === "stuck") +
    (isStale(STATE.overview) ? '<span class="live"><b>STALE</b> ' + fmtTs(STATE.overview.generated_at) + '</span>' : '') +
    '<span class="live">AUTO <b>15s</b></span></div>';
}

/* ----- 全体図（SVG） ----- */
const STATE_COLOR = { input_required: "#d43a2f", failed: "#d43a2f",
  in_progress: "#141414", acked: "#6d6d66", issued: "#6d6d66",
  done: "#b9b9b3", canceled: "#b9b9b3" };
const STATE_RANK = { input_required: 0, failed: 0, in_progress: 1,
  acked: 2, issued: 2, done: 3, canceled: 3 };

function buildDiagram(ov, stuck, now) {
  const roleSet = new Map();
  ov.agents.forEach(a => roleSet.set(a.role, a));
  // 全体図は登録参加者だけ（旧別名・probe 等の履歴ロールを顔にしない）
  const roles = Array.from(roleSet.keys()).sort();  // 状態で並べ替えない（位置固定）
  if (!roles.length) return '<p class="note">参加者がまだいません。</p>';
  const center = roles.includes(STATE.coordinator_role) ? STATE.coordinator_role : roles[0];
  const others = roles.filter(r => r !== center);
  const W = 720, H = 570, cx = W / 2, cy = H / 2 - 4;
  const pos = {}; pos[center] = { x: cx, y: cy };
  others.forEach((r, i) => {
    const ang = -Math.PI / 2 + i * 2 * Math.PI / Math.max(others.length, 1);
    pos[r] = { x: cx + 256 * Math.cos(ang), y: cy + 196 * Math.sin(ang) };
  });

  // ノード統計
  const stats = {};
  roles.forEach(r => stats[r] = { sent: 0, recv: 0, open: 0, attn: 0, last: 0 });
  ov.instructions.forEach(i => {
    if (stats[i.issuer_role]) { stats[i.issuer_role].sent++; stats[i.issuer_role].last = Math.max(stats[i.issuer_role].last, i.updated_at || 0); }
    if (stats[i.assignee_role]) { stats[i.assignee_role].recv++; stats[i.assignee_role].last = Math.max(stats[i.assignee_role].last, i.updated_at || 0); }
    if (stats[i.assignee_role] && OPEN_STATES.includes(i.state)) stats[i.assignee_role].open++;
  });
  stuck.forEach(s => { if (s.to && stats[s.to]) stats[s.to].attn++; });
  ov.messages.forEach(m => { if (stats[m.from_role]) stats[m.from_role].last = Math.max(stats[m.from_role].last, m.created_at || 0); });

  // 方向つきエッジ集計
  const edges = new Map();
  ov.instructions.forEach(i => {
    const k = i.issuer_role + "\u0001" + i.assignee_role;
    if (!edges.has(k)) edges.set(k, { from: i.issuer_role, to: i.assignee_role,
      total: 0, byState: {}, open: [] });
    const e = edges.get(k);
    e.total++; e.byState[i.state] = (e.byState[i.state] || 0) + 1;
    if (OPEN_STATES.includes(i.state)) e.open.push(i);
  });

  let defs = '<defs>' +
    ["#141414", "#d43a2f", "#6d6d66", "#b9b9b3"].map((c, i) =>
      '<marker id="arr' + i + '" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="3.2" markerHeight="3.2" orient="auto-start-reverse">' +
      '<path d="M 0 0 L 10 5 L 0 10 z" fill="' + c + '"/></marker>').join("") + '</defs>';
  const colorIdx = c => ["#141414", "#d43a2f", "#6d6d66", "#b9b9b3"].indexOf(c);

  let edgeSvg = "";
  edges.forEach(e => {
    const p = pos[e.from], q = pos[e.to];
    if (!p || !q || e.from === e.to) return;
    // 枠が無いので、線が透過顔を横切らないよう顔の手前で止める
    const rad = r => r === center ? 64 : 56;
    const trim = (a, b, dist) => { const len = Math.hypot(b.x-a.x, b.y-a.y) || 1;
      return { x: a.x + (b.x-a.x) * dist / len, y: a.y + (b.y-a.y) * dist / len }; };
    let worst = "done";
    Object.keys(e.byState).forEach(s => { if (STATE_RANK[s] < STATE_RANK[worst]) worst = s; });
    const color = STATE_COLOR[worst];
    let d;
    if (e.from === center || e.to === center) {
      const a = trim(p, q, rad(e.from)), b = trim(q, p, rad(e.to));
      d = "M " + a.x + " " + a.y + " L " + b.x + " " + b.y;
    } else {
      const mx = (p.x + q.x) / 2, my = (p.y + q.y) / 2;
      let dx = mx - cx, dy = my - cy; const len = Math.hypot(dx, dy) || 1;
      const c = { x: mx + dx / len * 36, y: my + dy / len * 36 };
      const a = trim(p, c, rad(e.from)), b = trim(q, c, rad(e.to));
      d = "M " + a.x + " " + a.y + " Q " + c.x + " " + c.y + " " + b.x + " " + b.y;
    }
    const wdt = 1.6 + Math.min(4, e.total * 0.7);
    edgeSvg += '<path d="' + d + '" fill="none" stroke="' + color + '" stroke-width="' +
      wdt + '"' + (e.open.length ? ' class="flow-anim"' : '') +
      ' marker-end="url(#arr' + colorIdx(color) + ')"/>';
    // パルス（進行中の件数だけ、最も緊急な open 状態の色と速さ）
    if (e.open.length) {
      let uState = e.open[0].state;
      e.open.forEach(i => { if (STATE_RANK[i.state] < STATE_RANK[uState]) uState = i.state; });
      const pcol = STATE_COLOR[uState];
      const dur = (uState === "input_required" || uState === "failed") ? 1.5
        : uState === "in_progress" ? 2.4 : 3.2;
      const n = Math.min(e.open.length, 3);
      const pid = "ep" + Math.abs((e.from + ">" + e.to).split("").reduce((a, c) => a * 31 + c.charCodeAt(0) | 0, 7));
      edgeSvg += '<path id="' + pid + '" d="' + d + '" fill="none" stroke="none"/>';
      for (let i = 0; i < n; i++) {
        edgeSvg += '<circle r="4.5" fill="' + pcol + '" stroke="#fff" stroke-width="1.2">' +
          '<animateMotion dur="' + dur + 's" begin="' + (i * dur / n).toFixed(2) +
          's" repeatCount="indefinite"><mpath href="#' + pid + '"/></animateMotion></circle>';
      }
    }
    // 件数・内訳は全体図に出さない。線自体がペアへの入口
    edgeSvg += '<g class="edge-click" data-action="pair" data-a="' + esc(e.from) + '" data-b="' + esc(e.to) + '">' +
      '<title>' + esc(shortName(e.from)) + ' → ' + esc(shortName(e.to)) + '</title>' +
      '<path d="' + d + '" fill="none" stroke="rgba(0,0,0,0)" stroke-width="20"/></g>';
  });

  let nodeSvg = "";
  roles.forEach(r => {
    const p = pos[r], a = roleSet.get(r), st = stats[r];
    const size = r === center ? 120 : 104;  // 枠・名前を外した分、顔を大きく
    const x = p.x - size / 2, y = p.y - size / 2;
    const cst = contactState(a, ov);
    const label = shortName(r) + "、" + CONTACT_JA[cst] + "、" + contactText(a, ov) +
      (st.attn ? "、要対応" + st.attn + "件" : "");
    let g = '<g class="node-click" tabindex="0" role="button" aria-label="' + esc(label) +
      '" data-action="person" data-role="' + esc(r) + '"><title>' + esc(label) + '</title>';
    g += '<circle class="focus-ring" cx="' + p.x + '" cy="' + p.y + '" r="' +
      (size / 2 + 3) + '" fill="none" stroke="#141414" stroke-width="2" stroke-dasharray="4 5"/>';
    const fbId = "bot-fb-" + r.replace(/[^a-z0-9_-]/gi, "-");
    const fallback = '<g id="' + fbId + '"' + (ICON_ROLES[r] ? ' style="display:none;"' : '') + '>' +
      '<circle cx="' + p.x + '" cy="' + p.y + '" r="' + (size * 0.36) + '" fill="#e4e4e0"/>' +
      '<text x="' + p.x + '" y="' + (p.y + size * 0.13) + '" text-anchor="middle" font-size="' +
      (size * 0.36) + '" font-weight="bold" fill="#6d6d66">' +
      esc((shortName(r) || "?").slice(0, 1)) + '</text>' +
      '<text x="' + (p.x + size * 0.3) + '" y="' + (p.y - size * 0.24) +
      '" text-anchor="middle" font-size="18" font-weight="bold" fill="#6d6d66">?</text></g>';
    if (ICON_ROLES[r]) {
      g += '<image href="/admin/icon/' + esc(r) + '/' + (cst === "sleep" ? "sleep" : "awake") +
        '?v=' + ICON_VERSION + '" x="' + x + '" y="' + y + '" width="' + size +
        '" height="' + size + '"' +
        (cst === "unknown" ? ' style="filter:grayscale(1);opacity:.45;"' : '') +
        ' onerror="this.style.display=\'none\';document.getElementById(\'' + fbId +
        '\').style.display=\'block\';"/>' + fallback;
    } else g += fallback;
    if (cst === "unknown" && ICON_ROLES[r]) {
      g += '<circle cx="' + (x + size - 10) + '" cy="' + (y + 10) +
        '" r="10" fill="#ffffff" stroke="#6d6d66" stroke-width="2"/>' +
        '<text x="' + (x + size - 10) + '" y="' + (y + 15) +
        '" text-anchor="middle" font-size="14" font-weight="bold" fill="#6d6d66">?</text>';
    }
    if (st.attn) {  // 右下だけ。寝顔右上の Z を隠さない
      const bw = st.attn > 9 ? 29 : 21;
      g += '<rect x="' + (x + size - bw - 2) + '" y="' + (y + size - 23) +
        '" width="' + bw + '" height="21" fill="#d43a2f" stroke="#ffffff" stroke-width="2"/>' +
        '<text x="' + (x + size - bw / 2 - 2) + '" y="' + (y + size - 7.5) +
        '" text-anchor="middle" font-size="13" font-weight="bold" fill="#fff">' + st.attn + '</text>';
    }
    g += '</g>';
    nodeSvg += g;
  });

  return '<svg class="diagram" viewBox="0 0 ' + W + " " + H + '" role="group" aria-label="全体図">' +
    defs + edgeSvg + nodeSvg + '</svg>';
}

/* ----- チャンネル（Discord 風） ----- */
function channelEntries(ov, pred) {
  const entries = [];
  ov.instructions.filter(pred.ins).forEach(i => entries.push(
    { kind: "ins", id: i.id, at: i.created_at || i.updated_at || 0, ins: i }));
  ov.messages.filter(pred.msg).forEach(m => entries.push(
    { kind: "msg", id: m.id, at: m.created_at || 0, msg: m }));
  entries.sort((a, b) => (a.at - b.at) || (a.kind === b.kind ? a.id - b.id : a.kind === "ins" ? -1 : 1));
  return entries;
}
function chanRowHtml(e, now) {
  if (e.kind === "msg") {
    const m = e.msg;
    const fresh = OV_SEEDED && !OV_KNOWN.msg.has(m.id);
    return '<div class="chan-row' + (fresh ? " new-flash" : "") + '">' + iconImg(m.from_role, 34) +
      '<div class="c-main"><div class="c-head"><span class="c-name">' + esc(shortName(m.from_role)) +
      '</span><span class="c-time">' + fmtTs(m.created_at) + '</span>' +
      '<span class="msg-status">' + esc(m.status) + '</span></div>' +
      '<div class="c-body">' + esc(m.body) + '</div></div></div>';
  }
  const i = e.ins;
  const fresh = OV_SEEDED && !OV_KNOWN.ins.has(i.id);
  const open = OPEN_STATES.includes(i.state);
  return '<div class="chan-row' + (fresh ? " new-flash" : "") + '">' + iconImg(i.issuer_role, 34) +
    '<div class="c-main"><div class="c-head"><span class="c-name">' + esc(shortName(i.issuer_role)) +
    '</span><span style="color:var(--gray);">→</span><span class="c-name">' + esc(shortName(i.assignee_role)) +
    '</span><span class="c-time">' + fmtTs(i.created_at || i.updated_at) + '</span></div>' +
    '<div class="chan-ins st-' + esc(i.state) + '"><div class="c-head"><span class="tag">指示 #' +
    i.id + '</span>' + stateTag(i.state) +
    (i.claimed_by_role ? '<span class="tag tag-soft">CLAIM: ' + esc(i.claimed_by_role) + '</span>' : "") +
    '</div><div class="c-body">' + esc(i.body) + '</div>' +
    '<div class="c-meta">発出 ' + fmtTs(i.created_at) + " · 更新 " + fmtTs(i.updated_at) +
    (open ? ' · この状態で <span data-since="' + i.updated_at + '">' + fmtDur(now - i.updated_at) + '</span>' : "") +
    ' · ORIGIN ' + esc(i.origin || "—") + '</div></div></div></div>';
}
function chanFiltersHtml() {
  const f = (v, label) => '<button class="small ' + (OV_FILTER === v ? "on primary" : "ghost") +
    '" onclick="setChanFilter(\'' + v + '\')">' + label + '</button>';
  return '<div class="chan-filters">' + f("all", "すべて") + f("ins", "指示") + f("msg", "連絡") + '</div>';
}
function renderChannelInto(el, ov, stuck, now) {
  const v = OV_VIEW;
  let pred, headHtml = "", entries;
  if (v.kind === "pair") {
    pred = { ins: i => pairKey(i.issuer_role, i.assignee_role) === pairKey(v.a, v.b),
             msg: m => m.to_role && pairKey(m.from_role, m.to_role) === pairKey(v.a, v.b) };
    const working = ov.instructions.some(i =>
      pairKey(i.issuer_role, i.assignee_role) === pairKey(v.a, v.b) && i.state === "in_progress");
    headHtml = '<div class="chan-head">' + iconImg(v.a, 40) +
      '<span class="who">' + esc(shortName(v.a)) + '</span><span style="color:var(--gray);">⇄</span>' +
      iconImg(v.b, 40) + '<span class="who">' + esc(shortName(v.b)) + '</span>' +
      (working ? '<span class="note"><span class="working-dot"></span> 作業中…</span>' : "") + '</div>';
  } else {
    const r = v.role;
    pred = { ins: i => i.issuer_role === r || i.assignee_role === r,
             msg: m => m.from_role === r || m.to_role === r };
    const a = ov.agents.find(x => x.role === r);
    const latest = a ? latestSession(a) : null;
    headHtml = '<div class="chan-head">' + iconImg(r, 40) +
      '<span class="who">' + esc(shortName(r)) + '</span>' +
      (a ? contactTag(a, ov) : '<span class="tag tag-soft">未登録</span>') + '</div>' +
      (a ? '<div class="kv" style="margin-top:8px;">MACHINE <b>' + esc(latest ? (latest.machine || "—") : "—") +
        '</b></div><div class="kv">最終接触 <b>' + esc(contactText(a, ov).replace("最終接触 ", "")) +
        (a.last_contact_at ? "（" + fmtTs(a.last_contact_at) + "）" : "") +
        '</b></div><div class="kv">SKILLS <b>' + esc(a.skills || "—") + '</b></div>' : "");
  }
  entries = channelEntries(ov, pred)
    .filter(e => OV_FILTER === "all" || e.kind === OV_FILTER);
  const rows = entries.length
    ? entries.map(e => chanRowHtml(e, now)).join("")
    : '<p class="note" style="padding:10px 2px;">まだやり取りがありません。</p>';
  el.innerHTML = '<div class="panel"><h2><span class="n">02</span>CHANNEL / やり取り</h2>' +
    headHtml + chanFiltersHtml() + '<div class="chan">' + rows + '</div></div>';
  // 表示した分は「既読」扱いにして NEW フラッシュを次回から消す
  entries.forEach(e => { if (e.kind === "msg") OV_KNOWN.msg.add(e.id); else OV_KNOWN.ins.add(e.id); });
  requestAnimationFrame(() => { if (OV_STICK) window.scrollTo(0, document.body.scrollHeight); });
}

/* ----- 概要ルート ----- */
function stuckRowHtml(s, now) {
  return '<div class="stuck-row" data-action="pair" data-a="' + esc(s.from || "") + '" data-b="' + esc(s.to || "") + '">' +
    '<span class="tag tag-red">' + KIND_JA[s.kind] + '</span>' +
    iconImg(s.from, 26) + '<b>' + esc(shortName(s.from || "?")) + '</b>' +
    '<span style="color:var(--gray);">→</span>' + iconImg(s.to, 26) + '<b>' + esc(shortName(s.to || "?")) + '</b>' +
    '<span class="reason">' + esc(s.reason) + (s.sleeping ? "（受け手は寝てる＝最終接触30分超）" : "") + '</span>' +
    '<span class="elapsed" data-since="' + s.since + '">' + fmtDur(now - s.since) + '</span></div>';
}
function renderOverview() {
  const ov = STATE.overview, att = ov.attention, now = Math.floor(Date.now() / 1000);
  const stuck = computeStuck(ov, now);
  let wizardBanner = "";
  if (!STATE.settings.setup_complete) {
    wizardBanner = '<div class="panel"><div class="hazard" style="margin:-14px -16px 12px;"></div>' +
      '<b>初期設定がまだ終わっていません。</b> <span class="note">ハブの名前と参加者の登録は「設定」画面のウィザードから。</span> ' +
      '<button class="primary small" onclick="go(\'settings\')">SETUP / 設定へ</button></div>';
  }
  const nav = ovNavHtml(stuck.length);
  const el = $("#screen-overview");

  if (OV_VIEW.kind === "pair" || OV_VIEW.kind === "person") {
    el.innerHTML = nav + wizardBanner + '<div id="ov-chan"></div>';
    renderChannelInto($("#ov-chan"), ov, stuck, now);
    return;
  }
  if (OV_VIEW.kind === "stuck") {
    const rows = stuck.length ? stuck.map(s => stuckRowHtml(s, now)).join("")
      : '<div class="stuck-clear">ALL CLEAR — 詰まりはありません</div>';
    el.innerHTML = nav + wizardBanner +
      '<div class="panel"><h2><span class="n">02</span>STUCK / いま詰まっている（長い順）</h2>' +
      '<div class="stuck-strip" style="margin-top:0;">' + rows + '</div>' +
      '<p class="note" style="margin-top:8px;">行を押すと、その2人のチャンネルが開きます。経過時間は1秒ごとに進みます。</p></div>';
    return;
  }
  if (OV_VIEW.kind === "channels") {
    const pairs = collectPairs(ov);
    const tiles = pairs.map(p =>
      '<button class="tile" data-action="pair" data-a="' + esc(p.a) + '" data-b="' + esc(p.b) + '">' +
      iconImg(p.a, 34) + '<span>→</span>' + iconImg(p.b, 34) +
      '<span><b>' + esc(shortName(p.a)) + " ⇄ " + esc(shortName(p.b)) + '</b><br>' +
      '<span class="t-sub">指示 ' + p.ins + " 件 · 連絡 " + p.msg + ' 件</span></span></button>').join("");
    const persons = ov.agents.map(a =>
      '<button class="tile" data-action="person" data-role="' + esc(a.role) + '">' + iconImg(a.role, 34) +
      '<span><b>' + esc(shortName(a.role)) + '</b> ' + contactTag(a, ov) + '<br>' +
      '<span class="t-sub">この人の全やり取り</span></span></button>').join("");
    el.innerHTML = nav + wizardBanner +
      '<div class="panel"><h2><span class="n">02</span>CHANNELS / ペアのチャンネル</h2>' +
      '<div class="tile-grid">' + (tiles || '<p class="note">まだペアのやり取りがありません。</p>') + '</div></div>' +
      '<div class="panel"><h2><span class="n">03</span>PEOPLE / 人ごとのチャンネル</h2>' +
      '<div class="tile-grid">' + persons + '</div></div>';
    return;
  }

  /* --- root: 全体図が主役 --- */
  const openCount = ov.instructions.filter(i => OPEN_STATES.includes(i.state)).length;
  const headline =
    '<div class="headline">' +
    '<div class="metric"><div class="metric-num" id="hn-total">0</div><div class="metric-label">指示 INSTRUCTIONS</div></div>' +
    '<div class="metric"><div class="metric-num" id="hn-open">0</div><div class="metric-label">進行中 IN FLIGHT</div></div>' +
    '<div class="metric' + (stuck.length ? " alert" : "") + '"><div class="metric-num" id="hn-stuck">0</div><div class="metric-label">詰まり STUCK</div></div>' +
    '<div class="metric"><div class="metric-num" id="hn-agents">0</div><div class="metric-label">参加者 AGENTS</div></div></div>';

  const stuckTop = stuck.slice(0, 3);
  const stuckStrip = stuck.length
    ? '<div class="stuck-strip">' + stuckTop.map(s => stuckRowHtml(s, now)).join("") + '</div>' +
      (stuck.length > 3 ? '<div style="margin-top:8px;"><button class="ghost small" onclick="openStuck()">詰まりを全部見る（' + stuck.length + ' 件）</button></div>' : "")
    : '<div class="stuck-strip"><div class="stuck-clear">ALL CLEAR — 判断待ち・失敗・停滞・滞留はありません</div></div>';

  const chips = collectPairs(ov).map(p =>
    '<button class="pair-chip" data-action="pair" data-a="' + esc(p.a) + '" data-b="' + esc(p.b) + '">' +
    iconImg(p.a, 20) + '<span>→</span>' + iconImg(p.b, 20) +
    '<span>' + esc(shortName(p.a)) + " ⇄ " + esc(shortName(p.b)) + '</span>' +
    '<span class="cnt">指示' + p.ins + " · 連絡" + p.msg + '</span></button>').join("");

  let attHtml = "";
  (att.input_required_instructions || []).forEach(i => {
    attHtml += '<div class="att-item"><span class="tag tag-red">JUDGE</span> 指示 #' + i.id +
      " " + esc(i.issuer_role) + " → " + esc(i.assignee_role) + ": " + esc((i.body || "").slice(0, 80)) + "（入力待ち）</div>";
  });
  att.failed_instructions.forEach(i => {
    attHtml += '<div class="att-item"><span class="tag tag-red">FAILED</span> 指示 #' + i.id +
      " " + esc(i.issuer_role) + " → " + esc(i.assignee_role) + ": " + esc((i.body || "").slice(0, 80)) + "</div>";
  });
  att.stale_queued_messages.forEach(m => {
    attHtml += '<div class="att-item"><span class="tag tag-red">STALE</span> 連絡 #' + m.id +
      " " + esc(m.from_role) + " → " + esc(m.to_role) + "（" + ago(m.created_at) + "から未達）</div>";
  });
  if (!attHtml) attHtml = '<div class="clear">ALL CLEAR — 判断待ち・失敗・滞留はありません</div>';

  const cards = ov.agents.map(a => {
    const latest = latestSession(a);
    return '<div class="card"><div class="head"><span class="role">' + iconImg(a.role, 36) +
      ' ' + esc(shortName(a.role)) + '</span>' + contactTag(a, ov) + '</div>' +
      '<div class="kv">ROLE <b>' + esc(a.role) + '</b></div>' +
      '<div class="kv">MACHINE <b>' + esc(latest ? (latest.machine || "—") : "—") + '</b></div>' +
      '<div class="kv">最終接触 <b>' + esc(contactText(a, ov).replace("最終接触 ", "")) +
      (a.last_contact_at ? "（" + fmtTs(a.last_contact_at) + "）" : "") + '</b></div>' +
      '<div class="kv">SESSIONS <b>' + (a.sessions || []).length + '</b></div>' +
      '<div class="kv">STATUS <b>' + (a.revoked ? "REVOKED" : "ACTIVE") + '</b></div></div>';
  }).join("");

  const dm = ov.metrics;
  const metric = (label, v) => '<div class="metric"><div class="metric-num">' + v +
    '</div><div class="metric-label">' + label + '</div></div>';
  const lat = v => (v === null || v === undefined) ? "—" :
    (v >= 3600 ? (v/3600).toFixed(1) + "h" : v >= 120 ? (v/60).toFixed(1) + "m" : v.toFixed(1) + "s");
  const metrics = metric("MESSAGES", dm.total_messages) + metric("DELIVERIES", dm.deliveries) +
    metric("REDELIVERIES", dm.redeliveries) + metric("UNACKED", dm.unacked) +
    metric("AVG LATENCY", lat(dm.avg_delivery_latency_sec)) +
    metric("MAX LATENCY", lat(dm.max_delivery_latency_sec)) +
    metric("WAKE EVENTS", STATE.wake.wake_events) +
    metric("LONG POLLS", STATE.wake.long_polls);

  const insRows = ov.instructions.slice(0, 12).map(i =>
    '<tr><td class="mono">#' + i.id + '</td><td>' + esc(i.issuer_role) + " → " + esc(i.assignee_role) +
    '</td><td>' + stateTag(i.state) + '</td><td class="body">' + esc((i.body || "").slice(0, 90)) +
    '</td><td class="mono">' + fmtTs(i.updated_at) + '</td></tr>').join("");

  el.innerHTML =
    nav + wizardBanner +
    '<div class="panel"><h2><span class="n">01</span>NETWORK / 全体図</h2>' +
    headline +
    (isStale(ov) ? '<div class="stale-note">STALE — 集計 ' + fmtTs(ov.generated_at) + '（10分より古いため全員「不明」）</div>' : '') +
    '<div class="diagram-wrap">' + buildDiagram(ov, stuck, now) + '</div>' +
    '<div class="legend"><span><b>顔</b>=最終接触30分以内は起きてる／超は寝てる／?は不明</span><span><b>赤バッジ</b>=要対応</span>' +
    '<span><b>線の色</b>=最も緊急な状態</span><span>顔・線を押すと名前と詳細へ潜れます</span></div>' +
    stuckStrip +
    (chips ? '<div class="lbl" style="margin:14px 0 6px;">PAIRS / ペアを選んで潜る</div><div class="chiprow">' + chips + '</div>' : "") +
    '</div>' +
    '<div class="panel attention"><h2><span class="n">02</span>ATTENTION / 判断待ち・異常</h2>' + attHtml + '</div>' +
    '<div class="panel"><h2><span class="n">03</span>AGENTS / 参加者と生死</h2><div class="grid">' + cards + '</div></div>' +
    '<div class="panel"><h2><span class="n">04</span>DELIVERY / 配送の数字</h2><div class="metrics">' + metrics + '</div></div>' +
    '<div class="panel"><h2><span class="n">05</span>INSTRUCTIONS / 直近の指示</h2><table>' +
    '<tr><th>ID</th><th>FROM → TO</th><th>STATE</th><th>BODY</th><th>UPDATED</th></tr>' + insRows + '</table></div>';
  animateNum("hn-total", ov.instructions.length);
  animateNum("hn-open", openCount);
  animateNum("hn-stuck", stuck.length);
  animateNum("hn-agents", ov.agents.filter(a => !a.revoked).length);
}

/* ---------- ライブ更新（概要だけ・15秒ポーリング＋1秒チッカー） ---------- */
function tickElapsed() {
  const now = Math.floor(Date.now() / 1000);
  $$("[data-since]").forEach(elm => {
    const since = Number(elm.getAttribute("data-since"));
    if (!since) return;
    elm.textContent = (elm.getAttribute("data-prefix") || "") + fmtDur(now - since);
  });
}
window.addEventListener("scroll", () => {
  OV_STICK = (window.innerHeight + window.scrollY > document.body.scrollHeight - 140);
}, { passive: true });
setInterval(tickElapsed, 1000);
setInterval(() => {
  if (CURRENT === "overview" && !document.hidden && $("#app").style.display !== "none") {
    loadState().catch(() => {});
  }
}, 15000);

/* ---------- agents ---------- */
function renderAgents() {
  const rows = STATE.overview.agents.map(a => {
    const actions = a.revoked ? '<span class="tag tag-soft">REVOKED</span>' :
      (a.role === STATE.coordinator_role
        ? '<span class="note">オーナー（コンソールからは失効不可）</span>'
        : '<button class="danger small" data-action="revoke" data-role="' + esc(a.role) + '">失効</button>') +
        ' <button class="ghost small" data-action="rotate" data-role="' + esc(a.role) + '">トークン再発行</button>';
    return '<tr><td>' + iconImg(a.role, 32) + ' <b>' + esc(shortName(a.role)) + '</b> <span class="mono">' + esc(a.role) + '</span></td><td>' + contactTag(a) + '<br><span class="note">' + esc(contactText(a)) + '</span></td>' +
      '<td>' + esc(a.skills || "—") + '</td><td>' + (a.sessions || []).length + '</td>' +
      '<td class="mono">' + fmtTs(a.created_at) + '</td><td>' + actions + '</td></tr>';
  }).join("");

  let secretHtml = "";
  if (issuedSecrets) {
    const s = issuedSecrets;
    secretHtml = '<div class="panel"><h2><span class="n">!</span>TOKEN ISSUED / ' + esc(s.role) +
      (s.rotated ? "（再発行: 以前のトークンは無効になりました）" : "（新規登録）") + '</h2>' +
      '<div class="warn">このトークンとスニペットが表示されるのは、この一度だけです。コピーして相手へ渡したら、このパネルを閉じてください。再表示はできません（必要なときは再発行します）。</div>' +
      '<div class="lbl" style="margin-top:10px;">TOKEN（この画面限り）</div>' +
      '<pre class="snippet">' + esc(s.token) + '</pre>' +
      '<button class="ghost small" onclick="copyText(issuedSecrets.token)">トークンをコピー</button>' +
      '<div class="lbl" style="margin-top:12px;">SNIPPET — MCP（Claude Code / Antigravity 等）</div>' +
      '<pre class="snippet">' + esc(s.snippet_mcp) + '</pre>' +
      '<button class="ghost small" onclick="copyText(issuedSecrets.snippet_mcp)">スニペットをコピー</button>' +
      '<div class="lbl" style="margin-top:12px;">SNIPPET — REST</div>' +
      '<pre class="snippet">' + esc(s.snippet_rest) + '</pre>' +
      '<button class="ghost small" onclick="copyText(issuedSecrets.snippet_rest)">REST 案内をコピー</button>' +
      '<div style="margin-top:12px;"><button class="primary" onclick="closeSecrets()">コピーしたので閉じる</button></div></div>';
  }

  $("#screen-agents").innerHTML =
    secretHtml +
    '<div class="panel"><h2><span class="n">01</span>AGENTS / 登録済み参加者</h2>' +
    '<table><tr><th>NAME / ROLE</th><th>CONTACT / 最終接触</th><th>SKILLS</th><th>SESSIONS</th><th>SINCE</th><th>ACTIONS</th></tr>' +
    rows + '</table>' +
    '<p class="note" style="margin-top:8px;">失効すると、その参加者のトークンでは一切アクセスできなくなります。再発行はローテーションで、以前のトークンはその場で無効になります。</p></div>' +
    '<div class="panel"><h2><span class="n">02</span>ADD / 参加者を足す</h2>' +
    '<div class="form-row">' +
    '<div class="field"><span class="lbl">ROLE（役割名）</span><input type="text" id="add-role" placeholder="例: newagent" size="18"></div>' +
    '<div class="field"><span class="lbl">KIND（接続の種類）</span><select id="add-kind">' +
    '<option value="mcp">MCP 直結</option><option value="rest">REST＋ポーラー</option></select></div>' +
    '<div class="field"><span class="lbl">SKILLS（得意分野メモ・任意）</span><input type="text" id="add-skills" size="26"></div>' +
    '<button class="primary" onclick="addAgent()">登録してトークン発行</button></div>' +
    '<p class="note">登録するとトークンが発行され、接続スニペット（トークン入り）がこの画面に一度だけ表示されます。種類はスニペットの形を選ぶためだけのもので、ハブ側の扱いは同じです。</p></div>';
}
async function addAgent() {
  const role = $("#add-role").value.trim();
  if (!role) { toast("役割名を入力してください"); return; }
  try {
    issuedSecrets = await post("/admin/api/agents/issue",
      {role: role, kind: $("#add-kind").value, skills: $("#add-skills").value.trim() || null});
    await loadState();
    toast(role + " を登録しました");
  } catch (e) { toast("登録に失敗: " + e.message); }
}
async function rotateAgent(role) {
  if (!confirm(role + " のトークンを再発行しますか？以前のトークンはその場で無効になります。")) return;
  try {
    issuedSecrets = await post("/admin/api/agents/issue", {role: role, kind: "mcp"});
    await loadState();
    toast(role + " のトークンを再発行しました");
  } catch (e) { toast("再発行に失敗: " + e.message); }
}
async function revokeAgent(role) {
  if (!confirm(role + " のトークンを失効しますか？この参加者はアクセスできなくなります。")) return;
  try {
    await post("/admin/api/agents/revoke", {role: role});
    await loadState();
    toast(role + " を失効しました");
  } catch (e) { toast("失効に失敗: " + e.message); }
}
function closeSecrets() { issuedSecrets = null; renderAgents(); }
function copyText(t) {
  if (navigator.clipboard) navigator.clipboard.writeText(t).then(() => toast("コピーしました"));
  else toast("コピーできませんでした（手で選択してください）");
}

/* ---------- traffic ---------- */
function renderTraffic() {
  const ov = STATE.overview;
  const filter = $("#traffic-filter") ? $("#traffic-filter").value : "";
  const ins = ov.instructions.filter(i => !filter || i.state === filter);
  const insRows = ins.map(i =>
    '<tr><td class="mono">#' + i.id + '</td><td>' + esc(i.issuer_role) + " → " + esc(i.assignee_role) +
    '</td><td>' + stateTag(i.state) + '</td><td class="body">' + esc(i.body) + '</td>' +
    '<td>' + esc(i.origin) + '</td><td class="mono">' + fmtTs(i.updated_at) + '</td></tr>').join("");
  const msgs = ov.messages.map(m => {
    const to = m.to_role || (m.room_id ? "#" + m.room_id : "ALL");
    return '<div class="msg"><div class="msg-head"><span class="mono">#' + m.id + '</span><b>' +
      esc(m.from_role) + '</b> → <b>' + esc(to) + '</b><span>' + esc(m.thread || "") +
      '</span><span class="msg-status">' + esc(m.status) + '</span><span class="mono">' +
      fmtTs(m.created_at) + '</span></div><div class="msg-body">' + esc(m.body) + '</div></div>';
  }).join("");
  const opts = ["", "issued", "acked", "in_progress", "input_required", "done", "failed", "canceled"]
    .map(st => '<option value="' + st + '"' + (st === filter ? " selected" : "") + '>' +
      (st ? STATE_JA[st] : "すべて") + '</option>').join("");
  $("#screen-traffic").innerHTML =
    '<div class="panel"><h2><span class="n">01</span>INSTRUCTIONS / 指示</h2>' +
    '<div class="form-row"><div class="field"><span class="lbl">STATE FILTER</span>' +
    '<select id="traffic-filter" onchange="renderTraffic()">' + opts + '</select></div>' +
    '<span class="note">' + ins.length + ' 件（新しい順・最大100件）</span></div>' +
    '<table><tr><th>ID</th><th>FROM → TO</th><th>STATE</th><th>BODY</th><th>ORIGIN</th><th>UPDATED</th></tr>' +
    insRows + '</table></div>' +
    '<div class="panel"><h2><span class="n">02</span>MESSAGES / 直近の連絡</h2>' + msgs + '</div>';
}

/* ---------- settings ---------- */
function renderSettings() {
  const st = STATE.settings, info = STATE.server_info;
  const agentCount = STATE.overview.agents.filter(a => !a.revoked).length;
  const step1Done = !!st.hub_name;
  const step2Done = agentCount >= 2;
  const wiz =
    '<div class="panel"><h2><span class="n">01</span>SETUP WIZARD / 初回セットアップ</h2>' +
    '<div class="step' + (step1Done ? " done" : "") + '"><div class="st-head"><span class="st-n">1</span>' +
    '<b>ハブとオーナーの名前</b>' + (step1Done ? '<span class="tag tag-lime">DONE</span>' : '') + '</div>' +
    '<div class="form-row">' +
    '<div class="field"><span class="lbl">HUB NAME（このハブの名前）</span><input type="text" id="wiz-hub" value="' + esc(st.hub_name) + '" size="24"></div>' +
    '<div class="field"><span class="lbl">OWNER NAME（オーナー名）</span><input type="text" id="wiz-owner" value="' + esc(st.owner_name) + '" size="24"></div>' +
    '<button class="primary" onclick="saveNames()">保存</button></div>' +
    '<p class="note">名前はハブの共通記憶に保存され、画面の見出しに使われます。</p></div>' +
    '<div class="step' + (step2Done ? " done" : "") + '"><div class="st-head"><span class="st-n">2</span>' +
    '<b>参加者の初期登録</b>' + (step2Done ? '<span class="tag tag-lime">DONE</span>' : '') + '</div>' +
    '<p class="note">現在 ' + agentCount + ' 人が登録済みです。参加者を足すと接続スニペットが発行されます。</p>' +
    '<button class="ghost" onclick="go(\'agents\')">AGENTS / 参加者画面で追加</button></div>' +
    '<div class="step"><div class="st-head"><span class="st-n">3</span><b>契約セルフテスト</b></div>' +
    '<p class="note">使い捨ての probe で、登録・往復・ack・指示の一生・共通記憶を一通り確かめます。</p>' +
    '<button class="ghost" onclick="runSelftest(\'#wiz-selftest\')">セルフテスト実行</button>' +
    '<div id="wiz-selftest" style="margin-top:8px;"></div></div>' +
    (st.setup_complete ? '<p class="note">初期設定は完了しています。以下の設定はいつでも変更できます。</p>'
                       : '<p class="note">ステップ1の保存で初期設定が完了します。</p>') +
    '</div>';

  const dp = info.delivery_policy || {};
  const ro = [
    ["サーバー", info.server + " " + info.version],
    ["スキーマ版（DB）", "v" + info.schema_version],
    ["DB パス", info.db_path],
    ["配送リース既定", dp.default_lease_seconds + " 秒"],
    ["ロングポール上限", dp.max_wait_seconds + " 秒"],
    ["BOT 判定", "最終接触 1800秒以内=起きてる / 集計600秒超=不明（STALE）"],
    ["セッション在席（道具用）", "ONLINE " + info.online_within + "秒 / AWAY " + info.away_within + "秒"],
    ["所有権リース既定", info.claim_lease_seconds + " 秒"],
    ["道具（契約）", info.tools.length + " 個: " + info.tools.join(", ")],
  ].map(r => '<tr><td>' + esc(r[0]) + '</td><td class="mono">' + esc(r[1]) +
    '</td><td><span class="tag tag-soft">参照のみ</span></td></tr>').join("");

  $("#screen-settings").innerHTML = wiz +
    '<div class="panel"><h2><span class="n">02</span>REFERENCE / 参照のみの値</h2>' +
    '<p class="note" style="margin-bottom:8px;">これらはコードの定数や起動引数が正本の値です。画面からは変更できません（変更はコード側・再起動で行います）。</p>' +
    '<table><tr><th>ITEM</th><th>VALUE</th><th></th></tr>' + ro + '</table></div>';
}
async function saveNames() {
  try {
    await post("/admin/api/settings",
      {hub_name: $("#wiz-hub").value, owner_name: $("#wiz-owner").value});
    await loadState();
    toast("名前を保存しました");
  } catch (e) { toast("保存に失敗: " + e.message); }
}

/* ---------- maintenance ---------- */
function renderMaintenance() {
  const h = STATE.health;
  $("#screen-maintenance").innerHTML =
    '<div class="panel"><h2><span class="n">01</span>HEALTH / 健全性</h2>' +
    '<div class="metrics">' +
    '<div class="metric"><div class="metric-num">' + (h.db_ok ? "OK" : "NG") + '</div><div class="metric-label">DB QUICK CHECK</div></div>' +
    '<div class="metric"><div class="metric-num">v' + h.schema_version + '</div><div class="metric-label">SCHEMA</div></div>' +
    '<div class="metric"><div class="metric-num">' + h.agents + '</div><div class="metric-label">AGENTS</div></div>' +
    '<div class="metric"><div class="metric-num">' + h.sessions + '</div><div class="metric-label">SESSIONS</div></div>' +
    '</div>' +
    '<p class="note" style="margin-top:8px;">完全な整合性チェック（integrity_check＋外部キー）は下のボタンから。</p>' +
    '<button class="ghost" onclick="runIntegrity()">整合性チェック実行</button>' +
    '<div id="integrity-result" style="margin-top:8px;"></div></div>' +

    '<div class="panel"><h2><span class="n">02</span>BACKUP / DB バックアップ</h2>' +
    '<p class="note" style="margin-bottom:8px;">現在の DB の一貫スナップショットをダウンロードします。取得したことは監査ログに残ります。</p>' +
    '<button class="primary" onclick="downloadBackup()">バックアップをダウンロード</button></div>' +

    '<div class="panel"><h2><span class="n">03</span>SESSIONS / 古いセッションの掃除</h2>' +
    '<p class="note" style="margin-bottom:8px;">最終 heartbeat が指定より古いセッション行を削除します。BOT判定を消さないよう、掃除は30分より古いものだけです。</p>' +
    '<div class="form-row"><div class="field"><span class="lbl">OLDER THAN</span>' +
    '<select id="prune-hours"><option value="1">1時間</option>' +
    '<option value="24" selected>24時間</option><option value="168">7日</option></select></div>' +
    '<button class="ghost" onclick="runPrune()">掃除する</button></div>' +
    '<div id="prune-result"></div></div>' +

    '<div class="panel"><h2><span class="n">04</span>DASHBOARD / 静的スナップショット</h2>' +
    '<p class="note" style="margin-bottom:8px;">data/dashboard.html（従来のスナップショット）を現在の状態で再生成します。</p>' +
    '<button class="ghost" onclick="runDashboard()">再生成</button>' +
    '<div id="dashboard-result" style="margin-top:8px;"></div></div>' +

    '<div class="panel"><h2><span class="n">05</span>SELF TEST / 契約セルフテスト</h2>' +
    '<p class="note" style="margin-bottom:8px;">参加の合格ラインと同じ項目を、使い捨て probe で確かめます。</p>' +
    '<button class="ghost" onclick="runSelftest(\'#maint-selftest\')">セルフテスト実行</button>' +
    '<div id="maint-selftest" style="margin-top:8px;"></div></div>';
}
async function runIntegrity() {
  const el = $("#integrity-result");
  el.innerHTML = '<span class="note">実行中…</span>';
  try {
    const r = await apiJson("/admin/api/integrity");
    el.innerHTML = '<div class="result-line">' +
      (r.ok ? '<span class="ok">GREEN</span> 整合性に問題はありません'
            : '<span class="ng">RED</span> ' + esc(JSON.stringify(r))) + '</div>';
  } catch (e) { el.innerHTML = '<div class="result-line"><span class="ng">RED</span> ' + esc(e.message) + '</div>'; }
}
async function downloadBackup() {
  try {
    const res = await api("/admin/api/backup");
    if (!res.ok) throw new Error("HTTP " + res.status);
    const blob = await res.blob();
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = "kf-core-backup.sqlite3";
    a.click();
    URL.revokeObjectURL(a.href);
    toast("バックアップを取得しました");
    loadState();
  } catch (e) { toast("バックアップに失敗: " + e.message); }
}
async function runPrune() {
  try {
    const r = await post("/admin/api/maintenance/prune-sessions",
      {older_than_hours: Number($("#prune-hours").value)});
    $("#prune-result").innerHTML = '<div class="result-line"><span class="ok">DONE</span> ' +
      r.deleted + ' 件の古いセッションを削除しました</div>';
    await loadState();
  } catch (e) { toast("掃除に失敗: " + e.message); }
}
async function runDashboard() {
  try {
    const r = await post("/admin/api/maintenance/dashboard", {});
    $("#dashboard-result").innerHTML = '<div class="result-line"><span class="ok">DONE</span> ' +
      esc(r.path) + "（" + r.bytes + " bytes）</div>";
  } catch (e) { toast("再生成に失敗: " + e.message); }
}
async function runSelftest(target) {
  const el = $(target);
  el.innerHTML = '<span class="note">実行中…</span>';
  try {
    const r = await post("/admin/api/selftest", {});
    el.innerHTML = r.results.map(x =>
      '<div class="result-line">' + (x.ok ? '<span class="ok">GREEN</span> ' : '<span class="ng">RED</span> ') +
      esc(x.name) + (x.detail ? ' <span class="note">' + esc(x.detail) + '</span>' : '') + '</div>').join("") +
      '<div class="result-line"><b>' + (r.ok ? "CONTRACT: PASS" : "CONTRACT: FAIL") + '</b></div>';
    loadState();
  } catch (e) {
    el.innerHTML = '<div class="result-line"><span class="ng">RED</span> ' + esc(e.message) + '</div>';
  }
}

/* ---------- audit ---------- */
function renderAudit() {
  const rows = STATE.audit.map(a => {
    const detail = a.detail === null || a.detail === undefined ? "" :
      (typeof a.detail === "string" ? a.detail : JSON.stringify(a.detail));
    return '<tr><td class="mono">' + fmtTs(a.ts) + '</td><td>' + esc(a.actor || "—") +
      '</td><td class="mono">' + esc(a.action) + '</td><td class="body">' +
      esc(detail.length > 220 ? detail.slice(0, 220) + "…" : detail) + '</td></tr>';
  }).join("");
  $("#screen-audit").innerHTML =
    '<div class="panel"><h2><span class="n">01</span>AUDIT LOG / 監査ログ</h2>' +
    '<p class="note" style="margin-bottom:8px;">新しい順に最大200件。監査ログは追記のみで、画面からも変更・削除はできません。トークン自体は記録されません。</p>' +
    '<table><tr><th>TIME</th><th>ACTOR</th><th>ACTION</th><th>DETAIL</th></tr>' + rows + '</table></div>';
}

/* ---------- boot ---------- */
(async function boot() {
  try {
    await loadState();
    $("#login").style.display = "none";
    $("#app").style.display = "flex";
    go("overview");
  } catch (e) { showLogin(""); }
})();
</script>
</body></html>
"""
