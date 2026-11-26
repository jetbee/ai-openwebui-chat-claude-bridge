"""claude-relay: Open WebUI (OpenAI互換) <-> 起動したままの Claude Code (stream-json)

- チャットID (X-OpenWebUI-Chat-Id) ごとに Claude Code のセッションを持つ
- セッションは最初の普通の発言で起動する。`!` のコマンドと `### Task:` では起動しない
- 権限確認はチャットに文章で聞く（はい / いいえ）
- バックグラウンド処理の出力は、次の発言のときにまとめて返す
"""
import hashlib, json, os, queue, subprocess, sys, threading, time, urllib.error, urllib.request, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
HOME = os.path.expanduser("~")
PEER_SEND = os.path.join(HERE, "peer_send.py")
PEER_PY = "python" if os.name == "nt" else "python3"
PEER_PREFIX = f'{PEER_PY} -I "{PEER_SEND}" '  # claude が呼ぶコマンドの頭。ここで始まるものだけを自動許可の候補にする
LOGF = os.path.join(HERE, "relay.log")
STATE = os.path.join(HERE, "sessions.json")
IS_WIN = os.name == "nt"
CREATE_NO_WINDOW = 0x08000000 if IS_WIN else 0  # Linux では指定できない（0 なら可）


def load_cfg():
    cfg = {
        "bind": "127.0.0.1", "port": 8766, "max_sessions": 5, "idle_minutes": 0,
        "model_id": "claude-code-relay", "perm_timeout": 600, "turn_timeout": 1800,
        "claude": os.path.join(HOME, ".local", "bin", "claude.exe" if IS_WIN else "claude"),
        "workdir": os.path.join(HOME, "work"),
        "claude_model": None,
        "machine": "", "peers": {},  # peer: このマシンの名前と、他マシンの中継の URL（例 {"dgx": "http://100.x.x.x:8766"}）
        "memory_root": os.path.join(HOME, "agent-memory"),
        "project_root": os.path.join(HOME, "agent-project"),
        "api_key_file": os.path.join(HOME, "claude-bridge", "config.json"),
    }
    import argparse
    ap = argparse.ArgumentParser(description="claude-relay: Open WebUI <-> Claude Code (stream-json)")
    ap.add_argument("--memory-root", help="記憶フォルダの親（<親>\\<名前> を記憶に使う）")
    ap.add_argument("--project-root", help="プロジェクトフォルダの親（<親>\\<プロジェクト名>）")
    ap.add_argument("--bind", help="待ち受けアドレス")
    ap.add_argument("--port", type=int, help="待ち受けポート")
    ap.add_argument("--config", help="設定ファイル（既定: relay.py と同じ場所の config.json）")
    args = ap.parse_args()
    p = args.config or os.path.join(HERE, "config.json")
    if os.path.exists(p):
        cfg.update(json.load(open(p, encoding="utf-8-sig")))
    for k in ("memory_root", "project_root", "bind", "port"):  # 起動オプションが最優先
        v = getattr(args, k)
        if v is not None:
            cfg[k] = v
    if "api_key" not in cfg:
        cfg["api_key"] = json.load(open(cfg["api_key_file"], encoding="utf-8-sig"))["api_key"]
    return cfg


CFG = load_cfg()
glock = threading.RLock()


def log(msg):
    with open(LOGF, "a", encoding="utf-8") as f:
        f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")


class Msg(Exception):
    """利用者にそのまま見せるメッセージ"""


