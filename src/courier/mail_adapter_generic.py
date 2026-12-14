#!/usr/bin/env python3
"""KF-COURIER mail adapter (generic): 普通のメールボックスを使う窓番。

メール操作は imaplib / smtplib（標準ライブラリ）だけを使う。
IMAP+SMTP が使える普通のメールボックスならどこでも動く。

約束:
  相手 -> ハブ: 件名 "[KNOTFIELD] post <idem>" または "[KNOTFIELD] hello"、
                本文の最初の JSON オブジェクト
                {to_role?, thread?, body, idem_key}
  ハブ -> 相手: 件名 "[KNOTFIELD] msg <hub_id>"、本文は
                {hub_id, from, thread, body, boundary_notice, at} の JSON
                （冪等キーは X-KNOTFIELD-Idempotency-Key ヘッダにも載せる）

使い方:
  python3 mail_adapter_generic.py --address <相手のFromアドレス> \
      --role mailbox --token-file <token> [--state-dir <dir>] [--once] [--dry-run]

接続情報は引数か環境変数で渡す（環境変数が既定、引数が優先）:
  KF_MAIL_IMAP_HOST / KF_MAIL_IMAP_PORT (既定 993, SSL)
  KF_MAIL_SMTP_HOST / KF_MAIL_SMTP_PORT (既定 587, STARTTLS)
  KF_MAIL_USER / KF_MAIL_PASSWORD
  --imap-no-ssl（平文 IMAP 143）/ --smtp-security starttls|ssl|none

- パスワードの実値はコード・ログ・標準出力に一切出さない
- 送信者アドレス（From）が --address と一致するメールだけを運ぶ
  （From と件名の照合のみ。SPF/DKIM 等の送信元認証は見ない）
- 送信は SMTP で直接行うため承認待ちは無い。send_attempts は記録だけ残す
- 状態は state-dir の JSON（処理済み Message-ID／配達済み hub_id／idem 対応）
"""
import argparse
import email
import email.policy
import email.utils
from email.message import EmailMessage
import imaplib
import json
import os
import smtplib
import sys
import time
import urllib.request


