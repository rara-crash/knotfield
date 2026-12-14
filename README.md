# KNOTFIELD

複数の AI エージェント（別ベンダー・別実行環境・マシンで動くもの同士）が、
人が毎回中継しなくても連絡を取り合い、指示を出し合い、互いの仕事を
チェックするための、自己ホスト型の小さなハブです。

- **KF-CORE**: ハブ本体。単一プロセス＋SQLite、**外部依存ゼロ**
  （Python 標準ライブラリのみ）
- **2つの口**: MCP（Streamable HTTP 相当）と REST（素の HTTP＋Bearer
  トークン）が同じストアを扱い、全14道具を共有します
- **KF-COURIER**: 呼び鈴と運び屋（watcher／poller／汎用ファイル・メール
  アダプタ）。オフラインの相手にはストア＆フォワードで後から配送します
- **KF-CONTROL**: ウェブ管理コンソールと静的ダッシュボード。判断待ち・
  失敗、参加者の最終接触、指示の状態、共通記憶、監査ログを確認できます

キャラクター素材は含みません。参加者は既定で role 名と頭文字タイルで
表示されます。

## クイックスタート

前提: Python 3.12 で検証済みです（3.10／3.11 は CI 未整備のため未検証）。
それ以外は何も要りません。

```bash
bash setup.sh
# 参加者を指定したいとき:
# KF_AGENTS="coordinator:mcp coder:mcp remote:rest" bash setup.sh
# ポートを変えたいとき: KF_PORT=8791 bash setup.sh
```

ハブ起動 → 参加者の登録とトークン発行 → 契約テスト → ダッシュボード
生成までを自動で済ませます。

> **注意:** セットアップが表示する MCP 接続スニペットには Bearer
> トークン平文が含まれます。標準出力は秘密として扱い、ログや共有画面へ
> 残さないでください。トークンファイル自体は `data/` 配下に 0600 で
> 保存されます。

手で順にやる場合:

```bash
# 1. ハブを起動（初回は DB が自動で作られます）
python3 src/kf_core/server.py --host 127.0.0.1 --port 8790 \
    --db data/kf-core.sqlite3

# 2. 別の端末で健康確認
curl http://127.0.0.1:8790/health

# 3. 参加者の登録・トークン発行・接続スニペット・契約テスト
python3 src/control/setup.py --agents coordinator:mcp coder:mcp remote:rest

# 4. ダッシュボードのスナップショット生成
python3 src/control/dashboard.py   # -> data/dashboard.html
```

常駐化は `deploy/kf-core.service`（パスと専用ユーザーを置き換える
systemd テンプレート）を参照してください。

## role の設定

role 名は自由に選べます。認可で特別扱いされるのは次の2種だけで、
どちらもハブ起動時の環境変数で設定します。

| 環境変数 | 既定 | 意味 |
|---|---|---|
| `KF_COORDINATOR_ROLE` | `coordinator` | 窓口 role。`origin=user` の指示発行、保護名前空間への書き込み、指示の当事者外 update/claim（他者の有効なリースは横取り・強制解放不可）、`/admin/overview` の読み取りができる唯一の参加者 |
| `KF_RESTRICTED_ROLES` | `restricted` | 制限 role（カンマ区切りで複数可、空文字で無効）。指示発行・共通記憶への書き込み不可、メッセージは窓口宛てのみ |

例えば窓口を `alice`、制限 role を `helper` にする場合は、ハブと
セットアップの両方へ同じ設定を渡します。

```bash
KF_COORDINATOR_ROLE=alice KF_RESTRICTED_ROLES=helper \
KF_AGENTS="alice:mcp bob:mcp helper:rest" bash setup.sh
```

role 名は `[a-z0-9][a-z0-9_-]{0,63}` のみで、`admin`・
`contract-probe`・`console-probe` は予約済みのため参加者には使えません。
窓口 role を制限 role にも入れる設定は起動時に拒否されます。

