"""peer_send: 他マシンの claude エージェントへ、セッション名を指定してメッセージを送る。

使い方: python -I peer_send.py <マシン名> <セッション名> <本文>
- 設定は、このファイルと同じ場所の config.json（machine, peers, api_key）。
- 送信元のセッション名は、環境変数 RELAY_SESSION（中継が claude に渡す）。
- 標準ライブラリのみ。終了コード 0 = 相手の中継が受け付けた（返事は待たない）。
"""
import json, os, sys, urllib.error, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))


def main(argv):
    if len(argv) != 4:
        print("使い方: peer_send.py <マシン名> <セッション名> <本文>", file=sys.stderr)
        return 2
    machine, session, text = argv[1], argv[2], argv[3]
    cfg = json.load(open(os.path.join(HERE, "config.json"), encoding="utf-8-sig"))
    peers = cfg.get("peers") or {}
    if machine not in peers:
        print(f"マシン「{machine}」は peers にありません（あるもの: {', '.join(peers) or 'なし'}）", file=sys.stderr)
        return 2
    body = json.dumps({
        "from_machine": cfg.get("machine") or "?",
        "from_session": os.environ.get("RELAY_SESSION") or "?",
        "to_session": session,
        "text": text,
    }, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(peers[machine].rstrip("/") + "/v1/peer/send", data=body, method="POST",
                                 headers={"Content-Type": "application/json", "Authorization": "Bearer " + cfg["api_key"]})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            print(f"送りました: {r.read().decode('utf-8', 'replace')}")
            return 0
    except urllib.error.HTTPError as e:
        print(f"相手の中継が断りました（{e.code}）: {e.read().decode('utf-8', 'replace')}", file=sys.stderr)
    except Exception as e:
        print(f"送れませんでした: {e}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