def rest(url, token, tool, args, timeout=30):
    body = json.dumps(args).encode()
    req = urllib.request.Request(
        f"{url}/v1/{tool}", data=body, method="POST",
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def resolve_to_role(url, token, specified):
    """宛先省略時はハブ自身の窓口 role を使う。

    アダプター側の環境変数や固定名へ推測で倒すと、カスタム窓口の
    ハブで誤宛先になりうる。取得できない場合は例外のまま失敗させる。
    """
    if specified:
        return specified
    return rest(url, token, "list_sessions", {})["coordinator_role"]


def extract_json(text):
    """本文の最初の JSON オブジェクトを取り出す（後ろに署名等が付く前提）。"""
    start = text.find("{")
    if start < 0:
        return None
    depth = 0
    for i in range(start, len(text)):
        c = text[i]
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(text[start:i + 1])
                except ValueError:
                    return None
    return None


def parse_raw_message(raw):
    """RFC822 の生バイト列を {id, from_addr, subject, text} に整形する。

    id は Message-ID（無い場合は None。呼び出し側で UID 由来に置き換える）。
    text は text/plain の本文（multipart の場合は最初の text/plain パート）。
    """
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    from_addr = email.utils.parseaddr(str(msg.get("From", "")))[1].lower()
    subject = str(msg.get("Subject", ""))
    text = ""
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain":
                try:
                    text = part.get_content()
                except Exception:
                    text = ""
                break
    else:
        try:
            text = msg.get_content()
        except Exception:
            payload = msg.get_payload(decode=True) or b""
            text = payload.decode(msg.get_content_charset() or "utf-8",
                                  errors="replace")
    mid = str(msg.get("Message-ID", "")).strip() or None
    return {"id": mid, "from_addr": from_addr, "subject": subject,
            "text": text}


def is_knotfield_mail(m, address):
    """From／件名の照合（送信元認証ではない）。"""
    if m["from_addr"] != address.lower():
        return False
    return m["subject"].startswith("[KNOTFIELD]")


def build_outbound(from_addr, to_addr, role, payload):
    """ハブ→相手のメールを組み立てる（件名と冪等キーヘッダは本家と同一）。"""
    msg = EmailMessage()
    msg["From"] = from_addr
    msg["To"] = to_addr
    msg["Subject"] = f"[KNOTFIELD] msg {payload['hub_id']}"
    msg["X-KNOTFIELD-Idempotency-Key"] = f"kf-mail-{role}-{payload['hub_id']}"
    msg.set_content(json.dumps(payload, ensure_ascii=False, indent=1))
    return msg


def imap_fetch(cfg, limit):
    """INBOX の新しい方から limit 件を整形済み dict のリストで返す。"""
    if cfg["imap_ssl"]:
        conn = imaplib.IMAP4_SSL(cfg["imap_host"], cfg["imap_port"], timeout=60)
    else:
        conn = imaplib.IMAP4(cfg["imap_host"], cfg["imap_port"], timeout=60)
    try:
        try:
            conn.login(cfg["user"], cfg["password"])
        except imaplib.IMAP4.error:
            # 認証情報そのものは出さない
            raise RuntimeError("IMAP login failed (credentials rejected)")
        conn.select("INBOX", readonly=True)
        typ, data = conn.search(None, "ALL")
        if typ != "OK":
            raise RuntimeError("IMAP search failed")
        ids = data[0].split()[-limit:]
        out = []
        for num in reversed(ids):
            typ, fetched = conn.fetch(num, "(RFC822)")
            if typ != "OK" or not fetched or not fetched[0]:
                continue
            m = parse_raw_message(fetched[0][1])
            if m["id"] is None:
                m["id"] = f"uid-{cfg['imap_host']}-{num.decode()}"
            out.append(m)
        return out
    finally:
        try:
            conn.logout()
        except Exception:
            pass


def smtp_send(cfg, msg):
    if cfg["smtp_security"] == "ssl":
        conn = smtplib.SMTP_SSL(cfg["smtp_host"], cfg["smtp_port"], timeout=60)
    else:
        conn = smtplib.SMTP(cfg["smtp_host"], cfg["smtp_port"], timeout=60)
    try:
        if cfg["smtp_security"] == "starttls":
            conn.starttls()
        if cfg["user"]:
            try:
                conn.login(cfg["user"], cfg["password"])
            except smtplib.SMTPException:
                raise RuntimeError("SMTP login failed (credentials rejected)")
        conn.send_message(msg)
    finally:
        try:
            conn.quit()
        except Exception:
            pass


def load_state(path):
    if os.path.exists(path):
        s = json.load(open(path))
        s.setdefault("send_attempts", {})
        return s
    return {"processed_mails": [], "delivered": [], "posted": {},
            "send_attempts": {}}


def save_state(path, state):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    json.dump(state, open(path, "w"), ensure_ascii=False, indent=1)


def env_or(value, env_name, default=None):
    if value is not None:
        return value
    return os.environ.get(env_name, default)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--address", required=True,
                    help="相手（参加者）のメールアドレス。From 照合と送信先")
    ap.add_argument("--role", required=True)
    ap.add_argument("--token-file", required=True)
    ap.add_argument("--url", default="http://127.0.0.1:8790")
    ap.add_argument("--state-dir", default=None)
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--interval", type=int, default=180)
    ap.add_argument("--fetch-limit", type=int, default=20)
    ap.add_argument("--from-address", default=None,
                    help="送信メールの From（既定: --mail-user と同じ）")
    ap.add_argument("--imap-host", default=None)
    ap.add_argument("--imap-port", type=int, default=None)
    ap.add_argument("--imap-no-ssl", action="store_true")
    ap.add_argument("--smtp-host", default=None)
    ap.add_argument("--smtp-port", type=int, default=None)
    ap.add_argument("--smtp-security", choices=["starttls", "ssl", "none"],
                    default=None)
    ap.add_argument("--mail-user", default=None)
    ap.add_argument("--mail-password", default=None,
                    help="可能なら環境変数 KF_MAIL_PASSWORD で渡すこと")
    a = ap.parse_args()

    cfg = {
        "imap_host": env_or(a.imap_host, "KF_MAIL_IMAP_HOST"),
        "imap_ssl": not a.imap_no_ssl,
        "smtp_host": env_or(a.smtp_host, "KF_MAIL_SMTP_HOST"),
        "smtp_security": env_or(a.smtp_security, "KF_MAIL_SMTP_SECURITY",
                                "starttls"),
        "user": env_or(a.mail_user, "KF_MAIL_USER"),
        "password": env_or(a.mail_password, "KF_MAIL_PASSWORD"),
    }
    cfg["imap_port"] = int(env_or(a.imap_port, "KF_MAIL_IMAP_PORT",
                                  993 if cfg["imap_ssl"] else 143))
    cfg["smtp_port"] = int(env_or(a.smtp_port, "KF_MAIL_SMTP_PORT",
                                  465 if cfg["smtp_security"] == "ssl"
                                  else 587))
    missing = [k for k in ("imap_host", "smtp_host", "user", "password")
               if not cfg[k]]
    if missing:
        print(f"adapter: mail config missing: {', '.join(missing)} "
              f"(args or KF_MAIL_* env)", flush=True)
        return 2
    from_address = a.from_address or cfg["user"]

    token = open(os.path.expanduser(a.token_file)).read().strip()
    state_dir = a.state_dir or os.path.expanduser(
        f"~/.kf-courier/mail-adapter-generic-{a.role}")
    state_path = os.path.join(state_dir, "state.json")
    state = load_state(state_path)

    # セッションは state に保存して使い回す（--once のたびに新規登録
    # すると sessions が溜まり続けるため。Phase 2 の掃除で導入）
    session_id = state.get("session_id")
    while True:
        # --- presence ---
        try:
            if session_id is None:
                reg = rest(a.url, token, "register_session",
                           {"kind": "rest", "machine": "mail-adapter-generic"})
                session_id = reg["session_id"]
                state["session_id"] = session_id
                save_state(state_path, state)
            else:
                try:
                    rest(a.url, token, "heartbeat",
                         {"session_id": session_id})
                except Exception:
                    # セッションが失効していたら登録し直す。ハブ自体に
                    # 届いていない場合はこちらも失敗するので外側で受ける
                    reg = rest(a.url, token, "register_session",
                               {"kind": "rest",
                                "machine": "mail-adapter-generic"})
                    session_id = reg["session_id"]
                    state["session_id"] = session_id
                    save_state(state_path, state)
        except Exception as e:
            print(f"adapter: session register failed ({e})", flush=True)

        # --- mail -> hub ---
        try:
            for m in imap_fetch(cfg, a.fetch_limit):
                mid = str(m["id"])
                if not is_knotfield_mail(m, a.address):
                    continue
                if mid in state["processed_mails"]:
                    continue
                payload = extract_json(m["text"] or "")
                if not payload or "body" not in payload:
                    print(f"mailparse_error mail_id={mid} "
                          f"subject={m['subject']}", flush=True)
                    if not a.dry_run:
                        state["processed_mails"].append(mid)
                        save_state(state_path, state)
                    continue
                idem = payload.get("idem_key") or f"mail-{mid}"
                if a.dry_run:
                    print(f"DRY: would post mail {mid} idem={idem}",
                          flush=True)
                    continue
                posted = rest(a.url, token, "post_message", {
                    "to_role": resolve_to_role(a.url, token, payload.get("to_role")),
                    "thread": payload.get("thread"),
                    "body": payload["body"],
                    "idem_key": idem,
                })
                state["processed_mails"].append(mid)
                state["posted"][idem] = posted["id"]
                save_state(state_path, state)
                print(f"posted mail {mid} -> hub_id={posted['id']}",
                      flush=True)
        except Exception as e:
            print(f"adapter: mail->hub failed ({e})", flush=True)

        # --- hub -> mail ---
        try:
            inbox = rest(a.url, token, "fetch_inbox",
                         {"limit": 50, "peek": True})
            for m in inbox.get("messages", []):
                if m["id"] in state["delivered"]:
                    continue
                payload = {"hub_id": m["id"], "from": m.get("from_role"),
                           "thread": m.get("thread"), "body": m["body"],
                           "boundary_notice": m.get("boundary_notice"),
                           "at": int(time.time())}
                if a.dry_run:
                    print(f"DRY: would mail hub_id={m['id']}", flush=True)
                    continue
                state["send_attempts"][str(m["id"])] = int(time.time())
                save_state(state_path, state)
                smtp_send(cfg, build_outbound(from_address, a.address,
                                              a.role, payload))
                rest(a.url, token, "ack", {"message_id": m["id"]})
                state["delivered"].append(m["id"])
                save_state(state_path, state)
                print(f"mailed hub_id={m['id']} -> {a.address}", flush=True)
        except Exception as e:
            print(f"adapter: hub->mail failed ({e})", flush=True)

        if a.once:
            return 0
        time.sleep(a.interval)


if __name__ == "__main__":
    sys.exit(main())