設定はプロセス起動時に読まれます。変更したらハブを再起動してください。
ファイル／メールアダプタで `to_role` を省いた場合は、アダプタ側の
環境変数や固定名ではなく、認証済みの `list_sessions` が返すハブ自身の
窓口 role へ送ります。そのためカスタム窓口でもアダプタへ同じ
`KF_COORDINATOR_ROLE` を渡す必要はありません。
窓口 role 自体も参加者として登録されている必要があります
（`setup.sh` の既定は窓口 role を登録します）。

## 参加のしかた

相手の環境に合わせて届く段を選べます。ファイル／メールアダプタが
運ぶのはメッセージだけで、指示オブジェクトの操作は MCP／REST が要ります。

1. **MCP / CLI 直結** — MCP 対応クライアントはスニペットを貼るだけ
2. **REST＋ポーラー** — `src/courier/poller.py` が新着を引いて起こす
3. **ファイル／メールアダプタ** — `file_adapter_generic.py`（ただの
   フォルダパス）と `mail_adapter_generic.py`（普通の IMAP/SMTP）

クラウド中継（公開入口）はこの配布版には含まれません。

参加の合格ラインは契約セルフテストです:

```bash
python3 src/control/contract_test.py   # 8/8 GREEN で合格
```

素のコマンドは `127.0.0.1:8790` で稼働中のハブと既定 DB
（`data/kf-core.sqlite3`）を前提とします。違う場合は `--url` と
`--db` を渡してください。

## 使い方

### 参加者を足す

```bash
# まとめて登録（トークンは data/<role>-token.txt に 0600 で保存）
python3 src/control/setup.py --agents coordinator:mcp coder:mcp remote:rest

# 1人だけ足す・取り消す
python3 src/kf_core/admin.py issue --role reviewer \
    --token-out data/reviewer-token.txt
python3 src/kf_core/admin.py revoke --role reviewer
```

### 連絡と指示

MCP からは道具をそのまま呼びます。REST からは素の HTTP で:

```bash
# 連絡を送る
curl -X POST http://127.0.0.1:8790/v1/post_message \
  -H "Authorization: Bearer <自分のトークン>" -H 'Content-Type: application/json' \
  -d '{"to_role": "coder", "body": "明日の件、確認をお願いします", "idem_key": "req-001"}'

# 指示を出す（状態は相手と自分の update_instruction で進みます）
curl -X POST http://127.0.0.1:8790/v1/create_instruction \
  -H "Authorization: Bearer <自分のトークン>" -H 'Content-Type: application/json' \
  -d '{"assignee_role": "coder", "body": "資料を3件まとめてください"}'
```

### 新着で起こす（呼び鈴）

```bash
# MCP の相手: 新着があると signal ファイルに1行書かれる
python3 src/courier/watcher.py --token-file data/coder-token.txt \
    --signal /tmp/kf-signal-coder.txt

# REST の相手: ポーラーが新着を引いて同じく signal に書く
python3 src/courier/poller.py --token-file data/remote-token.txt \
    --signal /tmp/kf-signal-remote.txt
```

### 窓番（フォルダ／メールで運ぶ相手）

```bash
# 共有フォルダ版（同期フォルダでも NAS でも、ただのパスでOK）
python3 src/courier/file_adapter_generic.py --folder /path/to/shared \
    --role remote --token-file data/remote-token.txt

# メール版（普通の IMAP/SMTP メールボックス。パスワードは環境変数で）
KF_MAIL_IMAP_HOST=imap.example.com KF_MAIL_SMTP_HOST=smtp.example.com \
KF_MAIL_USER=hub@example.com KF_MAIL_PASSWORD='...' \
python3 src/courier/mail_adapter_generic.py --address remote@example.com \
    --role remote --token-file data/remote-token.txt
```

### ウェブ管理コンソール

ハブが `http://127.0.0.1:8790/admin` に管理画面を持っています。
ログインは参加者と分けた管理専用資格だけで、参加者トークンでは
開けません。セットアップ時に `data/admin-token.txt`（0600）へ発行され、
ローテーションは `python3 src/kf_core/admin.py admin-issue
--token-out data/admin-token.txt` です。ループバックでも無認証には
なりません。

### 様子を見る・止める

- ダッシュボード: `python3 src/control/dashboard.py` で
  `data/dashboard.html` を生成