def text_of(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text")
    return ""


def images_of(content):
    """Open WebUI の画像添付（image_url、data URI）を、Claude Code 向けの画像ブロックに変える"""
    if not isinstance(content, list):
        return []
    out = []
    for p in content:
        if not isinstance(p, dict) or p.get("type") != "image_url":
            continue
        url = (p.get("image_url") or {}).get("url") or ""
        m = re.match(r"data:(image/[\w.+-]+);base64,(.+)", url, re.S)
        if m:
            out.append({"type": "image", "source": {"type": "base64", "media_type": m.group(1), "data": m.group(2)}})
    return out


def fmt_time(ts):
    return time.strftime("%m/%d %H:%M", time.localtime(ts)) if ts else "-"


# ---------------------------------------------------------------- sessions
class Session:
    def __init__(self, rec):
        self.rec = rec  # 保存される: n, sid, chat, ended, last, created
        self.proc = None
        self.q = queue.Queue()
        self.tlock = threading.RLock()  # 1回に1つの依頼だけ
        self.busy = False
        self.perms = []  # 確認待ち: [{"id", "req", "ts", "shown"}]
        self.waiters = {}  # 制御要求の応答待ち: request_id -> {"evt", "resp"}
        self.wlock = threading.Lock()  # 標準入力への書き込みを、1行ずつにする
        self.inflight = 0
        self.peer_out = []  # peer からの依頼に対する応答。次のチャット発言のときに見せる

    @property
    def pending_perm(self):
        return self.perms[0] if self.perms else None

    @property
    def n(self):
        return self.rec["n"]

    def alive(self):
        return self.proc is not None and self.proc.poll() is None

    def state(self):
        if self.rec.get("ended"):
            return "終了"
        if self.alive():
            return "動作中"
        return "停止中" if self.rec.get("sid") else "未起動"


sessions = {}  # n -> Session


def save_state():
    with glock:
        data = {"next": max([s.n for s in sessions.values()] + [0]) + 1,
                "sessions": [s.rec for s in sessions.values()]}
        tmp = STATE + ".tmp"
        json.dump(data, open(tmp, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        os.replace(tmp, STATE)


def load_state():
    try:
        data = json.load(open(STATE, encoding="utf-8-sig"))
    except Exception:
        return
    for rec in data.get("sessions", []):
        if rec.get("allow_tools"):  # 元に戻せない可能性のあるツールは、記録から外す
            rec["allow_tools"] = [t for t in rec["allow_tools"] if not tool_risky(t)]
        sessions[rec["n"]] = Session(rec)


def new_session(chat):
    with glock:
        n = max([s.n for s in sessions.values()] + [0]) + 1
        s = Session({"n": n, "sid": None, "chat": chat, "ended": False, "last": time.time(), "created": time.time()})
        sessions[n] = s
        save_state()
        return s


def session_of_chat(chat):
    with glock:
        cands = [s for s in sessions.values() if s.rec.get("chat") == chat]
        return max(cands, key=lambda s: s.n) if cands else None


import re


def safe_name(s):
    s = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", s or "").strip(" .")
    return s[:60]


def mem_dir_of(sess):
    n = safe_name(sess.rec.get("title"))
    return os.path.join(CFG["memory_root"], n) if n else None


def project_dir_of(sess):
    n = safe_name(sess.rec.get("project"))
    return os.path.join(CFG["project_root"], n) if n else None


def write_if_missing(path, text):
    if not os.path.exists(path):
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)


def ensure_mem(sess):
    d = mem_dir_of(sess)
    if d:
        os.makedirs(d, exist_ok=True)
        write_if_missing(os.path.join(d, "MEMORY.md"),
                         f"# {sess.rec['title']} の記憶\n\n（索引。1行に1項目: `- [題名](ファイル.md) — 要点`）\n")
    return d


def ensure_project(sess):
    d = project_dir_of(sess)
    if d:
        os.makedirs(os.path.join(d, "log"), exist_ok=True)
        write_if_missing(os.path.join(d, "README.md"), f"# {sess.rec['project']}\n\n## 目的\n\n## 現状\n")
        write_if_missing(os.path.join(d, "tasks.md"), "# タスク\n\n")
    return d


def system_prompt(sess, mem, proj):
    lines = []
    if mem:
        lines += [
            f"あなたの名前は「{sess.rec['title']}」です。長期の記憶フォルダは {mem} です。",
            f"- 起動したら、まず {os.path.join(mem, 'MEMORY.md')} を読んでください。MEMORY.md は索引です。詳細は同じフォルダの別ファイルに書き、索引に1行で追記します。",
            "- 今後も覚えておくべきこと（ユーザーの好み、決定事項、進捗、判断の理由）は、このフォルダに保存してください。コードや履歴から分かること、一時的なことは保存しないでください。",
            "- 秘密情報（パスワード、API キー、トークン）は保存しないでください。",
            "- このフォルダは、マシンを変えても引き継がれます。同じ名前のセッションが同時に2つ動くことはありません。",
        ]
    else:
        lines.append("このセッションには、まだ名前がありません。記憶を残したいときは、ユーザーに `!name 名前` を打つよう伝えてください。")
    rules = os.path.join(CFG["memory_root"], "rules.md")
    if os.path.exists(rules):
        lines.append(f"全エージェント共通のルール・メモが {rules} にあります。起動したら読んでください。")
    lines.append(f"プロジェクトの記録は {CFG['project_root']} の下にあります。")
    if proj:
        lines.append(f"現在のプロジェクトは「{sess.rec['project']}」（フォルダ: {proj}）です。README.md に目的と現状、tasks.md にタスク、log/ に作業記録を残してください。")
    else:
        lines.append("現在のプロジェクトは未設定です（ユーザーは `!project 名前` で設定できます）。")
    if CFG.get("peers") and CFG.get("machine"):
        lines += [
            f"あなたはマシン「{CFG['machine']}」で動いています。他のマシン（{', '.join(CFG['peers'])}）の claude エージェントには、セッション名を指定してメッセージを送れます。",
            f"- 送り方（Bash か PowerShell で実行）: {PEER_PREFIX}<マシン名> <セッション名> '本文'",
            "- 本文は必ず半角のシングルクォート1組で囲み、本文の中にシングルクォート（'）を入れないでください（入れると確認が出ます）。",
            "- 相手からの返事は、あなたへのメッセージとして届きます（先頭に [peer メッセージ] と付きます）。",
            "- 返事が必要なときだけ送ってください。「了解」「ありがとう」だけの返事は送らないでください（往復が終わらなくなります）。",
        ]
    lines.append("長い繰り返しの作業では、途中報告のために返事を終えないでください。報告を書いたら、同じ応答の中で、続けてツールを呼んでください。「続けます」と書いたら、そのまま次のツールを呼んでください。返事を終えるのは、全部終わったときと、ユーザーの判断が必要なときだけです。")
    return "\n".join(lines)


def reader(sess, proc):
    for line in proc.stdout:
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except Exception:
            continue
        if ev.get("type") == "control_response":  # こちらから出した制御要求への応答は、別に受ける
            w = sess.waiters.get(ev.get("response", {}).get("request_id"))
            if w:
                w["resp"] = ev
                w["evt"].set()
                continue
        sess.q.put(ev)
    sess.q.put({"type": "_eof"})


def control(sess, request, timeout=25):
    """制御要求（mcp_status など）を送って、応答を待つ。応答がなければ None"""
    rid = "c" + uuid.uuid4().hex[:8]
    w = {"evt": threading.Event(), "resp": None}
    sess.waiters[rid] = w
    try:
        send_json(sess, {"type": "control_request", "request_id": rid, "request": request})
        w["evt"].wait(timeout)
    finally:
        sess.waiters.pop(rid, None)
    return w["resp"]


def mcp_autoreconnect(sess, proc):
    """起動の少しあとに、MCP の接続を確かめて、失敗や途中のままのものをつなぎ直す（認証が要るものは直せない）"""
    try:
        for attempt in (1, 2):
            time.sleep(20)
            if sess.proc is not proc or not sess.alive():
                return
            r = control(sess, {"subtype": "mcp_status"})
            servers = (((r or {}).get("response") or {}).get("response") or {}).get("mcpServers")
            if servers is None:
                log(f"mcp check s{sess.n} #{attempt}: no response")
                continue
            bad = [x for x in servers if x.get("status") not in ("connected", "needs-auth", "disabled")]
            log(f"mcp check s{sess.n} #{attempt}: ok={sum(1 for x in servers if x.get('status') == 'connected')} "
                f"retry={[x['name'] + '=' + str(x.get('status')) for x in bad]}")
            if not bad:
                return
            for x in bad:
                rr = control(sess, {"subtype": "mcp_reconnect", "serverName": x["name"]})
                ok = ((rr or {}).get("response") or {}).get("subtype") == "success"
                log(f"mcp reconnect s{sess.n} {x['name']}: {'ok' if ok else 'failed'}")
    except Exception as e:
        log(f"mcp autoreconnect error s{sess.n}: {e!r}")


def cmd_mcp(chat, args):
    s = session_of_chat(chat)
    if not s or not s.alive():
        return "このチャットのセッションは、動いていません。普通の発言をすると起動します。そのあと `!mcp` を使ってください。"
    r = control(s, {"subtype": "mcp_status"})
    servers = (((r or {}).get("response") or {}).get("response") or {}).get("mcpServers")
    if servers is None:
        return "MCP の状態を取得できませんでした（応答がありません）。"
    ok = [x for x in servers if x.get("status") == "connected"]
    bad = [x for x in servers if x.get("status") != "connected"]
    if args and args[0].lower() in ("reconnect", "re", "r"):
        key = " ".join(args[1:]).lower()
        targets = [x for x in (servers if key else bad) if not key or key in x.get("name", "").lower()]
        if not targets:
            return "つなぎ直す対象がありません（すべて接続中、または名前が一致しません）。"
        lines = []
        for x in targets:
            rr = control(s, {"subtype": "mcp_reconnect", "serverName": x["name"]})
            res = (rr or {}).get("response", {})
            good = res.get("subtype") == "success"
            lines.append(f"- {x['name']}: " + ("つなぎ直しました" if good else f"失敗（{short(res.get('error') or '応答なし', 120)}）"))
        r2 = control(s, {"subtype": "mcp_status"})
        sv2 = (((r2 or {}).get("response") or {}).get("response") or {}).get("mcpServers") or []
        after = ", ".join(f"{x['name']}={x['status']}" for x in sv2 if any(x["name"] == t["name"] for t in targets))
        return "\n".join(lines) + (f"\n\nいまの状態: {after}" if after else "")
    rows = [f"- 接続中 {len(ok)} 件: " + ", ".join(x["name"].replace("claude.ai ", "") for x in ok)]
    for x in bad:
        rows.append(f"- {x['name']}: {x.get('status')}")
    return ("MCP の状態:\n" + "\n".join(rows) +
            "\n\n`!mcp reconnect` で、接続中でないものをつなぎ直します（`!mcp reconnect Slack` のように名前を指定もできます）。"
            "`needs-auth` は、このマシンで対話の `claude` を開いて `/mcp` で認証する必要があります。")


def spawn(sess):
    os.makedirs(CFG["workdir"], exist_ok=True)
    args = [CFG["claude"], "-p", "--input-format", "stream-json", "--output-format", "stream-json",
            "--verbose", "--include-partial-messages", "--permission-prompt-tool", "stdio"]
    model = sess.rec.get("claude_model") or CFG.get("claude_model")
    if model:
        args += ["--model", model]
    args += ["--name", sess.rec.get("title") or f"s{sess.n}"]
    mem = ensure_mem(sess)
    proj = ensure_project(sess)
    os.makedirs(CFG["project_root"], exist_ok=True)
    os.makedirs(CFG["memory_root"], exist_ok=True)
    args += ["--add-dir", CFG["memory_root"], CFG["project_root"]]
    args += ["--append-system-prompt", system_prompt(sess, mem, proj)]
    if sess.rec.get("sid"):
        args += ["--resume", sess.rec["sid"]]
    errf = open(os.path.join(HERE, f"claude-s{sess.n}.err"), "ab")
    sess.q = queue.Queue()
    sess.perms = []
    sess.inflight = 0
    sess.proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errf, text=True,
                                 encoding="utf-8", bufsize=1, cwd=CFG["workdir"], creationflags=CREATE_NO_WINDOW,
                                 env=dict(os.environ, RELAY_SESSION=sess.rec.get("title") or f"s{sess.n}"))
    threading.Thread(target=reader, args=(sess, sess.proc), daemon=True).start()
    if CFG.get("mcp_autoreconnect", True):
        threading.Thread(target=mcp_autoreconnect, args=(sess, sess.proc), daemon=True).start()
    sess.rec["spawned"] = time.time()  # 起動した時刻。!wake で起こした直後に、janitor が放置と見なして止めないため
    log(f"spawn s{sess.n} pid={sess.proc.pid} resume={sess.rec.get('sid')}")


def stop_proc(sess):
    p = sess.proc
    if p and p.poll() is None:
        try:
            p.stdin.close()
        except Exception:
            pass
        try:
            p.terminate()
            p.wait(5)
        except Exception:
            try:
                p.kill()
            except Exception:
                pass
    sess.perms = []
    sess.inflight = 0


def has_children(sess):
    """claude.exe の下で、実行中のプロセス（バックグラウンドのコマンドなど）があるか"""
    try:
        pid = sess.proc.pid
        if not IS_WIN:
            # pgrep -P: 子がいれば終了コード 0、いなければ 1
            return subprocess.run(["pgrep", "-P", str(pid)], capture_output=True, timeout=15).returncode == 0
        out = subprocess.run(["powershell", "-NoProfile", "-Command",
                              f"(Get-CimInstance Win32_Process -Filter 'ParentProcessId={pid}' | Where-Object Name -ne 'conhost.exe' | Measure-Object).Count"],
                             capture_output=True, text=True, timeout=15, creationflags=CREATE_NO_WINDOW).stdout.strip()
        return int(out or "0") > 0
    except Exception as e:
        log(f"has_children error s{sess.n}: {e!r}")
        return True  # 分からないときは、入れ替えない


def running_count():
    return sum(1 for s in sessions.values() if s.alive())


def ensure_running(sess):
    if sess.alive():
        return
    with glock:
        if running_count() >= CFG["max_sessions"]:
            idle = [s for s in sessions.values() if s.alive() and not s.busy and not s.pending_perm]
            free = [s for s in idle if not has_children(s)]  # 実行中のコマンド（インストーラなど）がある s は入れ替えない
            if not free:
                why = "（待機中でも、実行中のプロセスがあるものは、入れ替えません）" if idle else ""
                raise Msg(f"動作中のセッションが上限（{CFG['max_sessions']}）に達しています。{why}`!list` で確認して、`!end sN` で終わらせてください。")
            idle = free
            victim = min(idle, key=lambda s: s.rec.get("last", 0))
            log(f"evict s{victim.n}")
            stop_proc(victim)
        spawn(sess)


def auto_allowed(sess, req):
    """自分の記憶フォルダと、現在のプロジェクトフォルダへの書き込み、
    および「以後も」で許可したツールは、確認なしで許可する"""
    if req.get("tool_name") in (sess.rec.get("allow_tools") or []) and not tool_risky(req.get("tool_name")):
        return True
    inp = req.get("input") or {}
    if req.get("tool_name") in SHELL_TOOLS and CFG.get("peers"):
        cmd = (inp.get("command") or "").strip()
        # peer_send の呼び出しで、本文が '...'（中にシングルクォートなし）だけのものは、確認なしで許可する
        if cmd.startswith(PEER_PREFIX) and re.fullmatch(r"[^\s'\"`$;&|<>\\]+ [^\s'\"`$;&|<>\\]+ '[^']*'", cmd[len(PEER_PREFIX):]):
            return True
    if req.get("tool_name") not in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
        return False
    fp = inp.get("file_path") or inp.get("notebook_path")
    if not fp:
        return False
    fp = os.path.normcase(os.path.abspath(fp))
    for base in (mem_dir_of(sess), project_dir_of(sess)):
        if base:
            b = os.path.normcase(os.path.abspath(base)) + os.sep
            if fp.startswith(b):
                return True
    return False


def send_json(sess, obj):
    with sess.wlock:
        sess.proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
        sess.proc.stdin.flush()


def send_user(sess, text, imgs=None):
    content = ([{"type": "text", "text": text}] + imgs) if imgs else text
    send_json(sess, {"type": "user", "message": {"role": "user", "content": content}})
    sess.inflight += 1


SHELL_TOOLS = ("Bash", "PowerShell")  # 「以後も」の対象にしない
# 元に戻せない可能性のある操作（削除、送信、作成、更新など）も、「以後も」の対象にしない
RISKY_RE = re.compile(r"(delete|remove|send|create|update|write|edit|move|post|reply|forward|trash|drop|destroy|"
                      r"modify|upload|archive|label|filter|vacation|respond|rename|copy|publish|run|exec|push|"
                      r"merge|install|commit)", re.I)


def tool_risky(tool):
    base = (tool or "").split("__")[-1]
    return tool in SHELL_TOOLS or bool(RISKY_RE.search(base))


def respond_perm(sess, item, allow, message=None):
    if allow:
        resp = {"behavior": "allow", "updatedInput": item["req"].get("input", {})}
    else:
        resp = {"behavior": "deny", "message": message or "ユーザーが拒否しました"}
    send_json(sess, {"type": "control_response", "response": {
        "subtype": "success", "request_id": item["id"], "response": resp}})


def add_perm(sess, ev):
    """確認の要求を受け取る。自動で許可できるものは、その場で許可する"""
    item = {"id": ev["request_id"], "req": ev["request"], "ts": time.time(), "shown": False}
    if auto_allowed(sess, item["req"]):
        respond_perm(sess, item, True)
    else:
        sess.perms.append(item)


def deny_all(sess, message):
    items, sess.perms = list(sess.perms), []
    for it in items:
        try:
            respond_perm(sess, it, False, message)
        except Exception as e:
            log(f"deny_all error s{sess.n}: {e!r}")


def short(v, n=160):
    s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
    s = s.replace("\n", " ")
    return s if len(s) <= n else s[:n] + "…"


def fmt_perm_item(req):
    """1件の確認を、ツールの種類に応じて読みやすい文章にする"""
    tool, inp = req.get("tool_name"), req.get("input", {})
    if tool == "AskUserQuestion":
        lines = []
        for q in inp.get("questions") or []:
            lines.append(f"質問: {q.get('question', '')}")
            opts = q.get("options") or []
            if opts:
                lines.append("選択肢:")
                for o in opts:
                    d = f"（{o['description']}）" if o.get("description") else ""
                    lines.append(f"- {o.get('label', '')}{d}")
        return f"`{tool}`\n" + "\n".join(lines) + "\n"
    cmd = inp.get("command") or inp.get("file_path") or inp.get("description")
    if cmd is None:
        cmd = json.dumps(inp, ensure_ascii=False, indent=2)
        cmd = cmd if len(cmd) <= 1200 else cmd[:1200] + "…"  # short() は改行を消してしまうので使わない
    else:
        cmd = short(cmd, 600)
    return f"`{tool}`\n```\n{cmd}\n```\n"


def perm_prompt(sess):
    """確認待ちを、まとめて1つの文章にする"""
    items = sess.perms
    for it in items:
        it["shown"] = True
    head = (f"\n\n**確認（{len(items)}件）:** Claude Code が次を実行しようとしています。\n"
            if len(items) > 1 else "\n\n**確認:** Claude Code が次を実行しようとしています。\n")
    body = []
    for i, it in enumerate(items, 1):
        no = f"{i}. " if len(items) > 1 else ""
        body.append(no + fmt_perm_item(it["req"]))
    tail = ("\n返事のしかた: 「はい」で全部許可、「いいえ」で全部拒否"
            + ("、「はい 1 3」で1と3だけ許可（残りは拒否）" if len(items) > 1 else "")
            + "。「はい、以後も」で、同じツールを今後は確認なしにします（シェル、削除・送信・作成・更新などは除く）。"
            + f"{CFG['perm_timeout'] // 60}分で自動的に拒否します。\n")
    return head + "\n".join(body) + tail


def parse_answer(text):
    """返事を解釈する。戻り値: (許可か, 番号の集合, 以後もか) / 解釈できなければ None"""
    t = text.strip().lower()
    toks = [x for x in re.split(r"[\s,、，。.!！]+", t) if x]
    if not toks:
        return None
    first = toks[0]
    if first in YES:
        yes = True
    elif first in NO:
        yes = False
    else:
        return None
    nums = {int(x) for x in toks[1:] if x.isdigit()}
    remember = any(w in t for w in ("以後", "常に", "毎回", "always"))
    return yes, nums, remember


def apply_answer(sess, yes, nums, remember):
    items, sess.perms = list(sess.perms), []
    allowed, denied, remembered, refused = 0, 0, [], []
    for i, it in enumerate(items, 1):
        allow = (i in nums) if (nums and yes) else ((i not in nums) if nums else yes)
        respond_perm(sess, it, allow)
        tool = it["req"].get("tool_name")
        if allow:
            allowed += 1
            if remember and tool_risky(tool):
                if tool not in refused:
                    refused.append(tool)
            elif remember and tool not in (sess.rec.get("allow_tools") or []):
                sess.rec.setdefault("allow_tools", []).append(tool)
                remembered.append(tool)
        else:
            denied += 1
    if remembered:
        save_state()
    msg = f"（許可 {allowed} 件、拒否 {denied} 件）"
    if refused:
        msg += "（シェルや、削除・送信・作成・更新など元に戻せない可能性のあるツールは「以後も」にできません: " + ", ".join(display_name(x) for x in refused) + "）"
    if remembered:
        msg += "（以後は確認なし: " + ", ".join(remembered) + "）"
    return msg


class Prog(str):
    """経過の表示（ツールの実行など）。Open WebUI では、折りたたみの「思考」欄に流す"""


def verbosity(sess):
    v = sess.rec.get("verbose") or CFG.get("verbose", "brief")
    return v if v in ("full", "brief", "quiet") else "brief"


def display_name(name):
    name = name or "?"
    return name.split("__")[-1] if name.startswith("mcp__") else name


def pump(sess, auto_deny=False):
    """イベントを読んで、文章を yield する。依頼が終わるか、権限確認で止まったら return"""
    last = time.time()
    t0 = last
    tm = {"first_ev": None, "first_think": None, "first_text": None, "tools": 0, "tool_times": []}
    last_tick = last
    act = {"name": None}  # いま実行中のツール（経過表示用）
    grace = {"until": None}  # 完了の通知のあと、まだ数が合わないときの、待ちの期限
    got_text = False
    quiet = verbosity(sess) == "quiet"
    if not quiet and not auto_deny:
        yield Prog("⏳ 考え中…\n")
    grp = {"name": None, "n": 0, "detail": ""}  # brief: 同じツールの連続を、回数にまとめる

    def flush():
        if not grp["n"]:
            return None
        line = f"▶ {grp['name']}" + (f" ×{grp['n']}" if grp["n"] > 1 else (f" — {grp['detail']}" if grp["detail"] else "")) + "\n"
        grp["name"], grp["n"], grp["detail"] = None, 0, ""
        return Prog(line)

    while True:
        try:
            # 確認が出ているときは、同時に出る残りを少し待って、まとめて見せる
            ev = sess.q.get(timeout=0.8 if sess.perms else (1 if grace["until"] else 5))
        except queue.Empty:
            if grace["until"] and not sess.perms and time.time() > grace["until"]:
                # 完了の通知を受けたのに、数が合わず待ち続けるのを防ぐ（まとめて処理された発言など）
                log(f"pump grace end s{sess.n} inflight={sess.inflight}")
                ln = flush()
                if ln:
                    yield ln
                sess.inflight = 0
                return
            ln = flush()
            if ln:
                yield ln
            if sess.perms:
                yield perm_prompt(sess)
                return
            if not sess.alive():
                yield "\n(Claude Code のプロセスが終了しました。次の発言で再開します)"
                return
            if time.time() - last > CFG["turn_timeout"]:
                yield "\n(時間切れです)"
                return
            if not quiet and time.time() - last_tick >= 8:
                last_tick = time.time()
                what = f"作業中（{act['name']}）" if act["name"] else "考え中"
                yield Prog(f"… {what} {int(time.time() - t0)}秒\n")
            else:
                yield ""  # keepalive
            continue
        last = time.time()
        if ev.get("type") != "result":
            grace["until"] = None
        if tm["first_ev"] is None:
            tm["first_ev"] = last - t0
        t = ev.get("type")
        if t == "stream_event":
            e = ev.get("event", {})
            d = e.get("delta", {}) if e.get("type") == "content_block_delta" else {}
            if d.get("type") == "text_delta":
                ln = flush()
                if ln:
                    yield ln
                got_text = True
                act["name"] = None
                if tm["first_text"] is None:
                    tm["first_text"] = last - t0
                yield d["text"]
            elif d.get("type") == "thinking_delta" and d.get("thinking"):
                if tm["first_think"] is None:
                    tm["first_think"] = last - t0
                if not quiet:
                    yield Prog(d["thinking"])
        elif t == "assistant":
            mode = verbosity(sess)
            for c in ev.get("message", {}).get("content", []):
                if c.get("type") == "tool_use":
                    tm["tools"] += 1
                    act["name"] = display_name(c.get("name"))
                    tm["tool_times"].append(f"{display_name(c.get('name'))}@{last - t0:.0f}s")
                if c.get("type") != "tool_use" or mode == "quiet":
                    continue
                inp = c.get("input", {})
                if mode == "full":
                    yield Prog(f"▶ {c.get('name')}: {short(inp.get('command') or inp.get('description') or inp)}\n")
                    continue
                nm = display_name(c.get("name"))
                if grp["name"] not in (None, nm):
                    ln = flush()
                    if ln:
                        yield ln
                if grp["name"] is None:
                    grp["name"] = nm
                    grp["detail"] = short(inp.get("command") or inp.get("description") or "", 60)
                grp["n"] += 1
        elif t == "system" and ev.get("subtype") == "init":
            if ev.get("session_id"):
                sess.rec["sid"] = ev["session_id"]
                save_state()
        elif t == "control_request" and ev.get("request", {}).get("subtype") == "can_use_tool":
            if auto_deny:
                respond_perm(sess, {"id": ev["request_id"], "req": ev["request"]}, False,
                             "ユーザーが別の発言をしたため拒否しました")
                continue
            n_before = len(sess.perms)
            add_perm(sess, ev)
            if len(sess.perms) > n_before and not quiet:
                # モデルの発言ではなく、中継が受け取った確認要求そのものから出す表示なので、必ず出る
                ln = flush()
                if ln:
                    yield ln
                yield Prog(f"🔒 ユーザーの確認待ち: {display_name(ev['request'].get('tool_name'))}\n")
            continue
        elif t == "result":
            if ev.get("num_turns") == 0 and not ev.get("result") and not ev.get("is_error"):
                # --resume の直後に届く、中身が空の完了の通知。ユーザーの発言への返事ではないので無視する
                log(f"ignored empty result s{sess.n}")
                continue
            ln = flush()
            if ln:
                yield ln
            sess.inflight = max(0, sess.inflight - 1)
            f = lambda v: "-" if v is None else f"{v:.1f}"
            api = ev.get("duration_api_ms") or 0
            prev = getattr(sess, "last_api", 0)
            api_this = api - prev if api >= prev else api  # 累計の差（再起動で数え直したときは、そのまま）
            sess.last_api = api
            log(f"turn s{sess.n} total={time.time() - t0:.1f}s first_event={f(tm['first_ev'])} first_think={f(tm['first_think'])} "
                f"first_text={f(tm['first_text'])} api_this={api_this / 1000:.1f}s api_total_ms={api} turns={ev.get('num_turns')} "
                f"tools={tm['tools']} [{', '.join(tm['tool_times'][:12])}]")
            if ev.get("session_id"):
                sess.rec["sid"] = ev["session_id"]
            if ev.get("is_error") and ev.get("result"):
                yield f"\n(エラー: {short(ev['result'], 400)})"
            elif not got_text and ev.get("result"):
                yield ev["result"]
            if sess.inflight == 0:
                return
            grace["until"] = time.time() + 3
        elif t == "_eof":
            yield "\n(Claude Code のプロセスが終了しました。次の発言で再開します)"
            return


def drain_background(sess):
    """前回の依頼のあとに届いた出力を集める"""
    out = []
    while True:
        try:
            ev = sess.q.get_nowait()
        except queue.Empty:
            break
        t = ev.get("type")
        if t == "stream_event":
            e = ev.get("event", {})
            if e.get("type") == "content_block_delta" and e.get("delta", {}).get("type") == "text_delta":
                out.append(e["delta"]["text"])
        elif t == "assistant":
            if verbosity(sess) == "full":
                for c in ev.get("message", {}).get("content", []):
                    if c.get("type") == "tool_use":
                        out.append(f"\n> ▶ {c.get('name')}: {short(c.get('input', {}).get('command') or c.get('input'))}\n")
        elif t == "control_request" and ev.get("request", {}).get("subtype") == "can_use_tool":
            add_perm(sess, ev)
        elif t == "result":
            if ev.get("num_turns") == 0 and not ev.get("result") and not ev.get("is_error"):
                continue
            sess.inflight = max(0, sess.inflight - 1)
            out.append("\n")
    txt = "".join(out).strip()
    return txt


YES = {"はい", "yes", "y", "ok", "okay", "許可", "いいよ", "お願いします", "どうぞ"}
NO = {"いいえ", "no", "n", "拒否", "だめ", "やめて", "やめる"}


def classify(text):
    t = text.strip().strip("。.!！ ").lower()
    if t in YES:
        return True
    if t in NO:
        return False
    return None


def run_turn(sess, text, imgs=None):
    with sess.tlock:
        sess.busy = True
        try:
            _ts = time.time()
            was_alive = sess.alive()
            ensure_running(sess)
            if not was_alive:
                log(f"spawn-call s{sess.n} {time.time() - _ts:.1f}s")
            sess.rec["last"] = time.time()
            carry = drain_background(sess)
            if carry:
                yield "【前回以降の出力】\n" + carry + "\n\n---\n\n"
            if sess.peer_out:
                po, sess.peer_out = sess.peer_out, []
                yield "\n\n".join(po) + "\n\n---\n\n"
            if any(not p.get("shown") for p in sess.perms):
                # バックグラウンドで新しい確認が出ていた。ユーザーはまだ見ていないので、先に見せる
                yield perm_prompt(sess)
                yield "\n（上の確認は、バックグラウンドで新しく出たものです。この発言は Claude に送っていません。確認に答えてください）"
                return
            if sess.perms:
                ans = parse_answer(text)
                if ans is not None:
                    yield apply_answer(sess, *ans) + "\n\n"
                    yield from pump(sess)
                    return
                # 確認以外の発言: 確認は拒否して、新しい依頼として送る
                deny_all(sess, "ユーザーが別の発言をしたため拒否しました")
                for _ in pump(sess, auto_deny=True):
                    pass
            notes = sess.rec.get("notes") or []
            if notes:
                text = "\n\n".join(notes) + "\n\n[ここから、ユーザーの発言]\n" + text
                sess.rec["notes"] = []
            send_user(sess, text, imgs)
            yield from pump(sess)
        finally:
            sess.busy = False
            sess.rec["last"] = time.time()
            save_state()


# ---------------------------------------------------------------- commands
HELP = """使えるコマンド:
- `!list` : 動作中・停止中のセッションの一覧
- `!list-all` : 終了したものも含む一覧
- `!end` : このチャットのセッションを終わらせる
- `!end sN` : 番号を指定して終わらせる
- `!resume sN` : このチャットに sN をつなぎ直す
- `!wake sN` : 番号を指定して、プロセスだけ起こす（チャットにはつながない。他のセッションからメッセージを送れるようにするとき用）
- `!wake` : 番号なしなら、直近に使っていたセッションを、上限件数まで起こす（上限は下記）
- `!new` : このチャットで新しいセッションを始める
- `!name 名前` : このチャットの名前を設定する。名前ごとに記憶フォルダ（agent-memory\\名前）が決まり、同じ名前なら別のチャットでも記憶を引き継ぐ。`!name` だけで現在の名前を表示
- `!project 名前` : 現在のプロジェクトを設定する（agent-project\\名前、なければ作る）。`!project` だけで表示、`!projects` で一覧
- `!mcp` : MCP（Slack、Microsoft 365 など）の接続状態。`!mcp reconnect [名前]` で、接続中でないものをつなぎ直す。`!/mcp` も同じ
- `!restart` : このチャットの Claude プロセスを止める。次の発言で、同じ会話を引き継いで起動し直す（settings・MCP・記憶フォルダを読み直す）。作業中は不可
- `!model 名前` : このチャットのモデルを指定する（例: `opus`、`sonnet`）。`!model` だけで現在の設定を表示、`!model 既定` で全体設定に戻す。次の発言で再起動して反映
- `!verbose full|brief|quiet` : ツールの実行の経過の表示（折りたたみの「思考」欄）。full=引数つき、brief=短く回数にまとめる（既定）、quiet=出さない
- `!/xxx` : Claude Code に `/xxx` を送る
- `!!コマンド` : 作業フォルダでシェル（PowerShell）を直接実行する。Claude は呼ばない。
  実行したコマンドと出力は、Claude の次の発言の文脈に追加される"""


def clip(s, limit=20000):
    if len(s) <= limit:
        return s
    h = limit // 2
    return s[:h] + f"\n…（{len(s) - limit} 文字省略）…\n" + s[-h:]


def run_shell(chat, cmdline):
    if not CFG.get("allow_shell"):
        return "`!!` は無効です（config.json の allow_shell を true にすると使えます）。"
    cmdline = cmdline.strip()
    if not cmdline:
        return "使い方: `!!コマンド`"
    sess = session_of_chat(chat)
    if sess and sess.rec.get("ended"):
        return f"このチャットは、セッション s{sess.n} につながっていません（終了済み）。`!resume s{sess.n}` か `!new` を先に実行してください。"
    try:
        shell_args = (["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                       "[Console]::OutputEncoding=[Text.Encoding]::UTF8; " + cmdline]
                      if IS_WIN else ["bash", "-c", cmdline])
        p = subprocess.run(shell_args,
                           capture_output=True, stdin=subprocess.DEVNULL, cwd=CFG["workdir"],
                           timeout=CFG.get("shell_timeout", 60), creationflags=CREATE_NO_WINDOW)
        out = (p.stdout + p.stderr).decode("utf-8", "replace").rstrip()
        rc = str(p.returncode)
    except subprocess.TimeoutExpired:
        out, rc = "(時間切れで中断しました)", "timeout"
    out = clip(out)
    log(f"shell chat={chat[:8]} rc={rc} cmd={cmdline[:80]!r}")
    note = (f"[ユーザーが、Claude を介さずにシェルで次を実行しました（作業フォルダ: {CFG['workdir']}）]\n"
            f"コマンド: {cmdline}\n終了コード: {rc}\n出力:\n{out}")
    if sess is None:
        sess = new_session(chat)
    sess.rec.setdefault("notes", []).append(note)
    save_state()
    return (f"```\n{cmdline}\n```\n終了コード: {rc}\n\n```\n{out}\n```\n"
            f"_このコマンドと出力は、Claude の次の発言の文脈に追加されます。_")


def parse_n(tok):
    tok = tok.strip().lower().lstrip("s")
    return int(tok) if tok.isdigit() else None


def cmd_list(chat, all_=False):
    rows = []
    with glock:
        for s in sorted(sessions.values(), key=lambda s: s.n):
            if s.rec.get("ended") and not all_:
                continue
            mark = " ← このチャット" if s.rec.get("chat") == chat else ""
            title = str(s.rec.get("title") or "-").replace("|", "/")
            rows.append(f"| s{s.n} | {title} | {s.state()} | {fmt_time(s.rec.get('last'))} | {str(s.rec.get('chat'))[:8]}{mark} |")
    if not rows:
        return "セッションはありません。"
    return (f"動作中 {running_count()} / 上限 {CFG['max_sessions']}\n\n| 番号 | 名前 | 状態 | 最終アクセス | チャット |\n|---|---|---|---|---|\n" + "\n".join(rows))


def do_end(sess):
    stop_proc(sess)
    sess.rec["ended"] = True
    save_state()
    log(f"end s{sess.n}")


def handle_command(chat, text):
    parts = text.strip().split()
    cmd = parts[0].lower()
    args = parts[1:]
    if cmd == "!help":
        return (HELP + f"\n\n設定: 同時に動かせるのは {CFG['max_sessions']} 個、{(str(CFG['idle_minutes']) + ' 分使われないと停止（次の発言で自動再開）') if CFG['idle_minutes'] else '放置しても停止しない（上限を超えたときだけ、古いものから入れ替え）'}、"
                f"`!!` は{'有効' if CFG.get('allow_shell') else '無効'}、権限確認は {CFG['perm_timeout'] // 60} 分で自動拒否。")
    if cmd == "!name":
        s = session_of_chat(chat)
        title = text.strip()[len("!name"):].strip()
        if not title:
            if s and s.rec.get("title"):
                return f"このチャットの名前: {s.rec['title']}"
            return "名前は未設定です。`!name 名前` で設定します。"
        if s is None:
            s = new_session(chat)
        title = title[:80]
        if not safe_name(title):
            return "その名前は使えません（記号だけの名前など）。"
        with glock:
            clash = [o for o in sessions.values()
                     if o is not s and not o.rec.get("ended") and safe_name(o.rec.get("title")).lower() == safe_name(title).lower()
                     and o.alive()]
        if clash:
            return f"「{title}」は、動作中の s{clash[0].n} がすでに使っています。同じ名前を同時に使うと、記憶が衝突するため、先に `!end s{clash[0].n}` するか、別の名前にしてください。"
        had_mem = os.path.isdir(os.path.join(CFG["memory_root"], safe_name(title)))
        s.rec["title"] = title
        mdir = os.path.join(CFG["memory_root"], safe_name(title))
        s.rec.setdefault("notes", []).append(
            f"[ユーザーが、このチャットの名前を「{title}」に設定しました。記憶フォルダ: {mdir}"
            + ("（すでに記憶がありました。MEMORY.md を読んでください）" if had_mem else "（新しく作ります）") + "]")
        save_state()
        restarted = False
        if s.alive() and not s.busy and not s.pending_perm and not s.rec.get("ended"):
            stop_proc(s)  # 名前と記憶フォルダは起動時に決まるので、次の発言で再起動する
            restarted = True
        return (f"このチャットの名前を「{title}」にしました。"
                + ("この名前の記憶フォルダがすでにあるので、引き継ぎます。" if had_mem else "記憶フォルダを新しく作ります。")
                + ("次の発言で、新しい名前で再起動します（会話は残ります）。" if restarted else "次の発言で反映されます。"))
    if cmd == "!mcp":
        return cmd_mcp(chat, args)
    if cmd == "!restart":
        s = session_of_chat(chat)
        if not s or s.rec.get("ended"):
            return "このチャットは、セッションにつながっていません。"
        if not s.alive():
            return "プロセスは止まっています。次の発言で、新しく起動します（設定は読み直されます）。"
        if s.busy or s.pending_perm:
            return "いま作業中か、権限確認の待ちです。終わってから、もう一度 `!restart` してください。"
        stop_proc(s)
        log(f"restart s{s.n}")
        return (f"s{s.n} のプロセスを止めました。次の発言で、同じ会話を引き継いで再起動します"
                "（設定ファイル・MCP・記憶フォルダが読み直されます）。")
    if cmd == "!model":
        s = session_of_chat(chat)
        arg = text.strip()[len("!model"):].strip()
        if not arg:
            cur = (s.rec.get("claude_model") if s else None) or CFG.get("claude_model") or "(既定)"
            return (f"このチャットのモデル: {cur}\n"
                    "ふだんはエイリアス（常に最新版）で十分です: `opus` / `sonnet` / `haiku` / `fable`\n"
                    "特定のバージョンに固定したいときだけ、そのチャットに「正確なモデルIDを教えて」と聞いてから、その名前を指定してください。\n"
                    "使い方: `!model 名前`。`!model 既定` で、全体設定（config.json の claude_model、無指定なら Claude Code の既定）に戻します。")
        if s is None:
            s = new_session(chat)
        s.rec["claude_model"] = None if arg in ("既定", "default") else arg
        save_state()
        restarted = False
        if s.alive() and not s.busy and not s.pending_perm and not s.rec.get("ended"):
            stop_proc(s)  # モデルは起動時に決まるので、次の発言で再起動する
            restarted = True
        shown = s.rec["claude_model"] or CFG.get("claude_model") or "(既定)"
        return (f"このチャットのモデルを「{shown}」にしました。"
                + ("次の発言で再起動します（会話は残ります）。" if restarted else "次の発言で反映されます。"))
    if cmd == "!verbose":
        s = session_of_chat(chat)
        arg = (args[0].lower() if args else "")
        if arg not in ("full", "brief", "quiet"):
            cur = verbosity(s) if s else CFG.get("verbose", "brief")
            return (f"経過の表示: {cur}\n使い方: `!verbose full`（引数つきで全部）/ `!verbose brief`（短く、回数にまとめる）/ "
                    "`!verbose quiet`（経過を出さない）。経過は、折りたたみの「思考」欄に出ます。")
        if s is None:
            s = new_session(chat)
        s.rec["verbose"] = arg
        save_state()
        return f"経過の表示を `{arg}` にしました。"
    if cmd == "!project":
        s = session_of_chat(chat)
        pname = text.strip()[len("!project"):].strip()
        if not pname:
            if s and s.rec.get("project"):
                return f"現在のプロジェクト: {s.rec['project']}（{project_dir_of(s)}）"
            return "プロジェクトは未設定です。`!project 名前` で設定します（なければ作ります）。`!projects` で一覧。"
        pname = pname[:80]
        if not safe_name(pname):
            return "その名前は使えません。"
        if s is None:
            s = new_session(chat)
        s.rec["project"] = pname
        d = ensure_project(s)
        s.rec.setdefault("notes", []).append(f"[ユーザーが、現在のプロジェクトを「{pname}」に設定しました。フォルダ: {d}。README.md と tasks.md を読んでください]")
        save_state()
        restarted = False
        if s.alive() and not s.busy and not s.pending_perm and not s.rec.get("ended"):
            stop_proc(s)
            restarted = True
        return f"プロジェクトを「{pname}」にしました（{d}）。" + ("次の発言で再起動します（会話は残ります）。" if restarted else "次の発言で反映されます。")
    if cmd == "!projects":
        try:
            names = sorted(e for e in os.listdir(CFG["project_root"]) if os.path.isdir(os.path.join(CFG["project_root"], e)))
        except Exception:
            names = []
        return ("プロジェクト:\n" + "\n".join(f"- {n}" for n in names)) if names else "プロジェクトはまだありません。"
    if cmd == "!list":
        return cmd_list(chat)
    if cmd == "!list-all":
        return cmd_list(chat, True)
    if cmd == "!end":
        if args:
            n = parse_n(args[0])
            s = sessions.get(n) if n else None
            if not s:
                return "そのセッションはありません。`!list` で確認してください。"
        else:
            s = session_of_chat(chat)
            if not s or s.rec.get("ended"):
                return "このチャットは、セッションにつながっていません。"
        if s.rec.get("ended"):
            return f"s{s.n} はすでに終了しています。"
        do_end(s)
        return f"s{s.n} を終了しました。"
    if cmd == "!resume":
        n = parse_n(args[0]) if args else None
        s = sessions.get(n) if n else None
        if not s:
            return "使い方: `!resume sN`（番号は `!list-all` で確認）"
        cur = session_of_chat(chat)
        if cur and not cur.rec.get("ended") and cur is not s:
            return f"このチャットは s{cur.n} につながっています。先に `!end` してください。"
        if not s.rec.get("sid"):
            return f"s{s.n} は、まだ一度も使われていないので、つなぎ直せません。"
        with glock:
            s.rec["chat"] = chat
            s.rec["ended"] = False
            save_state()
        return f"このチャットを s{s.n} につなぎました。次の発言で再開します。"
    if cmd == "!wake":
        label = lambda s: f"s{s.n}（「{s.rec.get('title') or '名前なし'}」）"
        if not args:
            cand = sorted(
                (s for s in sessions.values() if not s.rec.get("ended") and not s.alive()),
                key=lambda s: s.rec.get("last", 0), reverse=True,
            )[:CFG["max_sessions"]]
            if not cand:
                return "起こせる（止まっている）セッションはありません。"
            woken, failed = [], []
            for s in cand:
                try:
                    ensure_running(s)
                    woken.append(s)
                except Msg:
                    failed.append(s)
            save_state()
            msg = "起こしました: " + "、".join(label(s) for s in woken) if woken else "起こせませんでした。"
            if failed:
                msg += "\n上限などで起こせなかったもの: " + "、".join(label(s) for s in failed)
            return msg
        n = parse_n(args[0])
        s = sessions.get(n) if n else None
        if not s:
            return "使い方: `!wake sN`（番号は `!list-all` で確認）。番号なしなら、直近に使っていた順に、上限まで起こします。"
        if s.rec.get("ended"):
            return f"{label(s)} は終了しています。`!resume sN` でチャットにつなぎ直してから使ってください。"
        if s.alive():
            return f"{label(s)} はすでに動いています。"
        try:
            ensure_running(s)
        except Msg as m:
            return str(m)
        save_state()
        return f"{label(s)} を起こしました。他のセッションから、名前でメッセージを送れます。"
    if cmd == "!new":
        cur = session_of_chat(chat)
        if cur and not cur.rec.get("ended"):
            do_end(cur)
        new_session(chat)
        return "新しいセッションを用意しました。次の発言で起動します。"
    import difflib
    near = difflib.get_close_matches(cmd, ["!help", "!list", "!list-all", "!end", "!resume", "!wake", "!new", "!name", "!project", "!projects", "!model", "!verbose", "!mcp", "!restart"], n=1, cutoff=0.5)
    hint = f"もしかして `{near[0]}` ですか？ " if near else ""
    return f"`{cmd}` というコマンドはありません。{hint}`!help` で一覧を見られます。"


# ---------------------------------------------------------------- one-off (title etc.)
def run_task(prompt):
    args = [CFG["claude"], "-p", "--output-format", "json", "--model", "haiku", "--tools", ""]
    p = subprocess.run(args, input=prompt, capture_output=True, text=True, encoding="utf-8", cwd=CFG["workdir"],
                       timeout=300, creationflags=CREATE_NO_WINDOW)
    try:
        return json.loads(p.stdout).get("result") or ""
    except Exception:
        return (p.stdout or "") + (p.stderr or "")


# ---------------------------------------------------------------- chat entry
def reply_stream(chat, messages):
    last = text_of(messages[-1].get("content")) if messages else ""
    imgs = images_of(messages[-1].get("content")) if messages else []
    s = last.strip()
    if s.lower().startswith("!/mcp"):  # /mcp は対話専用なので、中継の `!mcp` に置き換える
        s = "!mcp" + s[5:]
    if s.startswith("### Task:"):
        ps = session_of_chat(chat)
        if ps and ps.perms and "follow" in s[:400].lower():
            # 確認待ちのときは、Open WebUI の「フォローアップ」のボタンを、返事の選択肢にする
            opts = ["はい", "いいえ"]
            if not any(tool_risky(it["req"].get("tool_name")) for it in ps.perms):
                opts.insert(1, "はい、以後も")
            yield json.dumps({"follow_ups": opts}, ensure_ascii=False)
            return
        yield run_task(last)
        return
    if s.startswith("!!"):
        yield run_shell(chat, s[2:])
        return
    if s.startswith("!") and not s.startswith("!/"):
        yield handle_command(chat, s)
        return
    if s.startswith("!/"):
        last = s[1:]
    sess = session_of_chat(chat)
    if sess is None:
        sess = new_session(chat)
    elif sess.rec.get("ended"):
        yield f"このチャットは、セッション s{sess.n} につながっていません（終了済み）。`!resume s{sess.n}` でつなぎ直すか、`!new` で新しく始めてください。"
        return
    try:
        yield from run_turn(sess, last, imgs)
    except Msg as m:
        yield str(m)
    except Exception as e:
        log(f"error: {e!r}")
        yield f"(中継でエラー: {e})"


def owui_req(method, path, body=None):
    base, key = CFG.get("owui_base_url"), CFG.get("owui_api_key")
    data = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
    req = urllib.request.Request(
        base.rstrip("/") + path, data=data, method=method,
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8", "replace") or "{}")


def push_to_chat(sess, text):
    """離席中でも画面に出るよう、Open WebUI 自身の /api/chat/completions を
    chat_id + session_id つきで呼ぶ（非同期モード）。Open WebUI が裏で、
    うちの既存の /v1/chat/completions を呼び返して返事を作り、
    できた結果を Open WebUI 自身の仕組みで画面へ届ける。失敗しても黙って諦める
    （次の発言でまとめて出す、既存の動きへ静かに後退する）。"""
    chat = sess.rec.get("chat")
    if not CFG.get("owui_base_url") or not CFG.get("owui_api_key") or not chat:
        return False
    try:
        got = owui_req("GET", f"/api/v1/chats/{chat}")
        cur = got.get("chat", {}).get("history", {}).get("currentId")
        user_message = {"id": uuid.uuid4().hex, "role": "user", "content": text,
                        "parentId": cur, "childrenIds": []}
        owui_req("POST", "/api/chat/completions", {
            "chat_id": chat,
            "id": uuid.uuid4().hex,
            "session_id": uuid.uuid4().hex,
            "model": CFG["model_id"],
            "messages": [{"role": "user", "content": text}],
            "user_message": user_message,
        })
        log(f"push-to-chat chat={chat[:8]} ok")
        return True
    except Exception as e:
        log(f"push-to-chat chat={chat[:8]} failed: {e!r}")
        return False


def janitor():
    while True:
        time.sleep(30)
        try:
            now = time.time()
            for s in list(sessions.values()):
                if s.alive() and not s.busy:
                    if s.pending_perm and now - s.pending_perm["ts"] > CFG["perm_timeout"]:
                        deny_all(s, "時間切れのため拒否しました")
                        log(f"perm timeout s{s.n}")
                    elif CFG["idle_minutes"] and not s.pending_perm and now - max(s.rec.get("last", now), s.rec.get("spawned", 0)) > CFG["idle_minutes"] * 60:
                        log(f"idle suspend s{s.n}")
                        stop_proc(s)
                    elif CFG.get("owui_base_url") and s.tlock.acquire(blocking=False):
                        try:
                            carry = drain_background(s)
                        finally:
                            s.tlock.release()
                        if carry:
                            msg = (f"【バックグラウンドで、前回の発言のあとに、この出力がありました】\n{carry}\n\n"
                                   "（続きが必要なら続けてください。特になければ、短く状況だけ報告してください）")
                            if not push_to_chat(s, msg):
                                s.peer_out.append("【前回以降の出力】\n" + carry)
                            log(f"janitor push s{s.n} len={len(carry)}")
        except Exception as e:
            log(f"janitor error: {e!r}")


# ---------------------------------------------------------------- peer
_peer_hits = {}  # (送信元, 宛先) -> [時刻, ...]
PEER_RATE = 6  # 同じ送信元から同じ宛先へ、1分あたりの上限


def find_session_by_name(name):
    key = safe_name(name).lower()
    if not key:
        return None
    with glock:
        c = [s for s in sessions.values() if safe_name(s.rec.get("title")).lower() == key and not s.rec.get("ended")]
        return max(c, key=lambda s: s.n) if c else None


def peer_worker(sess, text, label):
    out = []
    try:
        for piece in run_turn(sess, text):
            if piece and not isinstance(piece, Prog):
                out.append(str(piece))
    except Msg as m:
        out.append(str(m))
    except Exception as e:
        log(f"peer error s{sess.n}: {e!r}")
        out.append(f"(中継でエラー: {e})")
    if out:
        sess.peer_out.append(f"【peer {label} への応答】\n" + clip("".join(out), 4000))
    log(f"peer done s{sess.n} from={label}")


def deliver_peer(body):
    """他マシンからのメッセージを、名前で指定されたセッションに渡す。（HTTP コード, 応答）を返す"""
    to = (body.get("to_session") or "").strip()
    text = (body.get("text") or "").strip()
    fm, fs = (body.get("from_machine") or "?").strip(), (body.get("from_session") or "?").strip()
    if not to or not text:
        return 400, {"error": "to_session と text が必要です"}
    if len(text) > 20000:
        return 413, {"error": "本文が長すぎます（20000 文字まで）"}
    sess = find_session_by_name(to)
    if sess is None:
        return 404, {"error": f"セッション「{to}」はありません（!name で名前を付けたものだけ宛先にできます）"}
    now = time.time()
    with glock:
        hits = [t for t in _peer_hits.get((fm, fs, to), []) if now - t < 60]
        if len(hits) >= PEER_RATE:
            return 429, {"error": f"送りすぎです（同じ宛先へ1分に {PEER_RATE} 通まで）"}
        hits.append(now)
        _peer_hits[(fm, fs, to)] = hits
    if sess.perms:
        return 409, {"error": f"セッション「{to}」は、ユーザーの確認待ちです。あとで送ってください"}
    try:
        ensure_running(sess)
    except Msg as m:
        return 503, {"error": str(m)}
    label = f"{fs}@{fm}"
    me = CFG.get("machine") or "?"
    msg = (f"[peer メッセージ: {label} から、あなた（{sess.rec.get('title')}@{me}）へ]\n{text}\n\n"
           f"（返事が必要なときだけ、次の形で送ってください: {PEER_PREFIX}{fm} {fs} '本文'）")
    log(f"peer in s{sess.n} from={label} len={len(text)}")
    # push_to_chat が使えれば、Open WebUI 自身の仕組みで処理・表示まで任せる（二重処理を避けるため、
    # ここでは run_turn を直接呼ばない）。使えない（未設定・失敗）ときだけ、ローカルで処理して次の発言に回す
    if not push_to_chat(sess, msg):
        threading.Thread(target=peer_worker, args=(sess, msg, label), daemon=True).start()
    return 202, {"status": "queued", "to_session": sess.rec.get("title"), "id": uuid.uuid4().hex[:12]}


# ---------------------------------------------------------------- HTTP
class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _auth(self):
        if self.headers.get("Authorization", "") != f"Bearer {CFG['api_key']}":
            self._json(401, {"error": {"message": "unauthorized"}})
            return False
        return True

    def _json(self, code, obj):
        b = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        if not self._auth():
            return
        if self.path.rstrip("/") in ("/v1/models", "/models"):
            self._json(200, {"object": "list", "data": [{"id": CFG["model_id"], "object": "model", "owned_by": "local"}]})
        else:
            self._json(404, {"error": {"message": "not found"}})

    def do_POST(self):
        if not self._auth():
            return
        if self.path.rstrip("/") == "/v1/peer/send":
            try:
                pb = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            except Exception:
                return self._json(400, {"error": "JSON が読めません"})
            code, obj = deliver_peer(pb)
            return self._json(code, obj)
        if self.path.rstrip("/") not in ("/v1/chat/completions", "/chat/completions"):
            return self._json(404, {"error": {"message": "not found"}})
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        messages = body.get("messages", [])
        chat = self.headers.get("X-OpenWebUI-Chat-Id")
        if not chat:
            first = next((text_of(m.get("content")) for m in messages if m.get("role") == "user"), "")
            chat = "nohdr-" + hashlib.sha256(first.encode()).hexdigest()[:12]
        cid = "chatcmpl-" + uuid.uuid4().hex
        model = CFG["model_id"]
        gen = reply_stream(chat, messages)
        if body.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()

            def chunk(delta, fin=None):
                c = {"id": cid, "object": "chat.completion.chunk", "created": int(time.time()), "model": model,
                     "choices": [{"index": 0, "delta": delta, "finish_reason": fin}]}
                self.wfile.write(b"data: " + json.dumps(c, ensure_ascii=False).encode() + b"\n\n")
                self.wfile.flush()
            try:
                chunk({"role": "assistant", "content": ""})
                for piece in gen:
                    if piece:
                        # 経過は「思考」欄（reasoning_content）、回答と確認は本文に流す
                        chunk({"reasoning_content": str(piece)} if isinstance(piece, Prog) else {"content": piece})
                    else:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                chunk({}, "stop")
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                gen.close()
            self.close_connection = True
        else:
            text = "".join(p for p in gen if p)
            self._json(200, {"id": cid, "object": "chat.completion", "created": int(time.time()), "model": model,
                             "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}]})


if __name__ == "__main__":
    load_state()
    threading.Thread(target=janitor, daemon=True).start()
    log(f"start on {CFG['bind']}:{CFG['port']} max={CFG['max_sessions']}")
    ThreadingHTTPServer((CFG["bind"], CFG["port"]), H).serve_forever()
