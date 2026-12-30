# Super Kurchunk for Windows

Super KurchunkデバイスをWindowsで使うためのソフトウェアです。

QSO Oneをはじめ、Zello、EchoLink本家ソフトウェア、Peanutなど、特にWindows上で動作するVoIPソフトウェアに、本物のPTTハンドマイクを握る物理的な感触を取り戻すことを目指しています。

標準のソフトウェアはSuper Kurchunk for Windowsで、QSO OneアプリのPTT操作向けに最適化されています。もしこのSuper Kurchunkデバイスを気に入って下さり、ほかのVoIPソフトウェアでもお使いになりたいということであれば、拙者JL1LBiまでご連絡をお願い致します。

## 主な機能

- RS-232C USB変換ケーブルのD-sub 9ピン端子を使ったPTTボタン、スイッチ、LEDの入出力
- USBサウンドカード経由のPTTハンドマイク音声入力
- 初回セットアップウィザードによるCOMポートとサウンドカードの自動検出
- 設定画面の「初期セットアップ」から、いつでもセットアップのやり直しが可能
- LEDインジケーターとスイッチの動作をソフトウェアで定義可能
- QSO OneのPTT操作、許可音、ロジャービープ、ボンク音
- タスクトレイ常駐とWindowsスタートアップ登録
- GitHub Releasesの最新版を確認し、新しいバージョンがあればタスクトレイと設定画面で通知（自動更新はしません）。設定画面の「更新確認」から手動確認も可能

## 動作環境

- Windows
- Python 3
- Super Kurchunkデバイス

必要なPythonパッケージは `requirements.txt` にまとめています。

## 実行

```powershell
pip install -r requirements.txt
python Super_Kurchunk_for_Windows.py
```

初回起動時は、初期セットアップウィザードが表示されます。あとからやり直したい場合は、タスクトレイの「SK」アイコンから設定画面を開き、「初期セットアップ」を押してください。

設定は、実行ファイルまたはスクリプトと同じフォルダの `super_kurchunk_config.json` に保存されます。

## クレジット

JL1LBi

QSO Oneを開発してくださっているFrank Catenaさん（KD8JKK）に感謝します。

- QSO One: https://qso1.net/
- Frankさんへの支援: https://qso1.net/support
- QRZ.com: https://www.qrz.com/db/JL1LBI