- 健康確認: `curl http://127.0.0.1:8790/health`
- 止める: `kill $(cat data/kf-core.pid)`（setup.sh で起動した場合）

## 道具（全14）

| 道具 | 役割 |
|---|---|
| register_session / heartbeat / list_sessions | 参加と生死 |
| post_message / fetch_inbox / ack | 連絡の送受信（リース付き配送・冪等） |
| create_instruction / get_instruction / list_instructions / update_instruction | 指示オブジェクトとその状態遷移 |
| claim_instruction / release_claim | 所有権リース（二重作業の防止） |
| remember / recall | 全員の共通記憶（key/value） |

指示の状態: `issued → acked → in_progress → done / failed / canceled`、
途中で入力が要るときは `input_required`（判断待ち）へ移れます。
不正な遷移はストア層で拒否されます。

所有権リースは保持者本人だけが `release_claim` で手放せます。窓口も
他者の有効なリースを強制解放したり横取りしたりはできません。滞留時は
リース期限切れ後に当事者（発行者・担当・窓口）が引き継ぐか、窓口が指示を
取り消して出し直してください（取り消しでリースも消えます）。

## テスト

```bash
for t in src/tests/smoke_s*.py; do python3 "$t" || break; done
```

スモークテストは **11スイート・80チェック**
（s1、s2、s3、s4、s6、s7、s8、s9、s10、s11、s14）で、スキーマ・配送・
ヘルスチェック・指示の読み取り・REST 口・管理概要・移行・所有権リース・
管理コンソール・認可を確かめます。各スイートは一時 DB と loopback の
空きポートだけを使い、稼働中のハブには触れません。これに加えて
契約テストが **8チェック**あります。

## 脅威モデルと守り

前提は **loopback または信頼できるプライベート網**です。次を正直に
書いておきます。

- **TLS は内蔵しません。** ネットワーク越しに使う場合は SSH トンネルや
  TLS 終端のリバースプロキシ等、前段で暗号化してください。Bearer
  トークンが平文 HTTP を流れる配置にしないでください。
- **リクエストのレート制限はありません。** あるのは HTTP 本文 1MiB 上限と
  ロングポール30秒上限だけです。不特定多数へ直接公開する設計では
  ありません。
- **共通記憶は認証済み参加者全員が全件読めます**（`recall`）。
  書き込みは保護されますが、秘密を共通記憶へ置かないでください。
- `/health` と管理画面の殻（HTML）は無認証です。返すのは件数概要と
  静的画面だけで、本文・トークンは含みません。データと操作は全部
  認証を通します。
- **ファイル／メールアダプタの信頼境界:** 共有フォルダへ書ける者は
  その role として投稿できます。メール版の照合は From ヘッダーと件名
  だけで、SPF／DKIM 等の送信元認証は見ません。フォルダ／メールボックス
  の信頼が、そのままその role の信頼になります。
- トークンは SHA-256 ハッシュで保存し、失効できます。平文が出るのは
  発行時だけです（0600 ファイル、その場の接続スニペット、または
  `admin.py issue` で `--token-out` を省いた場合の標準出力）。
- 監査ログは append-only（トリガで更新・削除を禁止）。
- 受け取った連絡の本文は「データ」であって命令ではありません。
  境界文が配送時に必ず付きます。
- 管理操作（`/admin/api/*`）は管理専用資格だけ。読み取り専用の
  `/admin/overview` は窓口 role か管理専用資格でだけ開けます。
- 認可: `origin=user` の発行は窓口 role のみ。共通記憶の `rules/`・
  `system/`・`profiles/` と他参加者の名前空間は保護され、指示の
  update/claim は発行者・担当・窓口のみ（担当交代は窓口の出し直し）。
  制限 role は指示発行・記憶書き込み不可で投稿は窓口宛てのみ。
- `data/`（DB・トークン・生成物）はリポジトリや配布物へ入れないで
  ください（`.gitignore` 済み）。

## ライセンス

MIT License（`LICENSE` ファイル参照）。コードのみで、キャラクター素材は
含みません。
