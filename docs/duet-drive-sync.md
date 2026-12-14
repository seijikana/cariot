# Duet連携（Pi Zero から Google ドライブへ直接送る）

## 経路の比較と結論
| 案 | 良い点 | 弱い点 |
|---|---|---|
| **Google ドライブ（採用）** | 無料。画像もそのまま置ける。Duet はドライブ接続で読める。ダッシュボードのページもユーザーのドライブ接続で直接読める（次の段階） | 最初に Google Cloud で OAuth クライアントを1回作る必要がある |
| Google スプレッドシート | 表で見やすい | 画像は別途ドライブが要る。分単位の行が増えると重い |
| GitHub の非公開リポジトリ | 履歴が残る | 画像・毎分データでリポジトリが太る。位置情報を公開リポジトリに置くのは危険 |
| claude.ai ページのデータベース | ページと一体 | 車のPiから外部的に書き込む手段がない |

通信は ZTR01（povo 128kbps）なので、データは小さく・まとめて・失敗したら次回再送。
1日の目安: 電力 約160KB＋GPS 1時間走行で約65KB＋画像（30分ごと、1枚100〜150KB）約5〜7MB。画像間隔は config で変えられる。

## 追加ファイル
- `duet_store.py` GPS軌跡（走行中5秒・停車中10分ごと、誤差50m超は捨てる）、給油/オイル交換イベント、OBD値をSQLiteに保存
- `drive_sync.py` 15分ごとに未送信分をドライブへ。失敗したら次回まとめて送る。標準ライブラリのみ
- `duet_webui.py` スマホ用の記録画面 `/log`（給油量・金額・満タン・オドメーター・メモ）
- `obd_source.py` OBD の差し込み口（今は無効）
- `tools/duet_analyze.py` ドライブから落としたjsonlを集計（日ごとの電力収支・給油区間の燃費とルート・オイル交換区間）
- `test_duet_sync.py` 偽のドライブ相手の保存・送信テスト
- `tools/get_drive_token.py` 最初に1回だけ自宅PCで実行して refresh_token を作る

## ドライブ上の配置
`cariot/latest.json`（最新状態）, `cariot/batches/*.jsonl`（当日分）, `cariot/days/YYYY-MM-DD.jsonl`（日ごと）, `cariot/images/YYYY-MM-DD/HHMM.jpg`

## 給油・オイル交換の記録方法
1. 車内で `/log` 画面から入力（ZTR01 の Wi-Fi か Tailscale でスマホから。通信が切れていても Pi に残る）
2. Duet に「給油した 42L 7,100円 満タン」と書く → こちらでドライブの記録に足す（Pi に入れ忘れたとき用）
3. OBD を付けたら燃料残量の急増で給油を自動検知（FUEL_LEVEL が取れるかは実車で要確認）

## 燃費の出し方
満タン法：前回満タン〜今回満タンの距離 ÷ その間に入れた量の合計（途中の継ぎ足しも含む）。
距離は GPS 軌跡（トンネル等の途切れは10分以内なら直線で補う、時速200km超の飛びは除外）。オドメーターが両端にあればそちらを優先。

## 鍵の作り方（既定: rclone、Pi 5 の番組表と同じ方式）
権限は drive.file（rclone が作ったファイルだけ触れる）。番組表とは別の、cariot 専用の鍵を作る。
1. Pi 5 で `rclone authorize "drive" '{"scope":"drive.file"}' --auth-no-open-browser` を実行（待ち受けたままにする）
2. 表示されたURLをスマホかPCで開き、Googleにサインインして許可する
3. 許可後に「127.0.0.1:53682 に接続できない」ページが出たら、そのアドレスバーのURLを Pi 5 上で `curl '<URL>'` に渡す（Pi 5 の rclone が受け取る）
4. 表示されたトークンを Pi Zero の `/home/pi/cariot/secrets/rclone.conf` に書く（chmod 600、pi 所有。トークンはGitHubやチャットに貼らない）
   ```
   [cariot]
   type = drive
   scope = drive.file
   token = <手順3で出たJSON>
   ```
5. Pi Zero に rclone を置く。sudo 不要なら Pi 5 の `/usr/bin/rclone`（同じ aarch64）を Pi Zero の `/home/pi/cariot/bin/rclone` にコピーして chmod 755（`sudo apt install rclone` でもよい）。cariot を再起動すると「rclone で Googleドライブへ送信する」とログに出る

### 予備: OAuth を直接使う方式
rclone.conf が無く `secrets/drive_oauth.json` がある場合だけ使う。Google Cloud で OAuth クライアントを作り、
`python3 tools/get_drive_token.py client_secret.json drive_oauth.json` で作る。

## 確認済み / 未確認
- 確認済み: Pi 側の保存・送信ロジック（偽のドライブ相手、tests/test_pi_sync.py）、集計（架空3週間分）
- 未確認: 実機での動作、本物のドライブへの送信、/log 画面（Flask がこの環境に入らず未テスト）、Pi Zero の時計（RTCなし。GPSか通信で時刻合わせされている前提）
- 電力の分データは Pi 上で48時間しか残らないため、48時間以上通信できないとその間の分データはドライブに上がらない（HDDのCSVには残る）
